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
import re
import sqlite3
import time
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from difflib import SequenceMatcher
from typing import Any

from app import documents, profiles, queue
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
CHARS_PER_TOKEN_PROMPT = 3  # conservative for num_ctx (the chunker uses 4)
CTX_STEP = 4096
MIN_CTX = 8192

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


@dataclass
class Fact:
    index: int  # 1-based, as shown to the model in pass 2
    text: str
    kind: str
    importance: int
    source_excerpt: str
    excerpt_found: bool


@dataclass
class Draft:
    note_type: str
    fields: dict[str, str]
    importance: int
    source_excerpt: str
    excerpt_found: bool
    fact: int | None = None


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


def _card_item(nt: NoteType, stage: str) -> dict:
    props: dict[str, Any] = {f: {"type": "string"} for f in nt.fields}
    if stage == "single":
        props["importance"] = _IMPORTANCE
        props["source_excerpt"] = {"type": "string"}
        extra = ["importance", "source_excerpt"]
    else:
        props["fact"] = {"type": "integer", "minimum": 1}
        extra = ["fact"]
    return {"type": "object", "properties": props, "required": [*nt.fields, *extra]}


def cards_schema(note_types: list[NoteType], stage: str) -> dict:
    """One array per note type, built from the note type's real fields."""
    return {
        "type": "object",
        "properties": {nt.name: {"type": "array", "items": _card_item(nt, stage)} for nt in note_types},
        "required": [nt.name for nt in note_types],
    }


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

LANGUAGE_RULES = {
    "fr": "Write everything in French. Keep technical terms, acronyms, radio calls and proper names "
    "in their original language.",
    "en": "Write everything in English. Keep technical terms, acronyms, radio calls and proper names "
    "in their original language.",
    "source": "Write everything in the language of the passage.",
}


def _common_rules(spec: ProfileSpec) -> str:
    return f"""Learner and goal: {spec.goal.strip()}

Importance scale, relative to that goal:
5 = must be known by heart to do the job; 4 = important, used regularly; 3 = useful to know;
2 = detail; 1 = trivia or background. Be strict: few facts deserve a 5.

Never use legal notices, copyright lines, tables of contents, acknowledgements, changelogs,
contact details or document metadata.
{LANGUAGE_RULES[spec.language]}
"source_excerpt": copy verbatim, character for character, the shortest sentence(s) of the passage
that support it. Never paraphrase it."""


CARD_FORM_RULES = """Card form:
- Never name the document, the organisation or the source ("In <organisation>, ...", "According to
  the SOP, ...", "In this manual, ..."): the learner knows where the cards come from. Add context only
  when the question would be ambiguous without it, in as few words as possible.
- One question per card. Never ask two things in one question: split it into two cards
  (e.g. "What is the maximum speed, and at which altitude?" becomes two cards).
- The answer is as short as possible: words, not sentences, when words suffice.
- When several items must be recalled, give the expected count in parentheses at the end of the
  question, e.g. "Which ...? (3)", and write the answer as a list, one item per line starting with "- ".
- The answer never appears in the question, and every question has an answer.
- Keep the examples the passage gives (a value, a call, a format) in the answer, e.g. "e.g. 100 | Redeye".
- Several short cards are better than one overloaded card."""


def _type_rules(note_types: list[NoteType]) -> str:
    lines = []
    for nt in note_types:
        first, others = nt.fields[0], nt.fields[1:]
        optional = f' Other fields ({", ".join(others)}) are optional: a short complement, or "".' if others else ""
        if nt.kind == "cloze":
            lines.append(
                f'- "{nt.name}" (cloze): for definitions, lists, sequences and key sentences. Field "{first}": '
                "a short self-contained sentence where the information to recall is hidden as {{c1::...}} "
                "(number the deletions c1, c2, ...); hide what must be recalled, not trivial words. "
                "No preamble naming the source." + optional
            )
        else:
            answer = f' Field "{others[0]}": the short answer.' if others else ""
            rest = f' Other fields ({", ".join(others[1:])}) are optional, or "".' if len(others) > 1 else ""
            lines.append(
                f'- "{nt.name}" (question/answer): for a precise question with a short answer (a term and its '
                f'meaning, a number, a condition, a reason, who does what). Field "{first}": the question.'
                f"{answer}{rest} Never use {{{{c1::...}}}} in it."
            )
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


