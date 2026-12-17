"""Card generation (docs/design.md §7).

Two strategies, chosen per profile:
- single:   one pass with thinking: select and write the cards at once;
- two_pass: pass 1 "facts" (thinking) selects what is worth learning, with an
            importance; pass 2 "cards" (no thinking) writes cards for the facts
            above the profile's threshold, with the passage for context.
Both run as `generate` jobs; the stage lives in jobs.context_json. The result
hook validates the answer in the transaction of queue.complete(): an unusable
answer raises InvalidResult (the job is retried), a bad card is dropped alone.

Prompts are in English (what the model follows best); the cards' language is set
by the profile. Fixed parts come first and the passage last, for the prompt cache.
"""

import collections
import json
import os
import re
import sqlite3
import string
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field, replace
from difflib import SequenceMatcher
from typing import Any

from pathlib import Path

from app import documents, highlights, lessons, profiles, prompts, queue
from app.anki_bridge.bridge import NoteType
from app.config import Settings
from app.llm import ollama
from app.llm.request import LLMRequest, Message
from app.profiles import ProfileSpec
from app.queue import InvalidResult

# 2026-11-28.2: card form rules from the first blind review (no preamble naming the source, one
# question per card, short answers, dash lists with the expected count, keep examples).
PROMPT_VERSION = "2026-11-28.2"
STAGES = ("single", "facts", "cards")
FACT_KINDS = ("definition", "list", "procedure", "number", "rule", "term", "other")
MAX_FIELD_CHARS = 2000
MAX_FACT_CHARS = 1000
EXCERPT_MATCH_RATIO = 0.85
MIN_EXCERPT_CHARS = 8
CHARS_PER_TOKEN_PROMPT = 3  # conservative for num_ctx (the chunker uses 4)
CTX_STEP = 4096
MIN_CTX = 8192

# The model sometimes adds the quote at the end of a field (seen with the cards stage, which has no such field).
LEAKED_EXCERPT = re.compile(r"\n\s*\"?source_excerpt\"?\s*:.*\Z", re.DOTALL)
CLOZE_DELETION = re.compile(r"\{\{c(\d+)::(.*?)\}\}", re.DOTALL)


class GenerationError(ValueError):
    """A generation cannot start (wrong state, missing note type…); message fit for the UI."""


# --- data ------------------------------------------------------------------------------


@dataclass(frozen=True)
class GenParams:
    model: str
    max_ctx: int
    max_tokens: int
    think_max_tokens: int

    @classmethod
    def from_settings(cls, s: Settings) -> "GenParams":
        return cls(s.generation_model, s.generation_max_ctx, s.generation_max_tokens, s.generation_think_max_tokens)


@dataclass(frozen=True)
class ChunkInput:
    id: int
    text: str
    heading_path: str
    page_start: int | None
    page_end: int | None
    doc_title: str
    # The page zones of its "[Figure]" lines, in order (None: a figure line whose zone is gone); empty: not numbered.
    figures: tuple[int | None, ...] = ()


@dataclass
class Fact:
    index: int  # 1-based, as shown to the model in pass 2
    text: str
    kind: str
    importance: int
    source_excerpt: str
    excerpt_found: bool
    highlights: list[str] = field(default_factory=list)  # the words the learner highlighted in it

    @property
    def highlighted(self) -> bool:
        return bool(self.highlights)


@dataclass
class Draft:
    note_type: str
    fields: dict[str, str]
    importance: int
    source_excerpt: str
    excerpt_found: bool
    fact: int | None = None
    highlighted: bool = False
    zone_id: int | None = None  # the figure shown under the answer


@dataclass
class CardsOutcome:
    drafts: list[Draft]
    dropped: collections.Counter = field(default_factory=collections.Counter)

    def summary(self) -> str | None:
        if not self.dropped:
            return None
        parts = ", ".join(f"{reason} ×{n}" for reason, n in self.dropped.most_common())
        return f"{sum(self.dropped.values())} carte(s) écartée(s) : {parts}"


# --- schemas ------------------------------------------------------------------------------

_IMPORTANCE = {"type": "integer", "minimum": 1, "maximum": 5}


def _card_item(nt: NoteType, stage: str, figures: int = 0) -> dict:
    # In writing order: which fact, then which type, then the fields.
    props: dict[str, Any] = {} if stage == "single" else {"fact": {"type": "integer", "minimum": 1}}
    props["note_type"] = {"type": "string", "enum": [nt.name]}
    props.update({f: {"type": "string"} for f in nt.fields})
    if figures:
        props["figure"] = {"type": "integer", "minimum": 0, "maximum": figures}
    if stage == "single":
        props["importance"] = _IMPORTANCE
        props["source_excerpt"] = {"type": "string"}
    return {"type": "object", "properties": props, "required": list(props)}


def cards_schema(note_types: list[NoteType], stage: str, figures: int = 0) -> dict:
    """One list of cards, each of one of the note types, with that type's real fields.

    Not one list per note type: the model then goes over the facts again for the second list, and writes
    the same fact as a question/answer and as a cloze (measured: docs/design.md §7)."""
    items = [_card_item(nt, stage, figures) for nt in note_types]
    return {
        "type": "object",
        "properties": {"cards": {"type": "array", "items": items[0] if len(items) == 1 else {"anyOf": items}}},
        "required": ["cards"],
    }


def _cards_by_type(data: dict, note_types: list[NoteType]) -> list[tuple[NoteType | None, Any]]:
    """(note type, card) in the model's order. Answers to requests made before the single list
    ({"Basic": […], "Cloze": […]}) are still understood."""
    by_name = {nt.name: nt for nt in note_types}
    if isinstance(data.get("cards"), list):
        return [(by_name.get(c.get("note_type")) if isinstance(c, dict) else None, c) for c in data["cards"]]
    if not any(isinstance(data.get(name), list) for name in by_name):
        raise InvalidResult("aucune liste de cartes dans la réponse")
    return [(nt, c) for nt in note_types for c in (data.get(nt.name) if isinstance(data.get(nt.name), list) else [])]


def _words(text: str) -> str:
    return f" {' '.join(re.findall(r'\w+', _norm(text)))} "


def _drop_repeated_clozes(outcome: "CardsOutcome", note_types: list[NoteType]) -> None:
    """A cloze hiding only what a question/answer card of the same fact already has as its answer is a duplicate.
    The answer only: a question often names the subject another card asks about."""
    cloze = {nt.name: nt for nt in note_types if nt.kind == "cloze"}
    answers = collections.defaultdict(list)
    for d in outcome.drafts:
        if d.note_type not in cloze:
            answers[d.fact or _norm(d.source_excerpt)].append(_words(" ".join(list(d.fields.values())[1:])))

    def repeated(d: Draft) -> bool:
        if d.note_type not in cloze:
            return False
        text = d.fields[cloze[d.note_type].fields[0]]
        hidden = [_words(t.split("::")[0]) for _, t in CLOZE_DELETION.findall(text)]
        return all(h.strip() for h in hidden) and any(
            all(h in answer for h in hidden) for answer in answers[d.fact or _norm(d.source_excerpt)])

    kept = [d for d in outcome.drafts if not repeated(d)]
    if len(kept) < len(outcome.drafts):
        outcome.dropped["même fait en question/réponse"] += len(outcome.drafts) - len(kept)
        outcome.drafts = kept


