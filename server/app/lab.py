"""Laboratory (docs/design.md §7): profile drafts, test sets, trials and their blind rating.

- A **draft** is a full profile spec (prompt version included) tried without touching the profile;
  "adopt" copies it into the profile.
- A **test set** copies the text of chunks picked at random (spread over the chosen documents) or by hand.
- A **trial** runs one or two variants (a profile or a draft, frozen at start) on every item of a test set,
  through the ordinary job queue and worker: same requests, same validation as a real generation, but the
  cards go to `trial_outputs`, never to documents or Anki. With two variants, each item shows them in a
  random order (A/B blind) until the user reveals the scores.
"""

import collections
import json
import random
import sqlite3
from dataclasses import asdict
from typing import Any

from app import lessons, profiles, prompts, queue
from app.anki_bridge.bridge import NoteType
from app.config import Settings
from app.pipeline import evaluation, generation
from app.pipeline.generation import ChunkInput, Fact, GenParams
from app.profiles import ProfileSpec
from app.queue import InvalidResult

MIN_TOKENS = 300  # very small chunks say little about a profile
RATINGS = ("keep", "edit", "reject")


class LabError(ValueError):
    """Refused; message fit for the UI."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _spec(data: dict) -> ProfileSpec:
    try:
        return ProfileSpec.model_validate(data)
    except Exception as exc:  # pydantic ValidationError
        err = exc.errors()[0] if hasattr(exc, "errors") else None
        raise LabError(f"{'.'.join(str(x) for x in err['loc'])} : {err['msg']}" if err else str(exc), 422) from None


# --- drafts ---------------------------------------------------------------------------------------


def draft_out(row: sqlite3.Row) -> dict:
    return {"id": row["id"], "profile_id": row["profile_id"], "label": row["label"],
            "spec": json.loads(row["settings_json"]), "created_at": row["created_at"], "updated_at": row["updated_at"]}


def list_drafts(conn: sqlite3.Connection) -> list[dict]:
    """`lessons`: the active lessons of each draft's profile, which a trial gives it."""
    count = dict(conn.execute("SELECT profile_id, COUNT(*) FROM lessons WHERE active = 1 GROUP BY profile_id").fetchall())
    return [{**draft_out(r), "lessons": count.get(r["profile_id"], 0)}
            for r in conn.execute("SELECT * FROM profile_drafts ORDER BY updated_at DESC, id DESC")]


def get_draft(conn: sqlite3.Connection, draft_id: int) -> dict:
    row = conn.execute("SELECT * FROM profile_drafts WHERE id = ?", (draft_id,)).fetchone()
    if row is None:
        raise LabError("brouillon introuvable", 404)
    return draft_out(row)


def create_draft(conn: sqlite3.Connection, profile_id: int, label: str | None, now: int) -> dict:
    found = profiles.get(conn, profile_id)
    if found is None:
        raise LabError("profil introuvable", 404)
    n = conn.execute("SELECT COUNT(*) FROM profile_drafts WHERE profile_id = ?", (profile_id,)).fetchone()[0]
    label = (label or "").strip() or f"{found[1].name} — brouillon {n + 1}"
    draft_id = conn.execute(
        "INSERT INTO profile_drafts (profile_id, label, settings_json, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (profile_id, label[:120], found[1].model_dump_json(), now, now)).lastrowid
    return get_draft(conn, draft_id)


def update_draft(conn: sqlite3.Connection, draft_id: int, label: str | None, spec: dict, now: int) -> dict:
    current = get_draft(conn, draft_id)
    checked = _spec(spec)
    conn.execute("UPDATE profile_drafts SET label = ?, settings_json = ?, updated_at = ? WHERE id = ?",
                 ((label or current["label"]).strip()[:120], checked.model_dump_json(), now, draft_id))
    return get_draft(conn, draft_id)


def delete_draft(conn: sqlite3.Connection, draft_id: int) -> None:
    get_draft(conn, draft_id)
    conn.execute("DELETE FROM profile_drafts WHERE id = ?", (draft_id,))


def adopt_draft(conn: sqlite3.Connection, draft_id: int, now: int) -> int:
    """Copy the draft into its profile (which becomes personal); the draft stays, for the record."""
    d = get_draft(conn, draft_id)
    if d["profile_id"] is None or profiles.get(conn, d["profile_id"]) is None:
        raise LabError("le profil de ce brouillon n'existe plus")
    try:
        profiles.update(conn, d["profile_id"], _spec(d["spec"]), now)
    except profiles.ProfileError as exc:
        raise LabError(str(exc)) from None
    return d["profile_id"]


# --- test sets ------------------------------------------------------------------------------------


def _chunk_rows(conn: sqlite3.Connection, where: str, params: list) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT c.id, c.document_id, c.idx, c.heading_path, c.page_start, c.page_end, c.text,"
        " COALESCE(d.title, d.filename) AS doc_title FROM chunks c JOIN documents d ON d.id = c.document_id"
        f" WHERE c.state = 'current' AND {where} ORDER BY c.document_id, c.idx", params).fetchall()