def _profile_extras(spec: ProfileSpec, note_types: list[NoteType]) -> str:
    parts = []
    if spec.instructions.strip():
        parts.append(f"Additional instructions:\n{spec.instructions.strip()}")
    if spec.examples:
        shown = []
        for e in spec.examples:
            name, fields = _example_fields(e, note_types)
            shown.append({"note_type": name, **fields, "importance": e.importance})
        parts.append("Examples of good cards (for their form only):\n" + json.dumps(shown, ensure_ascii=False, indent=1))
    return "\n\n".join(parts)


def system_prompt(stage: str, spec: ProfileSpec, note_types: list[NoteType]) -> str:
    if stage == "facts":
        task = """You select, in a passage of a document, the facts worth memorizing with flashcards.
Do not write cards: list facts.
- Select what the learner must apply or recall to do the job (see the goal). Skip descriptive
  background: history, motivation, statistics and figures that describe rather than prescribe
  (e.g. "the year a rule was introduced", "how many people usually attend"), unless the goal
  asks for them.
- A fact states the context it needs (which procedure, role, phase...) but never the name of the
  document or organisation. Keep exact numbers, units, names and quoted wording.
- Keep the examples the passage gives (a call, a value, a format) in the fact.
- Keep a list or a sequence together as one fact of kind "list" or "procedure".
- kind: definition | list | procedure | number | rule | term | other.
- List the facts of importance 2 or more and rate each honestly; an empty list is a valid answer."""
    elif stage == "cards":
        task = f"""You write Anki flashcards for facts selected beforehand from a passage of a document.
The numbered facts are given with the passage; the passage is there for context and exact wording.
- Write cards for every fact and set "fact" to its number.
- Usually one card per fact. A fact of kind list or procedure may give several cards, or one cloze
  card with one deletion per item.
- Never write two cards that ask the same thing (in particular never both a question/answer card
  and a cloze card for the same fact). At most {spec.max_cards_per_chunk} cards.
- Atomic: one idea to recall per card.

{CARD_FORM_RULES}

Card types:
{_type_rules(note_types)}"""
    else:
        task = f"""You turn a passage of a document into Anki flashcards: select what is worth learning,
then write the cards.
- One card per fact. Never write two cards for the same fact (in particular never both a
  question/answer card and a cloze card for it).
- Only facts of importance {spec.min_importance} or more; at most {spec.max_cards_per_chunk} cards.
  An empty list is a valid answer if nothing is worth learning.
- Atomic: one idea to recall per card. A long list or sequence becomes several cards, or one cloze
  card with one deletion per item.

{CARD_FORM_RULES}

Card types:
{_type_rules(note_types)}"""
    sections = [task, _common_rules(spec), _profile_extras(spec, note_types), "Answer with the JSON object only."]
    return "\n\n".join(s for s in sections if s)


def user_prompt(chunk: ChunkInput, facts: list[Fact] | None = None) -> str:
    pages = f"{chunk.page_start}–{chunk.page_end}" if chunk.page_start else "?"
    head = f"Document: {chunk.doc_title}\nSection: {chunk.heading_path or '—'}\nPages: {pages}\n\n"
    if facts is not None:
        listed = "\n".join(f"{f.index}. [{f.kind}, importance {f.importance}] {f.text}" for f in facts)
        head += f"Facts to turn into cards:\n{listed}\n\n"
    return f"{head}<passage>\n{chunk.text}\n</passage>"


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
) -> LLMRequest:
    think = stage in ("single", "facts")
    max_output = params.think_max_tokens if think else params.max_tokens
    system = system_prompt(stage, spec, note_types)
    user = user_prompt(chunk, facts if stage == "cards" else None)
    schema = facts_schema() if stage == "facts" else cards_schema(note_types, stage)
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