def facts_schema() -> dict:
    return {
        "type": "object",
        "properties": {
            "facts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "fact": {"type": "string"},
                        "kind": {"type": "string", "enum": list(FACT_KINDS)},
                        "importance": _IMPORTANCE,
                        "source_excerpt": {"type": "string"},
                    },
                    "required": ["fact", "kind", "importance", "source_excerpt"],
                },
            }
        },
        "required": ["facts"],
    }


# --- prompts --------------------------------------------------------------------------------

# The wording of the prompts lives in prompts/<version>/*.md (app/prompts.py): the profile only fills them.
# PROMPTS_DIR (environment) points elsewhere; docker-compose.yml mounts ./prompts so edits need no rebuild.
PROMPTS_DIR = Path(os.environ.get("PROMPTS_DIR") or Path(__file__).resolve().parents[3] / "prompts")


def prompt_set(version: str | None = None) -> prompts.PromptSet:
    return prompts.load(PROMPTS_DIR, version or PROMPT_VERSION)


def _type_rules(note_types: list[NoteType], ps: prompts.PromptSet) -> str:
    lines = []
    for nt in note_types:
        first, others = nt.fields[0], nt.fields[1:]
        if nt.kind == "cloze":
            optional = ps.render("type-cloze-optional", others=", ".join(others)) if others else ""
            lines.append(ps.render("type-cloze", name=nt.name, first=first, optional=optional))
        else:
            answer = ps.render("type-basic-answer", answer_field=others[0]) if others else ""
            rest = ps.render("type-basic-rest", others=", ".join(others[1:])) if len(others) > 1 else ""
            lines.append(ps.render("type-basic", name=nt.name, first=first, answer=answer, rest=rest))
    return "\n".join(lines)


def _example_fields(example, note_types: list[NoteType]) -> tuple[str, dict[str, str]]:
    """An example written for "Basic" (Front, Back) shown with the collection's names (Basique: Recto, Verso)."""
    try:
        nt = profiles.find_note_type(example.note_type, note_types)
    except profiles.ProfileError:
        return example.note_type, example.fields
    if set(example.fields) <= set(nt.fields):
        return nt.name, example.fields
    return nt.name, dict(zip(nt.fields, example.fields.values()))


def _profile_extras(spec: ProfileSpec, note_types: list[NoteType], ps: prompts.PromptSet) -> str:
    parts = []
    if spec.instructions.strip():
        parts.append(ps.render("instructions", instructions=spec.instructions.strip()))
    if spec.examples:
        shown = []
        for e in spec.examples:
            name, fields = _example_fields(e, note_types)
            shown.append({"note_type": name, **fields, "importance": e.importance})
        parts.append(ps.render("examples", examples=json.dumps(shown, ensure_ascii=False, indent=1)))
    return "\n\n".join(parts)


def lessons_rule(stage: str, shown: list[dict]) -> str:
    """The profile's lessons (app/lessons.py), from the latest prompts/lessons/<version>.md. For the selection of facts,
    only the rejections: the corrections are about how a card is written."""
    if stage == "facts":
        shown = [x for x in shown if x["kind"] == "reject"]
    files = sorted((PROMPTS_DIR / "lessons").glob("*.md"), key=lambda p: p.stem)
    if not shown or not files:
        return ""
    def card(fields: dict[str, str]) -> str:
        return json.dumps(fields, ensure_ascii=False)
    lines = []
    for x in shown:
        why = f" Why: {x['reason']}." if x["reason"] else ""
        if x["kind"] == "edit":
            lines.append(f"- Corrected ({x['note_type']}): {card(x['before'])} → {card(x['after'])}.{why}")
        else:
            lines.append(f"- Rejected ({x['note_type']}): {card(x['before'])}.{why}")
    kinds = {x["kind"] for x in shown}
    rule = [line for line in files[-1].read_text(encoding="utf-8").strip().splitlines()  # explain only the kinds shown
            if not (line.startswith('- "Corrected"') and "edit" not in kinds or line.startswith('- "Rejected"') and "reject" not in kinds)]
    return string.Template("\n".join(rule)).safe_substitute(lessons="\n".join(lines))


def system_prompt(stage: str, spec: ProfileSpec, note_types: list[NoteType], version: str | None = None,
                  lessons_shown: list[dict] = ()) -> str:
    """The stage's task, the common rules, the profile's extras, the closing line (prompts/<version>/)."""
    ps = prompt_set(version)
    values = {"min_importance": spec.min_importance, "max_cards": spec.max_cards_per_chunk}
    if stage == "facts":
        task = ps.render("task-facts", **values)
    else:
        task = ps.render("task-cards" if stage == "cards" else "task-single", **values,
                         card_form=ps.render("card-form"), card_types=_type_rules(note_types, ps))
    common = ps.render("common", goal=spec.goal.strip(), language_rule=ps.render(f"language-{spec.language}"))
    sections = [task, common, _profile_extras(spec, note_types, ps), lessons_rule(stage, list(lessons_shown)), ps.render("closing")]
    return "\n\n".join(s for s in sections if s)


FIGURE = "[Figure] "
# A figure circled by the user (pdf.figure_lines): to learn from ("Figure"), or only illustrating the text ("Illustration").
FIGURE_MARK = re.compile(r"\[(Figure|Illustration)\] ")
ILLUSTRATION = re.compile(r"\n*\[Illustration\] .*?(?=\n\n|\Z)", re.S)


def numbered_figures(text: str) -> str:
    """[Figure] → [Figure 1], [Illustration] → [Illustration 2]…, in the passage shown to the model (one numbering)."""
    parts = FIGURE_MARK.split(text)  # text, tag, text, tag, text…
    return parts[0] + "".join(f"[{parts[k]} {i}] {parts[k + 1]}" for i, k in enumerate(range(1, len(parts), 2), 1))


def without_illustrations(text: str) -> str:
    """The passage without the descriptions of the illustrations: nothing is learnt from them."""
    return ILLUSTRATION.sub("", text).strip("\n") if "[Illustration] " in text else text


