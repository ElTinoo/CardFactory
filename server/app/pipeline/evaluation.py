"""Blind comparison of generation strategies on local documents (development tool).

eval-run   : picks chunks spread over each PDF, runs every strategy directly on the
             engine, writes run.json, key.json (which strategy is A or B) and review.html.
eval-score : reads the ratings exported from review.html and unblinds.
Everything stays on the machine: the documents are usually copyrighted.
"""

import collections
import datetime
import html
import json
import random
import re
from dataclasses import asdict
from pathlib import Path
from typing import Any

from app.pipeline import generation, pdf

MIN_CHUNK_TOKENS = 300
# "In the 1st Squadron, …", "According to the SOP, …": a preamble naming the source (first review).
PREAMBLE = re.compile(r"^\s*(?:in|according to|per|under|within)\b[^?,:]{0,70},|\baccording to the\b", re.I)
COUNT_HINT = re.compile(r"\(\d+\)\s*$")
# "…, and how does this differ…?", "Which… and which…?": two questions in one.
MULTI_QUESTION = re.compile(r"\?.*\?|\band (?:what|which|how|when|who|where|why|does|is|are)\b", re.I)
RATINGS = ("keep", "edit", "reject")


def pick_chunks(ex: pdf.Extraction, n: int) -> list[pdf.Chunk]:
    """n chunks spread over the document, skipping very small ones."""
    candidates = [c for c in ex.chunks if c.tokens >= MIN_CHUNK_TOKENS] or ex.chunks
    if len(candidates) <= n:
        return candidates
    step = len(candidates) / n
    return [candidates[int(i * step + step / 2)] for i in range(n)]


def draft_dict(d: generation.Draft) -> dict:
    return {"note_type": d.note_type, "fields": d.fields, "importance": d.importance,
            "source_excerpt": d.source_excerpt, "excerpt_found": d.excerpt_found}


def run(
    pdfs: list[Path],
    *,
    spec,
    note_types,
    strategies: list[str],
    chunks_per_doc: int,
    target_tokens: int,
    call,
    params: generation.GenParams,
    out_dir: Path,
    log=print,
    baseline: tuple[dict, str] | None = None,
) -> Path:
    """Run the strategies on chunks of `pdfs`, or, with `baseline=(run_record, strategy)`, on the
    chunks of a previous run that gave cards, comparing its stored cards with the current code."""
    out_dir.mkdir(parents=True, exist_ok=True)
    if baseline is not None:
        base_record, base_strategy = baseline
        base_arm = f"{base_strategy}@{base_record['prompt_version']}"
        arms = [base_arm] + [f"{st}@{generation.PROMPT_VERSION}" for st in strategies]
        if len(set(arms)) != len(arms):
            raise ValueError("the baseline was made with the current prompt version: nothing to compare")
    else:
        arms = list(strategies)
    rng = random.Random()
    run_id = out_dir.name
    record: dict[str, Any] = {
        "run_id": run_id,
        "created": datetime.datetime.now().isoformat(timespec="seconds"),
        "profile": spec.model_dump(),
        "prompt_version": generation.PROMPT_VERSION,
        "model": params.model,
        "strategies": arms,
        "baseline": None if baseline is None else {"run_id": baseline[0]["run_id"], "arm": arms[0]},
        "chunks": [],
    }
    key: dict[str, dict[str, str]] = {}
    for entry, chunk, stored in _chunk_sources(pdfs, chunks_per_doc, target_tokens, baseline):
        entry = {**entry, "id": f"c{len(record['chunks'])}", "results": {}}
        if stored is not None:
            entry["results"][arms[0]] = stored
        for arm in arms[1 if stored is not None else 0 :]:
            strategy = arm.split("@")[0]
            log(f"{entry['document']} p{entry['pages'][0]}-{entry['pages'][1]}: {arm}…")
            try:
                result = generation.run_direct(chunk, spec, note_types, strategy, call, params)
            except Exception as exc:  # keep the run going; the failure is recorded
                entry["results"][arm] = {"error": str(exc), "cards": []}
                log(f"  failed: {exc}")
                continue
            entry["results"][arm] = {
                "cards": [draft_dict(d) for d in result.outcome.drafts],
                "dropped": dict(result.outcome.dropped),
                "facts": [asdict(f) for f in result.facts] if result.facts is not None else None,
                "kept_facts": len(result.kept_facts) if result.kept_facts is not None else None,
                "seconds": result.seconds,
                "calls": result.calls,
            }
            log(f"  {len(result.outcome.drafts)} cards in {result.seconds}s")
        labels = list(arms)
        rng.shuffle(labels)
        key[entry["id"]] = {chr(65 + i): a for i, a in enumerate(labels)}
        record["chunks"].append(entry)
        # Written after each chunk: a long run can be interrupted without losing everything.
        (out_dir / "run.json").write_text(json.dumps(record, ensure_ascii=False, indent=1), encoding="utf-8")
        (out_dir / "key.json").write_text(json.dumps(key, indent=1), encoding="utf-8")
        (out_dir / "review.html").write_text(review_html(record, key), encoding="utf-8")
    return out_dir / "review.html"