def excerpt_found(excerpt: str, chunk_text: str) -> bool:
    """The quoted excerpt is in the chunk (after normalization), or nearly so."""
    ex, src = _norm(excerpt).strip(" .\"'"), _norm(chunk_text)
    if len(ex) < 8:
        return False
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


def validate_facts(data: dict, chunk_text: str) -> list[Fact]:
    items = data.get("facts")
    if not isinstance(items, list):
        raise InvalidResult('clé "facts" absente ou invalide')
    facts, seen = [], set()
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
        kind = item.get("kind") if item.get("kind") in FACT_KINDS else "other"
        facts.append(Fact(len(facts) + 1, text.strip(), kind, item["importance"], excerpt.strip(),
                          excerpt_found(excerpt, chunk_text)))
    return facts


def select_facts(facts: list[Fact], min_importance: int) -> list[Fact]:
    """Facts above the threshold, renumbered 1..n for pass 2."""
    kept = [f for f in facts if f.importance >= min_importance]
    return [Fact(i + 1, f.text, f.kind, f.importance, f.source_excerpt, f.excerpt_found) for i, f in enumerate(kept)]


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
) -> CardsOutcome:
    if not any(nt.name in data for nt in note_types):
        raise InvalidResult("aucun type de note attendu dans la réponse")
    by_index = {f.index: f for f in facts or []}
    outcome = CardsOutcome([])
    seen = set()
    for nt in note_types:
        items = data.get(nt.name, [])
        if not isinstance(items, list):
            outcome.dropped["liste invalide"] += 1
            continue
        for item in items:
            if not isinstance(item, dict):
                outcome.dropped["carte invalide"] += 1
                continue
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
            else:
                importance = item.get("importance")
                if not _is_importance(importance):
                    outcome.dropped["importance invalide"] += 1
                    continue
                if importance < spec.min_importance:
                    outcome.dropped["importance sous le seuil"] += 1
                    continue
                excerpt = item.get("source_excerpt") if isinstance(item.get("source_excerpt"), str) else ""
                excerpt = excerpt.strip()
                found = excerpt_found(excerpt, chunk_text)
            key = _norm(re.sub(r"\{\{c\d+::(.*?)(::.*?)?\}\}", r"\1", fields[nt.fields[0]]))
            if key in seen:
                outcome.dropped["doublon"] += 1
                continue
            seen.add(key)
            outcome.drafts.append(Draft(nt.name, fields, importance, excerpt, found, fact_index))
    if len(outcome.drafts) > spec.max_cards_per_chunk:
        ranked = sorted(outcome.drafts, key=lambda d: -d.importance)  # stable: keeps the model's order
        extra = len(outcome.drafts) - spec.max_cards_per_chunk
        outcome.drafts = ranked[: spec.max_cards_per_chunk]
        outcome.dropped["au-delà du maximum"] += extra
    return outcome


# --- database side ---------------------------------------------------------------------------


def chunk_input(conn: sqlite3.Connection, chunk_id: int) -> ChunkInput:
    row = conn.execute(
        "SELECT c.id, c.text, c.heading_path, c.page_start, c.page_end, d.title, d.filename"
        " FROM chunks c JOIN documents d ON d.id = c.document_id WHERE c.id = ?",
        (chunk_id,),
    ).fetchone()
    return ChunkInput(row["id"], row["text"], row["heading_path"] or "", row["page_start"], row["page_end"],
                      row["title"] or row["filename"])


def _note_type_from(d: dict) -> NoteType:
    return NoteType(d["id"], d["name"], d["kind"], list(d["fields"]), d["sort_field"], d.get("stock_kind", 0))


def _first_stage(spec: ProfileSpec) -> str:
    return "single" if spec.strategy == "single" else "facts"