def user_prompt(chunk: ChunkInput, facts: list[Fact] | None = None) -> str:
    pages = f"{chunk.page_start}–{chunk.page_end}" if chunk.page_start else "?"
    head = f"Document: {chunk.doc_title}\nSection: {chunk.heading_path or '—'}\nPages: {pages}\n\n"
    if chunk.figures:  # only then: the other requests do not change
        head += f"{highlight_rule('figure')}\n\n"
        chunk = replace(chunk, text=numbered_figures(chunk.text))
    else:  # the facts stage, or no zone found: the illustrations say nothing to learn
        chunk = replace(chunk, text=without_illustrations(chunk.text))
    if facts is not None:
        listed = "\n".join(f"{f.index}. [{f.kind}, importance {f.importance}] {f.text}"
                           + "".join(f"\n   highlighted: {' '.join(h.split())}" for h in f.highlights) for f in facts)
        head += f"Facts to turn into cards:\n{listed}\n\n"
        if any(f.highlighted for f in facts):
            head += f"{highlight_rule('highlight-cards')}\n\n"
        return f"{head}<passage>\n{highlights.strip(chunk.text)}\n</passage>"  # the selection is done
    if highlights.OPEN in chunk.text:
        head += f"{highlight_rule()}\n\n"
    return f"{head}<passage>\n{chunk.text}\n</passage>"


def highlight_rule(folder: str = "highlight") -> str:
    """The latest prompts/<highlight|highlight-cards>/<version>.md: only sent with a passage that has highlights, whatever the
    profile's prompt version, so the other requests do not change. Without the file (a prompts folder of the user's),
    only the server's own rules apply."""
    files = sorted((PROMPTS_DIR / folder).glob("*.md"), key=lambda p: p.stem)
    return files[-1].read_text(encoding="utf-8").strip() if files else ""