def _chunk_sources(pdfs, chunks_per_doc, target_tokens, baseline):
    """(entry, ChunkInput, stored baseline result or None) for each chunk to evaluate."""
    if baseline is not None:
        base_record, base_strategy = baseline
        for e in base_record["chunks"]:
            if not any(r.get("cards") for r in e["results"].values()):
                continue  # no version found anything to learn here: nothing to compare
            chunk = generation.ChunkInput(0, e["text"], e["heading_path"], e["pages"][0], e["pages"][1], e["title"])
            meta = {k: e[k] for k in ("document", "title", "pages", "heading_path", "text")}
            yield meta, chunk, e["results"][base_strategy]
        return
    for path in pdfs:
        ex = pdf.extract_file(str(path), target_tokens=target_tokens, max_pages=10_000, fallback_title=path.stem)
        for c in pick_chunks(ex, chunks_per_doc):
            chunk = generation.ChunkInput(0, c.text, c.heading_path, c.page_start, c.page_end, ex.title)
            meta = {"document": path.name, "title": ex.title, "pages": [c.page_start, c.page_end],
                    "heading_path": c.heading_path, "text": c.text}
            yield meta, chunk, None


# --- review page ------------------------------------------------------------------------------


def review_data(record: dict, key: dict) -> dict:
    """What the page shows: chunks and blinded card sets, nothing that tells the strategy."""
    chunks = []
    for entry in record["chunks"]:
        sets = {}
        for label, strategy in sorted(key[entry["id"]].items()):
            result = entry["results"].get(strategy, {})
            sets[label] = {"cards": result.get("cards", []), "error": bool(result.get("error"))}
        chunks.append({k: entry[k] for k in ("id", "document", "title", "pages", "heading_path", "text")}
                      | {"sets": sets})
    return {"run_id": record["run_id"], "chunks": chunks}


def review_html(record: dict, key: dict) -> str:
    data = json.dumps(review_data(record, key), ensure_ascii=False).replace("</", "<\\/")
    title = html.escape(f"Comparaison {record['run_id']}")
    return REVIEW_TEMPLATE.replace("__TITLE__", title).replace("__DATA__", data)