def _enqueue_stage(conn, ctx: dict, stage: str, chunk: ChunkInput, now: int, facts: list[Fact] | None = None) -> int:
    spec = ProfileSpec.model_validate(ctx["profile"])
    note_types = [_note_type_from(n) for n in ctx["note_types"]]
    params = GenParams(**ctx["params"])
    request = build_request(stage, spec, note_types, chunk, params, facts)
    job_ctx = {**{k: v for k, v in ctx.items() if k != "facts"}, "stage": stage, "chunk_id": chunk.id}
    if facts is not None:
        job_ctx["facts"] = [asdict(f) for f in facts]
    return queue.enqueue(conn, "generate", params.model, request, now, chunk_id=chunk.id, context=job_ctx)


def _base_context(conn, doc: sqlite3.Row, profile_id: int, spec: ProfileSpec,
                  available: list[NoteType], params: GenParams) -> dict:
    try:
        resolved = profiles.resolve_note_types(spec, available)
    except profiles.ProfileError as exc:
        raise GenerationError(str(exc)) from None
    full_fields = {n.name: n.fields for n in available}
    return {
        "prompt_version": PROMPT_VERSION,
        "strategy": spec.strategy,
        "profile_id": profile_id,
        "profile": spec.model_dump(),
        "note_types": [
            {**asdict(nt), "has_source_field": bool(spec.source_field) and spec.source_field in full_fields[nt.name]}
            for nt in resolved
        ],
        "params": asdict(params),
        "document": {"id": doc["id"], "title": doc["title"] or doc["filename"]},
    }


def active_jobs(conn: sqlite3.Connection, doc_id: int) -> int:
    return conn.execute(
        "SELECT COUNT(*) FROM jobs j JOIN chunks c ON c.id = j.chunk_id"
        " WHERE c.document_id = ? AND j.status IN ('pending', 'leased')",
        (doc_id,),
    ).fetchone()[0]


def start_generation(conn, doc_id: int, profile_id: int, available: list[NoteType],
                     settings: Settings, now: int) -> int:
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise GenerationError("document introuvable")
    if doc["status"] != documents.CHUNKED:
        raise GenerationError(f"le document doit être découpé (statut actuel : {doc['status']})")
    if documents.has_drafts(conn, doc_id) or active_jobs(conn, doc_id):
        raise GenerationError("des cartes ont déjà été générées pour ce document")
    found = profiles.get(conn, profile_id)
    if found is None:
        raise GenerationError("profil introuvable")
    _, spec = found
    ctx = _base_context(conn, doc, profile_id, spec, available, GenParams.from_settings(settings))
    chunk_ids = [r["id"] for r in documents.chunks(conn, doc_id)]
    if not chunk_ids:
        raise GenerationError("le document n'a aucun morceau de texte")
    with queue.immediate(conn):
        for chunk_id in chunk_ids:
            _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, chunk_id), now)
        conn.execute(
            "UPDATE documents SET status = ?, profile_id = ?, deck = ? WHERE id = ?",
            (documents.GENERATING, profile_id, spec.deck, doc_id),
        )
    return len(chunk_ids)


def retry_failed(conn, doc_id: int, available: list[NoteType], settings: Settings, now: int) -> int:
    """Run the first stage again for chunks without drafts whose last job failed."""
    doc = documents.get(conn, doc_id)
    if doc is None or doc["profile_id"] is None:
        raise GenerationError("aucune génération à relancer pour ce document")
    _, spec = profiles.get(conn, doc["profile_id"]) or (None, None)
    if spec is None:
        raise GenerationError("profil introuvable")
    ctx = _base_context(conn, doc, doc["profile_id"], spec, available, GenParams.from_settings(settings))
    rows = conn.execute(
        "SELECT c.id FROM chunks c WHERE c.document_id = ?"
        " AND (SELECT status FROM jobs j WHERE j.chunk_id = c.id ORDER BY j.id DESC LIMIT 1) = 'failed'"
        " AND NOT EXISTS (SELECT 1 FROM card_drafts d WHERE d.chunk_id = c.id)",
        (doc_id,),
    ).fetchall()
    if not rows:
        return 0
    with queue.immediate(conn):
        for r in rows:
            _enqueue_stage(conn, ctx, _first_stage(spec), chunk_input(conn, r["id"]), now)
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
        "SELECT COUNT(*) FROM chunks c WHERE c.document_id = ?"
        " AND (SELECT status FROM jobs j WHERE j.chunk_id = c.id ORDER BY j.id DESC LIMIT 1) = 'failed'",
        (doc_id,),
    ).fetchone()[0]
    return documents.IN_REVIEW if to_review or failed else documents.VALIDATED