def compute_num_ctx(prompt_chars: int, max_output: int, max_ctx: int) -> int:
    needed = int(prompt_chars / CHARS_PER_TOKEN_PROMPT * 1.1) + max_output + 512
    if needed - max_output > max_ctx:
        raise GenerationError(f"morceau trop long pour le contexte ({needed} > {max_ctx} tokens)")
    rounded = -(-needed // CTX_STEP) * CTX_STEP
    return min(max(rounded, MIN_CTX), max_ctx)


def build_request(
    stage: str,
    spec: ProfileSpec,
    note_types: list[NoteType],
    chunk: ChunkInput,
    params: GenParams,
    facts: list[Fact] | None = None,
    lessons_shown: list[dict] = (),
) -> LLMRequest:
    think = stage in ("single", "facts")
    max_output = params.think_max_tokens if think else params.max_tokens
    system = system_prompt(stage, spec, note_types, spec.prompt_version, lessons_shown)
    if stage == "facts":
        chunk = replace(chunk, figures=())  # the facts are chosen first; the cards then say which figure they show
    user = user_prompt(chunk, facts if stage == "cards" else None)
    schema = facts_schema() if stage == "facts" else cards_schema(note_types, stage, len(chunk.figures))
    return LLMRequest(
        messages=[Message(role="system", content=system), Message(role="user", content=user)],
        output_schema=schema,
        num_ctx=compute_num_ctx(len(system) + len(user), max_output, params.max_ctx),
        temperature=0.2 if stage == "facts" else spec.temperature,
        think=think,
        max_tokens=max_output,
    )


# --- validation -------------------------------------------------------------------------------

_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"', "–": "-", "—": "-", " ": " "})


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", text.translate(_QUOTES).lower()).strip()


ELLIPSIS = re.compile(r"\s*(?:\[\s*(?:…|\.{3})\s*\]|\(\s*(?:…|\.{3})\s*\)|…|\.{3})\s*")


def excerpt_found(excerpt: str, chunk_text: str) -> bool:
    """The quoted excerpt is in the chunk (after normalization), or nearly so. A quote with cuts ("A […] B")
    is found when each of its pieces is."""
    src = _norm(highlights.strip(chunk_text))
    if _piece_found(_norm(excerpt), src):
        return True
    pieces = [p for p in ELLIPSIS.split(_norm(excerpt)) if p.strip(" .,;:\"'")]
    return len(pieces) > 1 and all(_piece_found(p, src, short_ok=True) for p in pieces) \
        and any(len(p) >= MIN_EXCERPT_CHARS for p in pieces)


def _piece_found(ex: str, src: str, short_ok: bool = False) -> bool:
    ex = ex.strip(" .\"'")
    if len(ex) < MIN_EXCERPT_CHARS:
        return short_ok and ex in src
    if ex in src:
        return True
    # Nearly verbatim ("800 feet" for "800 ft"): anchor on the longest common run, then measure
    # how much of the excerpt matches the window of the chunk around it.
    anchor = SequenceMatcher(None, src, ex, autojunk=False).find_longest_match(0, len(src), 0, len(ex))
    start = max(0, anchor.a - anchor.b - len(ex) // 4)
    window = src[start : start + len(ex) + len(ex) // 2]
    covered = sum(b.size for b in SequenceMatcher(None, window, ex, autojunk=False).get_matching_blocks())
    return covered / len(ex) >= EXCERPT_MATCH_RATIO


def parse_content(raw: Any) -> dict:
    """The JSON object answered by the engine; InvalidResult when it is unusable."""
    try:
        response = ollama.parse_response(raw)
    except ollama.InvalidLLMResponse as exc:
        raise InvalidResult(str(exc)) from None
    if response.done_reason == "length":
        raise InvalidResult("réponse tronquée (limite de tokens atteinte)")
    try:
        data = json.loads(response.content)
    except ValueError:
        raise InvalidResult("le contenu n'est pas du JSON") from None
    if not isinstance(data, dict):
        raise InvalidResult("le contenu n'est pas un objet JSON")
    return data


def _is_importance(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and 1 <= value <= 5


def _boosted(importance: int, highlighted: bool) -> int:
    return max(importance, highlights.BOOST) if highlighted else importance


def validate_facts(data: dict, chunk_text: str) -> list[Fact]:
    """The facts, those of highlighted passages with a high importance; a passage without any gives one."""
    items = data.get("facts")
    if not isinstance(items, list):
        raise InvalidResult('clé "facts" absente ou invalide')
    facts, seen = [], set()
    marked, covered = highlights.Highlights(chunk_text), set()
    for item in items:
        if not isinstance(item, dict):
            continue
        text = item.get("fact")
        if not isinstance(text, str) or not text.strip() or len(text) > MAX_FACT_CHARS:
            continue
        if not _is_importance(item.get("importance")):
            continue
        key = _norm(text)
        if key in seen:
            continue
        seen.add(key)
        excerpt = item.get("source_excerpt") if isinstance(item.get("source_excerpt"), str) else ""
        if marked.passages:
            text, excerpt = highlights.strip(text), highlights.strip(excerpt)
        kind = item.get("kind") if item.get("kind") in FACT_KINDS else "other"
        touched = marked.touched(excerpt, text)
        covered |= touched
        facts.append(Fact(len(facts) + 1, text.strip(), kind, _boosted(item["importance"], bool(touched)),
                          excerpt.strip(), excerpt_found(excerpt, chunk_text),
                          [marked.passages[i].text for i in sorted(touched)]))
    forgotten: dict[str, list[str]] = {}  # two highlights in one sentence: one fact
    for i, p in enumerate(marked.passages):
        if i not in covered:
            forgotten.setdefault(p.sentence, []).append(p.text)
    for sentence, words in forgotten.items():
        facts.append(Fact(len(facts) + 1, sentence, "other", highlights.BOOST, sentence, True, words))
    return facts


def select_facts(facts: list[Fact], min_importance: int) -> list[Fact]:
    """Facts above the threshold, renumbered 1..n for pass 2."""
    kept = [f for f in facts if f.importance >= min_importance or f.highlighted]
    return [replace(f, index=i + 1) for i, f in enumerate(kept)]


def facts_summary(facts: list[Fact], kept: list[Fact]) -> str:
    marked = sum(f.highlighted for f in kept)
    return f"{len(kept)} fait(s) retenu(s) sur {len(facts)}" + (f", dont {marked} surligné(s)" if marked else "")


def check_fields(nt: NoteType, item: dict) -> tuple[dict[str, str] | None, str | None]:
    fields = {}
    for name in nt.fields:
        value = item.get(name, "")
        if not isinstance(value, str):
            return None, "champ non textuel"
        if len(value) > MAX_FIELD_CHARS:
            return None, "champ trop long"
        fields[name] = value.strip()
    first = fields[nt.fields[0]]
    if not first:
        return None, "premier champ vide"
    if nt.kind == "cloze":
        deletions = CLOZE_DELETION.findall(first)
        if not deletions or any(not text.split("::")[0].strip() for _, text in deletions):
            return None, "cloze sans trou valide"
        if first.count("{{") != first.count("}}"):
            return None, "cloze mal formé"
    elif any("{{c" in v for v in fields.values()):
        return None, "syntaxe cloze dans une carte question/réponse"
    elif len(nt.fields) > 1 and not fields[nt.fields[1]]:
        return None, "réponse vide"
    return fields, None


def validate_cards(
    data: dict,
    stage: str,
    chunk_text: str,
    spec: ProfileSpec,
    note_types: list[NoteType],
    facts: list[Fact] | None = None,
    figures: tuple[int | None, ...] = (),
) -> CardsOutcome:
    cards = _cards_by_type(data, note_types)
    by_index = {f.index: f for f in facts or []}
    outcome = CardsOutcome([])
    seen = set()
    marked = highlights.Highlights(chunk_text if stage == "single" else "")
    for nt, item in cards:
        if nt is None or not isinstance(item, dict):
            outcome.dropped["carte invalide"] += 1
            continue
        item = {k: LEAKED_EXCERPT.sub("", v) if k in nt.fields and isinstance(v, str) else v for k, v in item.items()}
        if marked.passages:
            item = {k: highlights.strip(v) if isinstance(v, str) else v for k, v in item.items()}
        fields, reason = check_fields(nt, item)
        if reason:
            outcome.dropped[reason] += 1
            continue
        fact_index = None
        if stage == "cards":
            fact = by_index.get(item.get("fact")) if isinstance(item.get("fact"), int) else None
            if fact is None:
                outcome.dropped["fait inconnu"] += 1
                continue
            importance, excerpt, found, fact_index = fact.importance, fact.source_excerpt, fact.excerpt_found, fact.index
            highlighted = fact.highlighted
        else:
            importance = item.get("importance")
            if not _is_importance(importance):
                outcome.dropped["importance invalide"] += 1
                continue
            excerpt = item.get("source_excerpt") if isinstance(item.get("source_excerpt"), str) else ""
            excerpt = excerpt.strip()
            highlighted = bool(marked.touched(excerpt))
            importance = _boosted(importance, highlighted)
            if importance < spec.min_importance and not highlighted:
                outcome.dropped["importance sous le seuil"] += 1
                continue
            found = excerpt_found(excerpt, chunk_text)
        key = _norm(re.sub(r"\{\{c\d+::(.*?)(::.*?)?\}\}", r"\1", fields[nt.fields[0]]))
        if key in seen:
            outcome.dropped["doublon"] += 1
            continue
        seen.add(key)
        n = item.get("figure")
        zone_id = figures[n - 1] if type(n) is int and 1 <= n <= len(figures) else None  # a wrong number: no figure
        outcome.drafts.append(Draft(nt.name, fields, importance, excerpt, found, fact_index, highlighted, zone_id))
    _drop_repeated_clozes(outcome, note_types)
    if len(outcome.drafts) > spec.max_cards_per_chunk:
        # Stable: keeps the model's order. Cards of highlighted passages first, and never cut.
        ranked = sorted(outcome.drafts, key=lambda d: (not d.highlighted, -d.importance))
        limit = max(spec.max_cards_per_chunk, sum(d.highlighted for d in ranked))
        if extra := len(ranked) - limit:
            outcome.dropped["au-delà du maximum"] += extra
        outcome.drafts = ranked[:limit]
    return outcome


# --- database side ---------------------------------------------------------------------------


def chunk_input(conn: sqlite3.Connection, chunk_id: int) -> ChunkInput:
    row = conn.execute(
        "SELECT c.id, c.text, c.heading_path, c.page_start, c.page_end, d.title, d.filename"
        " FROM chunks c JOIN documents d ON d.id = c.document_id WHERE c.id = ?",
        (chunk_id,),
    ).fetchone()
    return ChunkInput(row["id"], row["text"], row["heading_path"] or "", row["page_start"], row["page_end"],
                      row["title"] or row["filename"], chunk_figures(conn, row))


def chunk_figures(conn: sqlite3.Connection, chunk: sqlite3.Row) -> tuple[int | None, ...]:
    """The validated page zone of each "[Figure] <description>" or "[Illustration] <description>" of the chunk, in order
    (pdf.figure_lines)."""
    if not FIGURE_MARK.search(chunk["text"]):
        return ()
    zones = conn.execute(
        "SELECT id, text, purpose FROM page_zones WHERE document_id = (SELECT document_id FROM chunks WHERE id = ?)"
        " AND validated = 1 AND kind = 'figure' AND page_no BETWEEN ? AND ? ORDER BY page_no, y0, x0, id",
        (chunk["id"], chunk["page_start"] or 0, chunk["page_end"] or 0)).fetchall()
    found, free = [], list(zones)
    flat = lambda s: " ".join(s.split())  # noqa: E731 - the chunking may join the lines of a description
    parts = FIGURE_MARK.split(chunk["text"])
    for tag, piece in zip(parts[1::2], parts[2::2]):
        purpose = "illustrate" if tag == "Illustration" else "learn"
        zone = next((z for z in free if z["purpose"] == purpose and flat(piece).startswith(flat(z["text"]))), None)
        if zone is not None:
            free.remove(zone)
        found.append(zone["id"] if zone else None)
    return tuple(found) if any(found) else ()  # a page read by the model may say "[Figure]" without any zone


def _note_type_from(d: dict) -> NoteType:
    return NoteType(d["id"], d["name"], d["kind"], list(d["fields"]), d["sort_field"], d.get("stock_kind", 0))


def _first_stage(spec: ProfileSpec) -> str:
    return "single" if spec.strategy == "single" else "facts"


def _enqueue_stage(conn, ctx: dict, stage: str, chunk: ChunkInput, now: int, facts: list[Fact] | None = None,
                   batch: int | None = None) -> int:
    spec = ProfileSpec.model_validate(ctx["profile"])
    note_types = [_note_type_from(n) for n in ctx["note_types"]]
    params = GenParams(**ctx["params"])
    request = build_request(stage, spec, note_types, chunk, params, facts, ctx.get("lessons", []))
    job_ctx = {**{k: v for k, v in ctx.items() if k not in ("facts", "figures")}, "stage": stage, "chunk_id": chunk.id}
    if facts is not None:
        job_ctx["facts"] = [asdict(f) for f in facts]
    if chunk.figures and stage != "facts":
        job_ctx["figures"] = list(chunk.figures)  # the zones numbered in this request, whatever changes meanwhile
    return queue.enqueue(conn, "generate", params.model, request, now, chunk_id=chunk.id, context=job_ctx, batch=batch)


def _base_context(conn, doc: sqlite3.Row, profile_id: int, spec: ProfileSpec,
                  available: list[NoteType], params: GenParams) -> dict:
    try:
        resolved = profiles.resolve_note_types(spec, available)
        prompt_set(spec.prompt_version)  # the version exists and its files are valid
    except (profiles.ProfileError, prompts.PromptError) as exc:
        raise GenerationError(str(exc)) from None
    full_fields = {n.name: n.fields for n in available}
    return {
        "prompt_version": spec.prompt_version or PROMPT_VERSION,
        "strategy": spec.strategy,
        "profile_id": profile_id,
        "profile": spec.model_dump(),
        "note_types": [
            {**asdict(nt), "has_source_field": bool(spec.source_field) and spec.source_field in full_fields[nt.name]}
            for nt in resolved
        ],
        "params": asdict(params),
        "document": {"id": doc["id"], "title": doc["title"] or doc["filename"]},
        "lessons": lessons.for_prompt(conn, profile_id),  # shown to the model, kept here for the record
    }


def active_jobs(conn: sqlite3.Connection, doc_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM jobs j JOIN chunks c ON c.id = j.chunk_id"
        " WHERE c.document_id = ? AND j.status IN ('pending', 'leased')",
        (doc_id,),
    ).fetchone()[0]


def start_generation(conn, doc_id: int, profile_id: int, available: list[NoteType],
                     settings: Settings, now: int, deck: str | None = None) -> int:
    """`deck`: where the cards will go, else the profile's deck."""
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise GenerationError("document introuvable")
    if doc["status"] != documents.CHUNKED:
        raise GenerationError(f"le document doit être découpé (statut actuel : {doc['status']})")
    if conn.execute("SELECT 1 FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')",
                    (doc_id,)).fetchone():
        raise GenerationError("des pages sont en cours de lecture : attendez la fin ou annulez la lecture")
    if documents.has_drafts(conn, doc_id) or active_jobs(conn, doc_id):
        raise GenerationError("des cartes ont déjà été générées pour ce document")
    found = profiles.get(conn, profile_id)
    if found is None:
        raise GenerationError("profil introuvable")
    _, spec = found
    try:
        path = profiles.deck_path(deck if deck and deck.strip() else spec.deck, doc["title"] or doc["filename"])
    except profiles.ProfileError as exc:
        raise GenerationError(str(exc)) from None
    ctx = _base_context(conn, doc, profile_id, spec, available, GenParams.from_settings(settings))
    skip = left_out(conn, settings, doc_id)
    chunk_ids = [r["id"] for r in documents.chunks(conn, doc_id) if r["part_no"] not in skip]
    if not chunk_ids:
        raise GenerationError("toutes les parties sont hors plan : générez-en une depuis la vue Parties" if skip
                              else "le document n'a aucun morceau de texte")
    with queue.immediate(conn):
        batch = None
        for chunk_id in chunk_ids:
            job = _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, chunk_id), now, batch=batch)
            batch = batch or job
        conn.execute(
            "UPDATE documents SET status = ?, profile_id = ?, deck = ? WHERE id = ?",
            (documents.GENERATING, profile_id, path, doc_id),
        )
    return len(chunk_ids)


def _generated(conn: sqlite3.Connection, doc_id: int) -> tuple[sqlite3.Row, ProfileSpec]:
    """A document already generated and at rest, with its profile. With strict parts, another part may be being
    generated (app/parts.py): the callers only take chunks without an active job."""
    from app import parts

    doc = documents.get(conn, doc_id)
    if doc is None or doc["profile_id"] is None:
        raise GenerationError("aucune génération à relancer pour ce document")
    at_rest = (documents.IN_REVIEW, documents.VALIDATED, documents.IN_ANKI)
    if doc["status"] not in at_rest and not (doc["status"] == documents.GENERATING and parts.strict(doc)):
        raise GenerationError("découpage ou génération en cours : attendez la fin")
    _, spec = profiles.get(conn, doc["profile_id"]) or (None, None)
    if spec is None:
        raise GenerationError("profil introuvable")
    return doc, spec


def left_out(conn: sqlite3.Connection, settings: Settings, doc_id: int) -> frozenset[int]:
    """The parts out of the user's plan never generated: "generate all" and the updates leave them out
    (generate_part does them when asked; once generated, they are updated like the others)."""
    from app import parts

    doc = documents.get(conn, doc_id)
    aside = parts.aside(conn, settings, doc) if doc is not None else set()
    if not aside:
        return frozenset()
    generated = {r[0] for r in conn.execute("SELECT DISTINCT c.part_no FROM chunks c JOIN jobs j ON j.chunk_id = c.id"
                                            " WHERE c.document_id = ? AND c.state = 'current'", (doc_id,))}
    return frozenset(aside - generated)


def _not_in(parts: frozenset[int] | set[int]) -> str:
    """SQL: chunks `c` not in these parts (numbers: no injection)."""
    return f" AND c.part_no NOT IN ({', '.join(str(int(n)) for n in sorted(parts))})" if parts else ""


def changes(conn: sqlite3.Connection, doc_id: int, skip: frozenset[int] = frozenset()) -> dict[str, int] | None:
    """What the preparation changed since the cards were generated (None: never generated, or nothing to do). `skip`:
    the parts left out (left_out)."""
    if not documents.was_generated(conn, doc_id):
        return None
    chunks = conn.execute("SELECT COUNT(*) FROM chunks c WHERE c.document_id = ? AND c.state = 'current'"
                          " AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.chunk_id = c.id)" + _not_in(skip),
                          (doc_id,)).fetchone()[0]
    replaced, kept = conn.execute(
        "SELECT COUNT(*) FILTER (WHERE d.status = 'to_review' AND d.anki_state = 'none'), COUNT(*) FILTER (WHERE d.status != 'to_review')"
        " FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ? AND c.state != 'current'",
        (doc_id,)).fetchone()
    return {"chunks": chunks, "replaced": replaced, "kept": kept} if chunks or replaced else None


def parts(conn: sqlite3.Connection, doc_id: int) -> list[dict[str, Any]]:
    """The parts of the document's current text: pages, chunks, cards by status, and the work going on."""
    out: dict[int, dict[str, Any]] = {}
    for r in conn.execute(
        "SELECT c.id, c.part_no, c.part, c.page_start, c.page_end, (SELECT status FROM jobs j WHERE j.chunk_id = c.id"
        " ORDER BY j.id DESC LIMIT 1) AS job FROM chunks c WHERE c.document_id = ? AND c.state = 'current' ORDER BY c.idx",
        (doc_id,)):
        p = out.setdefault(r["part_no"], {"no": r["part_no"], "name": r["part"], "pages": [r["page_start"], r["page_end"]],
                                          "chunks": 0, "cards": {}, "replace": 0, "busy": 0, "failed": 0, "not_started": 0})
        p["pages"] = [min(p["pages"][0], r["page_start"]), max(p["pages"][1], r["page_end"])]
        p["chunks"] += 1
        p["busy"] += r["job"] in ("pending", "leased")
        p["failed"] += r["job"] == "failed"
        p["not_started"] += r["job"] is None
    for r in conn.execute(
        "SELECT c.part_no, d.status, COUNT(*) AS n, COUNT(*) FILTER (WHERE d.status = 'to_review' AND d.anki_state = 'none')"
        " AS replace FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ? AND c.state = 'current'"
        " GROUP BY c.part_no, d.status", (doc_id,)):
        if r["part_no"] in out:
            out[r["part_no"]]["cards"][r["status"]] = r["n"]
            out[r["part_no"]]["replace"] += r["replace"]
    return list(out.values())


def regenerate_part(conn, doc_id: int, part_no: int, replace: int, profile_id: int | None,
                    available: Callable[[], list[NoteType]], settings: Settings, now: int) -> tuple[int, int]:
    """(jobs, cards deleted): the part's chunks are generated again; its cards not reviewed (`replace`, the number the user
    agreed to lose) are deleted, those reviewed stay. `profile_id`: another profile for this time, else the document's."""
    doc, spec = _generated(conn, doc_id)
    if profile_id is not None and profile_id != doc["profile_id"]:
        found = profiles.get(conn, profile_id)
        if found is None:
            raise GenerationError("profil introuvable")
        spec = found[1]
    if conn.execute("SELECT 1 FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')",
                    (doc_id,)).fetchone():
        raise GenerationError("des pages sont en cours de lecture : attendez la fin ou annulez la lecture")
    ctx = _base_context(conn, doc, profile_id or doc["profile_id"], spec, available(), GenParams.from_settings(settings))
    with queue.immediate(conn):
        _generated(conn, doc_id)  # still at rest
        part = next((p for p in parts(conn, doc_id) if p["no"] == part_no), None)
        if part is None:
            raise GenerationError("partie introuvable : rechargez la page")
        if part["busy"]:
            raise GenerationError("cette partie est déjà en cours de génération")
        if part["replace"] != replace:
            raise GenerationError("les cartes ont changé entre-temps : rechargez la page")
        documents.remember_draft_ids(conn)
        deleted = conn.execute(
            "DELETE FROM card_drafts WHERE status = 'to_review' AND anki_state = 'none' AND chunk_id IN"
            " (SELECT id FROM chunks WHERE document_id = ? AND state = 'current' AND part_no = ?)", (doc_id, part_no)).rowcount
        rows = conn.execute("SELECT id FROM chunks WHERE document_id = ? AND state = 'current' AND part_no = ? ORDER BY idx",
                            (doc_id, part_no)).fetchall()
        batch = None
        for r in rows:
            job = _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, r["id"]), now, batch=batch)
            batch = batch or job
        conn.execute("UPDATE documents SET status = ? WHERE id = ?", (documents.GENERATING, doc_id))
    return len(rows), deleted