REVIEW_TEMPLATE = """<!doctype html>
<html lang="fr">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>__TITLE__</title>
<style>
:root { --bg:#f6f5f2; --panel:#fff; --text:#1d1d1f; --muted:#6b6b70; --line:#e2e0da; --accent:#2f6fde;
  --keep:#1f8a4c; --edit:#b7791f; --reject:#c0392b; --mark:#fff1b8; }
@media (prefers-color-scheme: dark) { :root { --bg:#17171a; --panel:#222226; --text:#ececef; --muted:#a0a0a8;
  --line:#34343a; --accent:#6b9cff; --keep:#46c27a; --edit:#e0a84a; --reject:#ff6b5e; --mark:#5a4a12; } }
* { box-sizing:border-box; }
body { margin:0; background:var(--bg); color:var(--text); font:15px/1.5 system-ui,sans-serif; }
header { position:sticky; top:0; z-index:2; background:var(--panel); border-bottom:1px solid var(--line);
  padding:10px 16px; display:flex; gap:12px; align-items:center; flex-wrap:wrap; }
header h1 { font-size:16px; margin:0; flex:1 1 auto; }
#progress { color:var(--muted); font-variant-numeric:tabular-nums; }
button { font:inherit; border:1px solid var(--line); background:var(--panel); color:var(--text);
  border-radius:8px; padding:6px 10px; cursor:pointer; }
button.primary { background:var(--accent); border-color:var(--accent); color:#fff; }
main { max-width:1200px; margin:0 auto; padding:16px; }
.intro { color:var(--muted); margin:0 0 16px; }
section.chunk { background:var(--panel); border:1px solid var(--line); border-radius:12px; margin:0 0 24px; padding:16px; }
.meta { color:var(--muted); font-size:13px; margin-bottom:8px; }
details.passage { margin-bottom:12px; }
details.passage pre { white-space:pre-wrap; font:13px/1.5 ui-monospace,monospace; background:var(--bg);
  padding:12px; border-radius:8px; max-height:420px; overflow:auto; }
.sets { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
@media (max-width: 800px) { .sets { grid-template-columns:1fr; } }
.set h3 { margin:0 0 8px; font-size:15px; }
.card { border:1px solid var(--line); border-radius:10px; padding:10px; margin-bottom:10px; }
.card.keep { border-color:var(--keep); } .card.edit { border-color:var(--edit); } .card.reject { border-color:var(--reject); opacity:.7; }
.q { font-weight:600; } .a { margin-top:4px; }
.q, .a { white-space:pre-line; } /* dash lists: one item per line */
.deletion { background:var(--mark); border-radius:3px; padding:0 2px; }
.tags { color:var(--muted); font-size:12px; margin-top:6px; }
.rate { display:flex; gap:6px; margin-top:8px; flex-wrap:wrap; }
.rate button.on.keep { background:var(--keep); color:#fff; border-color:var(--keep); }
.rate button.on.edit { background:var(--edit); color:#fff; border-color:var(--edit); }
.rate button.on.reject { background:var(--reject); color:#fff; border-color:var(--reject); }
.pref { margin-top:12px; display:flex; gap:8px; align-items:center; flex-wrap:wrap; }
.pref button.on { background:var(--accent); color:#fff; border-color:var(--accent); }
textarea { width:100%; min-height:60px; margin-top:8px; font:inherit; border:1px solid var(--line);
  border-radius:8px; background:var(--bg); color:var(--text); padding:8px; }
.empty { color:var(--muted); font-style:italic; }
</style>
</head>
<body>
<header>
  <h1>__TITLE__</h1>
  <span id="progress"></span>
  <button class="primary" id="export">Exporter les notes</button>
</header>
<main>
<p class="intro">Pour chaque morceau, deux jeux de cartes (A et B) produits par deux méthodes, dans un ordre tiré au hasard.
Note chaque carte : <b>garder</b> (bonne telle quelle), <b>à retoucher</b> (utile mais à corriger), <b>rejeter</b>
(inutile, fausse ou en double). Puis indique le jeu que tu préfères et les faits importants qui manquent.
Les notes sont gardées dans ce navigateur ; exporte-les à la fin.</p>
<div id="chunks"></div>
</main>
<script type="application/json" id="data">__DATA__</script>
<script>
const DATA = JSON.parse(document.getElementById("data").textContent);
const STORE = "cardfactory-eval-" + DATA.run_id;
let state = { ratings: {}, prefs: {}, notes: {} };
try { const saved = localStorage.getItem(STORE); if (saved) state = Object.assign(state, JSON.parse(saved)); } catch (e) {}
function save() { try { localStorage.setItem(STORE, JSON.stringify(state)); } catch (e) {} updateProgress(); }

function el(tag, attrs, ...children) {
  const n = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs || {})) { if (k === "class") n.className = v; else n.setAttribute(k, v); }
  for (const c of children) n.append(c);
  return n;
}
function clozeNodes(text) {
  const out = [], re = /\\{\\{c\\d+::(.*?)(?:::(.*?))?\\}\\}/g; let last = 0, m;
  while ((m = re.exec(text))) {
    out.push(text.slice(last, m.index));
    out.push(el("span", { class: "deletion", title: m[2] || "" }, m[1]));
    last = re.lastIndex;
  }
  out.push(text.slice(last));
  return out;
}
function renderCard(card, cardId) {
  const values = Object.entries(card.fields).filter(([, v]) => v);
  const isCloze = values.length && /\\{\\{c\\d+::/.test(values[0][1]);
  const box = el("div", { class: "card " + (state.ratings[cardId] || "") });
  if (isCloze) box.append(el("div", { class: "q" }, ...clozeNodes(values[0][1])));
  else box.append(el("div", { class: "q" }, values[0] ? values[0][1] : ""));
  for (const [name, v] of values.slice(1)) box.append(el("div", { class: "a" }, isCloze ? name + " : " + v : v));
  box.append(el("div", { class: "tags" }, "importance " + card.importance + (card.excerpt_found ? "" : " · extrait non retrouvé")));
  const rate = el("div", { class: "rate" });
  for (const [value, label] of [["keep", "Garder"], ["edit", "À retoucher"], ["reject", "Rejeter"]]) {
    const b = el("button", { class: value + (state.ratings[cardId] === value ? " on" : "") }, label);
    b.onclick = () => { state.ratings[cardId] = value; save(); render(); };
    rate.append(b);
  }
  box.append(rate);
  return box;
}
function render() {
  const root = document.getElementById("chunks"); root.replaceChildren();
  DATA.chunks.forEach((c, i) => {
    const sec = el("section", { class: "chunk" });
    sec.append(el("div", { class: "meta" }, `Morceau ${i + 1}/${DATA.chunks.length} · ${c.title} · p. ${c.pages[0]}–${c.pages[1]} · ${c.heading_path || "—"}`));
    const det = el("details", { class: "passage" }, el("summary", {}, "Texte source"), el("pre", {}, c.text));
    sec.append(det);
    const sets = el("div", { class: "sets" });
    for (const [label, set] of Object.entries(c.sets)) {
      const col = el("div", { class: "set" }, el("h3", {}, `Jeu ${label} — ${set.cards.length} carte(s)`));
      if (set.error) col.append(el("p", { class: "empty" }, "La génération a échoué pour ce jeu."));
      else if (!set.cards.length) col.append(el("p", { class: "empty" }, "Aucune carte."));
      set.cards.forEach((card, j) => col.append(renderCard(card, `${c.id}:${label}:${j}`)));
      sets.append(col);
    }
    sec.append(sets);
    const pref = el("div", { class: "pref" }, "Jeu préféré :");
    for (const [value, label] of [["A", "A"], ["B", "B"], ["tie", "Égalité"]]) {
      const b = el("button", { class: state.prefs[c.id] === value ? "on" : "" }, label);
      b.onclick = () => { state.prefs[c.id] = value; save(); render(); };
      pref.append(b);
    }
    sec.append(pref);
    const notes = el("textarea", { placeholder: "Faits importants qui manquent, remarques…" });
    notes.value = state.notes[c.id] || "";
    notes.oninput = () => { state.notes[c.id] = notes.value; save(); };
    sec.append(notes);
    root.append(sec);
  });
  updateProgress();
}
function updateProgress() {
  let total = 0; DATA.chunks.forEach(c => Object.values(c.sets).forEach(s => total += s.cards.length));
  const rated = Object.keys(state.ratings).length, prefs = Object.keys(state.prefs).length;
  document.getElementById("progress").textContent = `${rated}/${total} cartes notées · ${prefs}/${DATA.chunks.length} préférences`;
}
document.getElementById("export").onclick = () => {
  const blob = new Blob([JSON.stringify({ run_id: DATA.run_id, ...state }, null, 1)], { type: "application/json" });
  const a = el("a", { href: URL.createObjectURL(blob), download: `notes-${DATA.run_id}.json` });
  document.body.append(a); a.click(); a.remove();
};
render();
</script>
</body>
</html>
"""