def document_id_of_job(conn: sqlite3.Connection, job_id: int) -> int | None:
    row = conn.execute(
        "SELECT c.document_id FROM jobs j JOIN chunks c ON c.id = j.chunk_id WHERE j.id = ?", (job_id,)
    ).fetchone()
    return row[0] if row else None


def progress(conn: sqlite3.Connection, doc_id: int) -> dict[str, int]:
    counts = dict(
        conn.execute(
            "SELECT j.status, COUNT(*) FROM jobs j JOIN chunks c ON c.id = j.chunk_id"
            " WHERE c.document_id = ? GROUP BY j.status",
            (doc_id,),
        ).fetchall()
    )
    drafts = conn.execute(
        "SELECT COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ?", (doc_id,)
    ).fetchone()[0]
    chunks = conn.execute(
        "SELECT c.idx, j.status, json_extract(j.context_json, '$.stage') AS stage, j.attempts FROM chunks c"
        " LEFT JOIN jobs j ON j.id = (SELECT MAX(id) FROM jobs WHERE chunk_id = c.id)"
        " WHERE c.document_id = ? ORDER BY c.idx",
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
            "INSERT INTO card_drafts (chunk_id, job_id, note_type, fields_json, tags, source_excerpt, importance,"
            " status, excerpt_found) VALUES (?, ?, ?, ?, ?, ?, ?, 'to_review', ?)",
            (chunk.id, job_id, d.note_type, json.dumps(fields, ensure_ascii=False), tags,
             d.source_excerpt, d.importance, int(d.excerpt_found)),
        )


def handle_generate_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of `generate` jobs (runs inside queue.complete()'s transaction)."""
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
        note = f"{len(kept)} fait(s) retenu(s) sur {len(facts)}"
        conn.execute("UPDATE jobs SET error = ? WHERE id = ?", (note, job["id"]))
        if kept:
            _enqueue_stage(conn, ctx, "cards", chunk, now, kept)
        else:
            refresh_document_status(conn, ctx["document"]["id"])
        return

    facts = [Fact(**f) for f in ctx.get("facts", [])]
    outcome = validate_cards(data, ctx["stage"], chunk.text, spec, note_types, facts)
    insert_drafts(conn, job["id"], chunk, ctx, outcome.drafts)
    if outcome.summary():
        conn.execute("UPDATE jobs SET error = ? WHERE id = ?", (outcome.summary(), job["id"]))
    refresh_document_status(conn, ctx["document"]["id"])


HOOKS: dict[str, queue.ResultHook] = {"generate": handle_generate_result}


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
) -> DirectResult:
    """Same requests and validation as the queue, calling the engine directly."""
    calls: list[dict] = []

    def ask(stage, facts=None):
        request = build_request(stage, spec, note_types, chunk, params, facts)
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
        outcome = validate_cards(ask("single"), "single", chunk.text, spec, note_types)
        return DirectResult(strategy, None, None, outcome, round(time.monotonic() - started, 1), calls)
    facts = validate_facts(ask("facts"), chunk.text)
    kept = select_facts(facts, spec.min_importance)
    if kept:
        outcome = validate_cards(ask("cards", kept), "cards", chunk.text, spec, note_types, kept)
    else:
        outcome = CardsOutcome([])
    return DirectResult(strategy, facts, kept, outcome, round(time.monotonic() - started, 1), calls)