def generate_part(conn, doc_id: int, part_no: int, replace: int, profile_id: int | None, deck: str | None,
                  available: Callable[[], list[NoteType]], settings: Settings, now: int) -> tuple[int, int]:
    """(jobs, cards deleted): the chunks of this part without any job (never generated, or a text changed) are generated,
    with this profile (the document's by default; the first generation sets it, and the deck). Its cards not reviewed of
    passages gone (`replace`, the number the user agreed to lose) are deleted. Another part may be being generated, with
    strict parts only (app/parts.py)."""
    from app import parts as doc_parts

    doc = documents.get(conn, doc_id)
    if doc is None:
        raise GenerationError("document introuvable")
    if doc["status"] in (documents.UPLOADED, documents.EXTRACTING, documents.ERROR):
        raise GenerationError("découpage en cours : attendez la fin")
    busy = doc_parts.busy(conn, doc_id)
    if part_no in busy:
        raise GenerationError("cette partie est déjà en cours de génération")
    if busy and not doc_parts.strict(doc):
        raise GenerationError("génération en cours : attendez la fin")
    part = next((p for p in doc_parts.ranges(conn, settings, doc) if p["no"] == part_no), None)
    if part is None:
        raise GenerationError("partie introuvable : rechargez la page")
    a, b = part["pages"]
    if conn.execute("SELECT 1 FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')"
                    " AND page_no BETWEEN ? AND ?", (doc_id, a, b)).fetchone():
        raise GenerationError("des pages de cette partie sont en cours de lecture : attendez la fin ou annulez la lecture")
    pid = profile_id or doc["profile_id"]
    found = profiles.get(conn, pid) if pid is not None else None
    if found is None:
        raise GenerationError("profil introuvable")
    _, spec = found
    path = doc["deck"]
    if path is None or doc["profile_id"] is None:  # the document's first generation
        try:
            path = profiles.deck_path(deck if deck and deck.strip() else spec.deck, doc["title"] or doc["filename"])
        except profiles.ProfileError as exc:
            raise GenerationError(str(exc)) from None
    ctx = _base_context(conn, doc, pid, spec, available(), GenParams.from_settings(settings))
    with queue.immediate(conn):
        if part_no in doc_parts.busy(conn, doc_id):
            raise GenerationError("cette partie est déjà en cours de génération")
        gone = conn.execute(
            "SELECT COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ?"
            " AND c.state != 'current' AND d.status = 'to_review' AND d.anki_state = 'none'"
            " AND COALESCE(c.page_start, 0) <= ? AND COALESCE(c.page_end, 0) >= ?", (doc_id, b, a)).fetchone()[0]
        if gone != replace:
            raise GenerationError("les cartes ou le texte ont changé entre-temps : rechargez la page")
        deleted = documents.delete_replaced_drafts(conn, doc_id, (a, b))
        rows = conn.execute("SELECT c.id FROM chunks c WHERE c.document_id = ? AND c.state = 'current' AND c.part_no = ?"
                            " AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.chunk_id = c.id) ORDER BY c.idx",
                            (doc_id, part_no)).fetchall()
        if not rows and not deleted:
            raise GenerationError("rien à générer dans cette partie")
        batch = None
        for r in rows:
            job = _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, r["id"]), now, batch=batch)
            batch = batch or job
        conn.execute("UPDATE documents SET profile_id = COALESCE(profile_id, ?), deck = COALESCE(deck, ?) WHERE id = ?",
                     (pid, path, doc_id))
        if rows:
            conn.execute("UPDATE documents SET status = ? WHERE id = ?", (documents.GENERATING, doc_id))
        else:
            conn.execute("UPDATE documents SET status = ? WHERE id = ? AND status != ?",
                         (review_state(conn, doc_id), doc_id, documents.GENERATING))
    return len(rows), deleted