# --- scoring ------------------------------------------------------------------------------------


def form_metrics(cards: list[dict]) -> dict[str, Any]:
    """Automatic checks of the card form rules (no rating needed)."""
    qa = [c for c in cards if not any("{{c" in v for v in c["fields"].values())]
    answers = [list(c["fields"].values())[1] if len(c["fields"]) > 1 else "" for c in qa]
    firsts = [next(iter(c["fields"].values()), "") for c in cards]
    listed = [a for a in answers if sum(line.strip().startswith("- ") for line in a.splitlines()) >= 2]
    hinted = [c for c in qa if COUNT_HINT.search(next(iter(c["fields"].values()), ""))]

    def share(n, total):
        return round(n / total, 2) if total else None

    return {
        "preamble": share(sum(bool(PREAMBLE.search(f)) for f in firsts), len(firsts)),
        "multi_question": share(sum(bool(MULTI_QUESTION.search(f)) for f in firsts if "{{c" not in f), len(qa)),
        "empty_answer": share(sum(not a.strip() for a in answers), len(answers)),
        "answer_chars": round(sum(len(a) for a in answers) / len(answers)) if answers else None,
        "list_answers": share(len(listed), len(answers)),
        "count_hint": share(len(hinted), len(qa)),
    }


def score(run_dir: Path, ratings_path: Path) -> dict[str, dict[str, Any]]:
    record = json.loads((run_dir / "run.json").read_text(encoding="utf-8"))
    key = json.loads((run_dir / "key.json").read_text(encoding="utf-8"))
    notes = json.loads(ratings_path.read_text(encoding="utf-8"))
    ratings, prefs = notes.get("ratings", {}), notes.get("prefs", {})
    stats: dict[str, dict[str, Any]] = {
        s: {"chunks": 0, "cards": 0, "rated": collections.Counter(), "preferred": 0, "ties": 0,
            "dropped": 0, "excerpt_found": 0, "seconds": 0.0, "errors": 0}
        for s in record["strategies"]
    }
    for entry in record["chunks"]:
        mapping = key[entry["id"]]
        if entry["id"] not in prefs:
            continue  # chunks without a preference were not reviewed: left out for every version
        for label, strategy in mapping.items():
            st = stats[strategy]
            result = entry["results"].get(strategy, {})
            st["chunks"] += 1
            st["errors"] += bool(result.get("error"))
            cards = result.get("cards", [])
            st["cards"] += len(cards)
            st["dropped"] += sum((result.get("dropped") or {}).values())
            st["excerpt_found"] += sum(c["excerpt_found"] for c in cards)
            st["seconds"] += result.get("seconds") or 0
            for j in range(len(cards)):
                value = ratings.get(f"{entry['id']}:{label}:{j}")
                if value in RATINGS:
                    st["rated"][value] += 1
        pref = prefs.get(entry["id"])
        if pref == "tie":
            for strategy in mapping.values():
                stats[strategy]["ties"] += 1
        elif pref in mapping:
            stats[mapping[pref]]["preferred"] += 1
    for st in stats.values():
        n = max(1, st["chunks"])
        rated = sum(st["rated"].values())
        st["keep_per_chunk"] = round(st["rated"]["keep"] / n, 2)
        st["useful_per_chunk"] = round((st["rated"]["keep"] + st["rated"]["edit"]) / n, 2)
        st["share"] = {r: round(st["rated"][r] / rated, 2) if rated else None for r in RATINGS}
        st["excerpt_found_share"] = round(st["excerpt_found"] / st["cards"], 2) if st["cards"] else None
        st["seconds_per_chunk"] = round(st["seconds"] / n, 1)
        st["rated"] = dict(st["rated"])
    for strategy, st in stats.items():
        cards = [c for e in record["chunks"] if e["id"] in prefs
                 for c in e["results"].get(strategy, {}).get("cards", [])]
        st["form"] = form_metrics(cards)
    return stats