def pick_random(rows: list[sqlite3.Row], size: int, rng: random.Random) -> list[sqlite3.Row]:
    """`size` chunks spread over the documents (round robin), skipping very small ones when possible."""
    by_doc: dict[int, list] = collections.defaultdict(list)
    for r in rows:
        by_doc[r["document_id"]].append(r)
    pools = []
    for doc_rows in by_doc.values():
        big = [r for r in doc_rows if len(r["text"]) // 4 >= MIN_TOKENS] or doc_rows
        rng.shuffle(big)
        pools.append(big)
    rng.shuffle(pools)
    picked = []
    while len(picked) < size and any(pools):
        for pool in pools:
            if pool and len(picked) < size:
                picked.append(pool.pop())
    return sorted(picked, key=lambda r: (r["document_id"], r["idx"]))


def create_test_set(conn: sqlite3.Connection, *, name: str, mode: str, now: int, size: int = 0,
                    document_ids: list[int] | None = None, chunk_ids: list[int] | None = None,
                    seed: int | None = None) -> dict:
    name = " ".join((name or "").split())
    if not name:
        raise LabError("le jeu d'essai doit avoir un nom", 422)
    if conn.execute("SELECT 1 FROM test_sets WHERE name = ?", (name,)).fetchone():
        raise LabError(f"un jeu d'essai « {name} » existe déjà")
    if mode == "random":
        if not document_ids or not 1 <= size <= 100:
            raise LabError("choisissez au moins un document et une taille entre 1 et 100", 422)
        rows = _chunk_rows(conn, f"c.document_id IN ({','.join('?' * len(document_ids))})", list(document_ids))
        rows = pick_random(rows, size, random.Random(seed))
    elif mode == "manual":
        if not chunk_ids or len(chunk_ids) > 100:
            raise LabError("choisissez entre 1 et 100 morceaux", 422)
        rows = _chunk_rows(conn, f"c.id IN ({','.join('?' * len(chunk_ids))})", list(chunk_ids))
    else:
        raise LabError("mode inconnu", 422)
    if not rows:
        raise LabError("aucun morceau de texte dans cette sélection", 422)
    with queue.immediate(conn):
        set_id = conn.execute("INSERT INTO test_sets (name, mode, created_at) VALUES (?, ?, ?)", (name, mode, now)).lastrowid
        conn.executemany(
            "INSERT INTO test_set_items (test_set_id, position, document_id, chunk_id, doc_title, heading_path,"
            " page_start, page_end, text) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            [(set_id, i, r["document_id"], r["id"], r["doc_title"], r["heading_path"], r["page_start"], r["page_end"],
              r["text"]) for i, r in enumerate(rows)])
    return get_test_set(conn, set_id)


def items(conn: sqlite3.Connection, set_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute("SELECT * FROM test_set_items WHERE test_set_id = ? ORDER BY position", (set_id,))]


def get_test_set(conn: sqlite3.Connection, set_id: int) -> dict:
    row = conn.execute("SELECT * FROM test_sets WHERE id = ?", (set_id,)).fetchone()
    if row is None:
        raise LabError("jeu d'essai introuvable", 404)
    its = items(conn, set_id)
    return {"id": row["id"], "name": row["name"], "mode": row["mode"], "created_at": row["created_at"],
            "size": len(its), "documents": sorted({i["doc_title"] for i in its}), "items": its}