def generate_changes(conn, doc_id: int, replace: int, available: Callable[[], list[NoteType]], settings: Settings,
                     now: int) -> tuple[int, int]:
    """(jobs, cards deleted). `replace`: the number of cards not reviewed that the user agreed to lose."""
    doc, spec = _generated(conn, doc_id)
    if conn.execute("SELECT 1 FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')",
                    (doc_id,)).fetchone():
        raise GenerationError("des pages sont en cours de lecture : attendez la fin ou annulez la lecture")
    skip = left_out(conn, settings, doc_id)
    todo = changes(conn, doc_id, skip)
    if todo is None:
        raise GenerationError("aucun morceau modifié")
    ctx = None
    if todo["chunks"]:
        ctx = _base_context(conn, doc, doc["profile_id"], spec, available(), GenParams.from_settings(settings))
    with queue.immediate(conn):
        _generated(conn, doc_id)  # still at rest
        todo = changes(conn, doc_id, skip)
        if todo is None or todo["replaced"] != replace or (todo["chunks"] and ctx is None):
            raise GenerationError("les cartes ou le texte ont changé entre-temps : rechargez la page")
        deleted = documents.delete_replaced_drafts(conn, doc_id)
        rows = conn.execute("SELECT c.id FROM chunks c WHERE c.document_id = ? AND c.state = 'current'"
                            " AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.chunk_id = c.id)" + _not_in(skip) + " ORDER BY c.idx",
                            (doc_id,)).fetchall()
        batch = None
        for r in rows:
            job = _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, r["id"]), now, batch=batch)
            batch = batch or job
        if rows:
            conn.execute("UPDATE documents SET status = ? WHERE id = ?", (documents.GENERATING, doc_id))
    return len(rows), deleted


def retry_failed(conn, doc_id: int, available: list[NoteType], settings: Settings, now: int) -> int:
    """Run the first stage again for chunks without drafts whose last job failed."""
    doc, spec = _generated(conn, doc_id)
    ctx = _base_context(conn, doc, doc["profile_id"], spec, available, GenParams.from_settings(settings))
    rows = conn.execute(
        "SELECT c.id FROM chunks c WHERE c.document_id = ? AND c.state = 'current'"
        " AND (SELECT status FROM jobs j WHERE j.chunk_id = c.id ORDER BY j.id DESC LIMIT 1) = 'failed'"
        " AND NOT EXISTS (SELECT 1 FROM card_drafts d WHERE d.chunk_id = c.id)",
        (doc_id,),
    ).fetchall()
    if not rows:
        return 0
    with queue.immediate(conn):
        batch = None
        for r in rows:
            job = _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, r["id"]), now, batch=batch)
            batch = batch or job
        conn.execute("UPDATE documents SET status = ? WHERE id = ?", (documents.GENERATING, doc_id))
    return len(rows)


def refresh_document_status(conn: sqlite3.Connection, doc_id: int) -> None:
    """generating → in_review once no job of the document is pending or leased
    (→ validated directly when no card awaits review, e.g. nothing was worth a card)."""
    doc = documents.get(conn, doc_id)
    if doc is not None and doc["status"] == documents.GENERATING and active_jobs(conn, doc_id) == 0:
        conn.execute("UPDATE documents SET status = ? WHERE id = ?", (review_state(conn, doc_id), doc_id))


def review_state(conn: sqlite3.Connection, doc_id: int) -> str:
    """validated when no card awaits review and no chunk failed (it would need a retry), else in_review."""
    to_review = conn.execute(
        "SELECT COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND d.status = 'to_review'",
        (doc_id,),
    ).fetchone()[0]
    failed = conn.execute(
        "SELECT COUNT(*) FROM chunks c WHERE c.document_id = ? AND c.state = 'current'"
        " AND (SELECT status FROM jobs j WHERE j.chunk_id = c.id ORDER BY j.id DESC LIMIT 1) = 'failed'",
        (doc_id,),
    ).fetchone()[0]
    return documents.IN_REVIEW if to_review or failed else documents.VALIDATED


def document_id_of_job(conn: sqlite3.Connection, job_id: int) -> int | None:
    row = conn.execute(
        "SELECT c.document_id FROM jobs j JOIN chunks c ON c.id = j.chunk_id WHERE j.id = ?", (job_id,)
    ).fetchone()
    return row[0] if row else None