def list_test_sets(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM test_sets ORDER BY id DESC"):
        s = get_test_set(conn, r["id"])
        s.pop("items")
        out.append(s)
    return out


def delete_test_set(conn: sqlite3.Connection, set_id: int) -> None:
    get_test_set(conn, set_id)
    if conn.execute("SELECT 1 FROM trials WHERE test_set_id = ?", (set_id,)).fetchone():
        raise LabError("ce jeu d'essai sert à des essais : supprimez-les d'abord")
    conn.execute("DELETE FROM test_sets WHERE id = ?", (set_id,))


# --- trials ---------------------------------------------------------------------------------------


def _variant(conn: sqlite3.Connection, ref: dict) -> dict:
    """{"kind": "profile"|"draft", "id", "lessons"?} → a frozen variant: label, spec and, for a profile, its lessons
    (unless "lessons" is false: to measure what they change)."""
    if ref.get("kind") == "profile":
        found = profiles.get(conn, int(ref.get("id") or 0))
        if found is None:
            raise LabError("profil introuvable", 404)
        shown = lessons.for_prompt(conn, found[0]) if ref.get("lessons", True) else []
        label = f"Profil {found[1].name}" + (", sans ses leçons" if not ref.get("lessons", True)
                                             else f", avec {len(shown)} leçon(s)" if shown else "")
        return {"kind": "profile", "id": found[0], "label": label, "spec": found[1].model_dump(), "lessons": shown}
    if ref.get("kind") == "draft":
        d = get_draft(conn, int(ref.get("id") or 0))
        # its profile's lessons, as the profile would get them once the draft is adopted
        shown = lessons.for_prompt(conn, d["profile_id"]) if d["profile_id"] and ref.get("lessons", True) else []
        label = f"Brouillon {d['label']}" + (", sans les leçons" if not ref.get("lessons", True)
                                              else f", avec {len(shown)} leçon(s)" if shown else "")
        return {"kind": "draft", "id": d["id"], "label": label, "spec": d["spec"], "lessons": shown}
    raise LabError("variante inconnue", 422)


def item_input(item: dict) -> ChunkInput:
    return ChunkInput(None, item["text"], item["heading_path"] or "", item["page_start"], item["page_end"], item["doc_title"])


def _enqueue(conn, ctx: dict, stage: str, item: dict, now: int, facts: list[Fact] | None = None,
             batch: int | None = None) -> int:
    spec = ProfileSpec.model_validate(ctx["spec"])
    note_types = [generation._note_type_from(n) for n in ctx["note_types"]]
    params = GenParams(**ctx["params"])
    request = generation.build_request(stage, spec, note_types, item_input(item), params, facts, ctx.get("lessons", []))
    job_ctx = {**{k: v for k, v in ctx.items() if k != "facts"}, "stage": stage}
    if facts is not None:
        job_ctx["facts"] = [asdict(f) for f in facts]
    return queue.enqueue(conn, "generate", params.model, request, now, context=job_ctx, batch=batch)


def start_trial(conn: sqlite3.Connection, *, name: str, test_set_id: int, variants: list[dict],
                available: list[NoteType], settings: Settings, now: int, seed: int | None = None) -> dict:
    name = " ".join((name or "").split())
    if not name:
        raise LabError("l'essai doit avoir un nom", 422)
    if not 1 <= len(variants) <= 2:
        raise LabError("un essai compare une ou deux variantes", 422)
    test_set = get_test_set(conn, test_set_id)
    frozen = [_variant(conn, v) for v in variants]
    params = GenParams.from_settings(settings)
    contexts = []
    for i, v in enumerate(frozen):
        spec = ProfileSpec.model_validate(v["spec"])
        try:
            resolved = profiles.resolve_note_types(spec, available)
            generation.prompt_set(spec.prompt_version)
        except (profiles.ProfileError, prompts.PromptError) as exc:
            raise LabError(f"{v['label']} : {exc}") from None
        v["note_types"] = [asdict(nt) for nt in resolved]
        v["prompt_version"] = spec.prompt_version or generation.PROMPT_VERSION
        contexts.append({"spec": v["spec"], "note_types": v["note_types"], "params": asdict(params),
                         "strategy": spec.strategy, "prompt_version": v["prompt_version"], "lessons": v.get("lessons", [])})
    rng = random.Random(seed)
    swap = {str(it["id"]): rng.random() < 0.5 for it in test_set["items"]} if len(frozen) == 2 else {}
    with queue.immediate(conn):
        trial_id = conn.execute(
            "INSERT INTO trials (name, test_set_id, variants_json, swap_json, created_at) VALUES (?, ?, ?, ?, ?)",
            (name, test_set_id, json.dumps(frozen, ensure_ascii=False), json.dumps(swap), now)).lastrowid
        batch = None
        for it in test_set["items"]:
            for i, ctx in enumerate(contexts):
                first = "single" if ctx["strategy"] == "single" else "facts"
                job = _enqueue(conn, {**ctx, "trial": {"trial_id": trial_id, "item_id": it["id"], "variant": i}},
                         first, it, now, batch=batch)
                batch = batch or job
    return get_trial(conn, trial_id)


def handle_trial_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of a trial job: same parsing and validation as a generation; output to trial_outputs."""
    ctx = json.loads(job["context_json"])
    t = ctx["trial"]
    item = conn.execute("SELECT * FROM test_set_items WHERE id = ?", (t["item_id"],)).fetchone()
    if item is None or conn.execute("SELECT 1 FROM trials WHERE id = ?", (t["trial_id"],)).fetchone() is None:
        return  # the trial or its set was deleted meanwhile
    item = dict(item)
    spec = ProfileSpec.model_validate(ctx["spec"])
    note_types = [generation._note_type_from(n) for n in ctx["note_types"]]
    data = generation.parse_content(raw)
    if ctx["stage"] == "facts":
        facts = generation.validate_facts(data, item["text"])
        kept = generation.select_facts(facts, spec.min_importance)
        conn.execute("UPDATE jobs SET error = ? WHERE id = ?", (generation.facts_summary(facts, kept), job["id"]))
        if kept:
            _enqueue(conn, ctx, "cards", item, now, kept, batch=job["batch"])
        else:
            _store(conn, t, [], [asdict(f) for f in facts], {}, now)
        return
    facts = [Fact(**f) for f in ctx.get("facts", [])]
    outcome = generation.validate_cards(data, ctx["stage"], item["text"], spec, note_types, facts)
    cards = [evaluation.draft_dict(d) for d in outcome.drafts]
    _store(conn, t, cards, ctx.get("facts"), dict(outcome.dropped), now)
    if outcome.summary():
        conn.execute("UPDATE jobs SET error = ? WHERE id = ?", (outcome.summary(), job["id"]))


def _store(conn, t: dict, cards: list, facts, dropped: dict, now: int) -> None:
    conn.execute(
        "INSERT INTO trial_outputs (trial_id, item_id, variant, cards_json, facts_json, dropped_json, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?) ON CONFLICT (trial_id, item_id, variant) DO UPDATE SET"
        " cards_json = excluded.cards_json, facts_json = excluded.facts_json, dropped_json = excluded.dropped_json",
        (t["trial_id"], t["item_id"], t["variant"], json.dumps(cards, ensure_ascii=False),
         None if facts is None else json.dumps(facts, ensure_ascii=False), json.dumps(dropped), now))


def progress(conn: sqlite3.Connection, trial_id: int, n_items: int, n_variants: int) -> dict:
    jobs = dict(conn.execute(
        "SELECT status, COUNT(*) FROM jobs WHERE json_extract(context_json, '$.trial.trial_id') = ? GROUP BY status",
        (trial_id,)).fetchall())
    done = conn.execute("SELECT COUNT(*) FROM trial_outputs WHERE trial_id = ?", (trial_id,)).fetchone()[0]
    failed = conn.execute(
        "SELECT COUNT(*) FROM (SELECT json_extract(context_json, '$.trial.item_id') AS i,"
        " json_extract(context_json, '$.trial.variant') AS v, MAX(id) AS last FROM jobs"
        " WHERE json_extract(context_json, '$.trial.trial_id') = ? GROUP BY i, v) g JOIN jobs j ON j.id = g.last"
        " WHERE j.status = 'failed'", (trial_id,)).fetchone()[0]
    total = n_items * n_variants
    active = jobs.get("pending", 0) + jobs.get("leased", 0)
    return {"total": total, "done": done, "failed": failed, "active": active, "running": jobs.get("leased", 0),
            "finished": active == 0}


def _trial_row(conn, trial_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM trials WHERE id = ?", (trial_id,)).fetchone()
    if row is None:
        raise LabError("essai introuvable", 404)
    return row


def get_trial(conn: sqlite3.Connection, trial_id: int) -> dict:
    """The trial as the UI shows it. Before the reveal, variants are named only "1" and "2" by item order."""
    row = _trial_row(conn, trial_id)
    variants = json.loads(row["variants_json"])
    swap = json.loads(row["swap_json"])
    set_items = items(conn, row["test_set_id"]) if row["test_set_id"] else []
    outputs = {(o["item_id"], o["variant"]): o for o in conn.execute("SELECT * FROM trial_outputs WHERE trial_id = ?", (trial_id,))}
    ratings = {(r["item_id"], r["variant"], r["card"]): r["rating"]
               for r in conn.execute("SELECT * FROM trial_ratings WHERE trial_id = ?", (trial_id,))}
    prefs = {r["item_id"]: r for r in conn.execute("SELECT * FROM trial_prefs WHERE trial_id = ?", (trial_id,))}
    blind = len(variants) == 2 and not row["revealed"]
    out_items = []
    for it in set_items:
        order = [1, 0] if swap.get(str(it["id"])) else list(range(len(variants)))
        shown = []
        for v in order:
            o = outputs.get((it["id"], v))
            cards = json.loads(o["cards_json"]) if o else None
            shown.append({
                "variant": v,  # the real variant: the UI shows positions only while blind
                "cards": cards, "dropped": json.loads(o["dropped_json"]) if o and o["dropped_json"] else {},
                "ratings": [ratings.get((it["id"], v, j)) for j in range(len(cards or []))],
            })
        p = prefs.get(it["id"])
        out_items.append({"id": it["id"], "doc_title": it["doc_title"], "heading_path": it["heading_path"],
                          "pages": [it["page_start"], it["page_end"]], "text": it["text"], "outputs": shown,
                          "preference": p["preference"] if p else None, "note": p["note"] if p else None})
    result = {"id": row["id"], "name": row["name"], "test_set_id": row["test_set_id"], "created_at": row["created_at"],
              "blind": blind, "revealed": bool(row["revealed"]), "n_variants": len(variants),
              "variants": None if blind else [{k: v[k] for k in ("kind", "id", "label", "prompt_version")} for v in variants],
              "progress": progress(conn, trial_id, len(set_items), len(variants)), "items": out_items}
    if row["revealed"] or len(variants) == 1:
        result["scores"] = scores(variants, out_items)
    return result


def list_trials(conn: sqlite3.Connection) -> list[dict]:
    out = []
    for r in conn.execute("SELECT * FROM trials ORDER BY id DESC"):
        variants = json.loads(r["variants_json"])
        n_items = conn.execute("SELECT COUNT(*) FROM test_set_items WHERE test_set_id = ?", (r["test_set_id"],)).fetchone()[0]
        rated = conn.execute("SELECT COUNT(*) FROM trial_prefs WHERE trial_id = ? AND preference IS NOT NULL",
                             (r["id"],)).fetchone()[0]
        out.append({"id": r["id"], "name": r["name"], "n_variants": len(variants), "revealed": bool(r["revealed"]),
                    "labels": [v["label"] for v in variants] if (r["revealed"] or len(variants) == 1) else None,
                    "items": n_items, "preferences": rated, "created_at": r["created_at"],
                    "progress": progress(conn, r["id"], n_items, len(variants))})
    return out


def rate(conn: sqlite3.Connection, trial_id: int, item_id: int, variant: int, card: int, rating: str | None) -> None:
    _trial_row(conn, trial_id)
    if rating is None:
        conn.execute("DELETE FROM trial_ratings WHERE trial_id = ? AND item_id = ? AND variant = ? AND card = ?",
                     (trial_id, item_id, variant, card))
        return
    if rating not in RATINGS or variant not in (0, 1) or card < 0:
        raise LabError("note invalide", 422)
    conn.execute(
        "INSERT INTO trial_ratings (trial_id, item_id, variant, card, rating) VALUES (?, ?, ?, ?, ?)"
        " ON CONFLICT (trial_id, item_id, variant, card) DO UPDATE SET rating = excluded.rating",
        (trial_id, item_id, variant, card, rating))


def prefer(conn: sqlite3.Connection, trial_id: int, item_id: int, preference: str | None, note: str | None) -> None:
    _trial_row(conn, trial_id)
    if preference not in (None, "0", "1", "tie"):
        raise LabError("préférence invalide", 422)
    conn.execute(
        "INSERT INTO trial_prefs (trial_id, item_id, preference, note) VALUES (?, ?, ?, ?)"
        " ON CONFLICT (trial_id, item_id) DO UPDATE SET preference = excluded.preference, note = excluded.note",
        (trial_id, item_id, preference, (note or "")[:2000] or None))


def reveal(conn: sqlite3.Connection, trial_id: int) -> dict:
    _trial_row(conn, trial_id)
    conn.execute("UPDATE trials SET revealed = 1 WHERE id = ?", (trial_id,))
    return get_trial(conn, trial_id)


def delete_trial(conn: sqlite3.Connection, trial_id: int) -> None:
    """The trial, its outputs and ratings; its pending jobs are dropped (a late answer gets a 404)."""
    _trial_row(conn, trial_id)
    with queue.immediate(conn):
        conn.execute("DELETE FROM jobs WHERE json_extract(context_json, '$.trial.trial_id') = ?"
                     " AND status IN ('pending', 'leased')", (trial_id,))
        conn.execute("DELETE FROM trials WHERE id = ?", (trial_id,))


def scores(variants: list[dict], out_items: list[dict]) -> list[dict]:
    """Per variant: kept cards per item (main criterion), ratings, preferences, validation drops, excerpts, form.

    Ratings and preferences only count the items reviewed (a rating or a preference) for which every variant
    has a result: an item skipped, or failed for one variant, must not weigh on the comparison."""
    reviewed = {it["id"] for it in out_items
                if all(o["cards"] is not None for o in it["outputs"])
                and (it["preference"] or any(r for o in it["outputs"] for r in o["ratings"]))}
    out = []
    for v, variant in enumerate(variants):
        rated, cards, dropped = collections.Counter(), [], 0
        prefs = ties = n_items = 0
        for it in out_items:
            o = next((x for x in it["outputs"] if x["variant"] == v), None)
            if o is None or o["cards"] is None:
                continue
            n_items += 1
            cards += o["cards"]
            dropped += sum(o["dropped"].values())
            if it["id"] not in reviewed:
                continue
            rated.update(r for r in o["ratings"] if r)
            if it["preference"] == "tie":
                ties += 1
            elif it["preference"] == str(v):
                prefs += 1
        n, n_rev = max(1, n_items), len(reviewed)
        total_rated = sum(rated.values())
        out.append({
            "variant": v, "label": variant["label"], "prompt_version": variant.get("prompt_version"),
            "items": n_items, "reviewed": n_rev, "cards": len(cards), "cards_per_item": round(len(cards) / n, 1),
            "keep_per_item": round(rated["keep"] / n_rev, 2) if n_rev else None,
            "useful_per_item": round((rated["keep"] + rated["edit"]) / n_rev, 2) if n_rev else None,
            "rated": {r: rated[r] for r in RATINGS},
            "share": {r: round(rated[r] / total_rated, 2) if total_rated else None for r in RATINGS},
            "preferred": prefs, "ties": ties, "dropped": dropped,
            "excerpt_found": round(sum(c["excerpt_found"] for c in cards) / len(cards), 2) if cards else None,
            "form": evaluation.form_metrics(cards),
        })
    return out