def progress(conn: sqlite3.Connection, doc_id: int, skip: frozenset[int] = frozenset()) -> dict[str, int]:
    """`skip`: the parts left out (left_out), not counted as chunks to generate."""
    counts = dict(
        conn.execute(
            "SELECT j.status, COUNT(*) FROM jobs j JOIN chunks c ON c.id = j.chunk_id"
            " WHERE c.document_id = ? AND c.state = 'current' GROUP BY j.status",
            (doc_id,),
        ).fetchall()
    )
    drafts = conn.execute(
        "SELECT COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ?", (doc_id,)
    ).fetchone()[0]
    chunks = conn.execute(
        "SELECT c.idx, j.status, json_extract(j.context_json, '$.stage') AS stage, j.attempts FROM chunks c"
        " LEFT JOIN jobs j ON j.id = (SELECT MAX(id) FROM jobs WHERE chunk_id = c.id)"
        " WHERE c.document_id = ? AND c.state = 'current'" + _not_in(skip) + " ORDER BY c.idx",
        (doc_id,),
    ).fetchall()
    # A chunk is as far as its latest job: the facts job creates the cards job in the same transaction.
    state = {"done": "done", "failed": "failed", "pending": "waiting", "leased": "running"}
    per_chunk = collections.Counter(state.get(r["status"], "not_started") for r in chunks)
    return {
        "jobs_pending": counts.get("pending", 0) + counts.get("leased", 0),
        "jobs_done": counts.get("done", 0),
        "jobs_failed": counts.get("failed", 0),
        "drafts": drafts,
        "changes": changes(conn, doc_id, skip),
        "chunks_total": len(chunks),
        "chunks": {k: per_chunk.get(k, 0) for k in ("done", "running", "waiting", "failed", "not_started")},
        # What the worker is on, and what waits: chunk number (1-based), pass, attempt.
        "running": [{"chunk": r["idx"] + 1, "stage": r["stage"], "attempt": r["attempts"]}
                    for r in chunks if r["status"] == "leased"],
        "waiting": [{"chunk": r["idx"] + 1, "stage": r["stage"]} for r in chunks if r["status"] == "pending"],
    }


def _source_value(chunk: ChunkInput) -> str:
    if chunk.page_start and chunk.page_end and chunk.page_end != chunk.page_start:
        return f"{chunk.doc_title} — p. {chunk.page_start}–{chunk.page_end}"
    return f"{chunk.doc_title} — p. {chunk.page_start}" if chunk.page_start else chunk.doc_title


def insert_drafts(conn, job_id: int, chunk: ChunkInput, ctx: dict, drafts: list[Draft]) -> None:
    spec = ProfileSpec.model_validate(ctx["profile"])
    with_source = {n["name"] for n in ctx["note_types"] if n.get("has_source_field")}
    tags = " ".join(dict.fromkeys([*spec.tags, f"src::{profiles.slug(chunk.doc_title)}"]))
    for d in drafts:
        fields = dict(d.fields)
        if d.note_type in with_source:
            fields[spec.source_field] = _source_value(chunk)
        conn.execute(
            "INSERT INTO card_drafts (id, chunk_id, job_id, note_type, fields_json, tags, source_excerpt, importance,"
            " status, excerpt_found, zone_id) VALUES (?, ?, ?, ?, ?, ?, ?, ?, 'to_review', ?, ?)",
            (documents.next_draft_id(conn), chunk.id, job_id, d.note_type, json.dumps(fields, ensure_ascii=False), tags,
             d.source_excerpt, d.importance, int(d.excerpt_found), d.zone_id),
        )


def handle_generate_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of `generate` jobs (runs inside queue.complete()'s transaction)."""
    if job["context_json"] and '"trial"' in job["context_json"] and "trial" in json.loads(job["context_json"]):
        from app import lab  # a Laboratory trial: same validation, output to the trial

        return lab.handle_trial_result(conn, job, raw, now)
    if job["context_json"] and '"figure_match"' in job["context_json"]:
        from app import figures  # a figure described after the cards: which of them it illustrates

        return figures.handle_match_result(conn, job, raw, now)
    if not job["context_json"] or job["chunk_id"] is None:
        return  # a generate job created by hand (tests, CLI): nothing to process
    ctx = json.loads(job["context_json"])
    spec = ProfileSpec.model_validate(ctx["profile"])
    note_types = [_note_type_from(n) for n in ctx["note_types"]]
    chunk = chunk_input(conn, job["chunk_id"])
    data = parse_content(raw)

    if ctx["stage"] == "facts":
        facts = validate_facts(data, chunk.text)
        kept = select_facts(facts, spec.min_importance)
        conn.execute("UPDATE jobs SET error = ? WHERE id = ?", (facts_summary(facts, kept), job["id"]))
        if kept:
            _enqueue_stage(conn, ctx, "cards", chunk, now, kept, batch=job["batch"])  # the launch stays a block
        else:
            refresh_document_status(conn, ctx["document"]["id"])
        return

    facts = [Fact(**f) for f in ctx.get("facts", [])]
    figures = tuple(ctx.get("figures", ()))
    outcome = validate_cards(data, ctx["stage"], chunk.text, spec, note_types, facts, figures)
    insert_drafts(conn, job["id"], chunk, ctx, outcome.drafts)
    if outcome.summary():
        conn.execute("UPDATE jobs SET error = ? WHERE id = ?", (outcome.summary(), job["id"]))
    refresh_document_status(conn, ctx["document"]["id"])



# --- direct run (development tools, no queue, no worker) ---------------------------------------


@dataclass
class DirectResult:
    strategy: str
    facts: list[Fact] | None
    kept_facts: list[Fact] | None
    outcome: CardsOutcome
    seconds: float
    calls: list[dict] = field(default_factory=list)  # stage, seconds, tokens, thinking chars


def run_direct(
    chunk: ChunkInput,
    spec: ProfileSpec,
    note_types: list[NoteType],
    strategy: str,
    call: Callable[[LLMRequest], Any],
    params: GenParams,
    max_attempts: int = 3,
    lessons_shown: list[dict] = (),
) -> DirectResult:
    """Same requests and validation as the queue, calling the engine directly."""
    calls: list[dict] = []

    def ask(stage, facts=None):
        request = build_request(stage, spec, note_types, chunk, params, facts, lessons_shown)
        last_error = None
        for _ in range(max_attempts):
            started = time.monotonic()
            raw = call(request)
            info = {"stage": stage, "seconds": round(time.monotonic() - started, 1)}
            try:
                response = ollama.parse_response(raw)
                info.update(output_tokens=response.output_tokens, thinking_chars=len(response.thinking or ""))
            except ollama.InvalidLLMResponse:
                pass
            calls.append(info)
            try:
                return parse_content(raw)
            except InvalidResult as exc:
                last_error = exc
                info["invalid"] = str(exc)
        raise last_error

    started = time.monotonic()
    if strategy == "single":
        outcome = validate_cards(ask("single"), "single", chunk.text, spec, note_types, figures=chunk.figures)
        return DirectResult(strategy, None, None, outcome, round(time.monotonic() - started, 1), calls)
    facts = validate_facts(ask("facts"), chunk.text)
    kept = select_facts(facts, spec.min_importance)
    if kept:
        outcome = validate_cards(ask("cards", kept), "cards", chunk.text, spec, note_types, kept, chunk.figures)
    else:
        outcome = CardsOutcome([])
    return DirectResult(strategy, facts, kept, outcome, round(time.monotonic() - started, 1), calls)
