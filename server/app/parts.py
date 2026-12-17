"""The parts of a document, each prepared, generated and reviewed on its own (docs/design.md §7, "Independent parts").

A part is where it starts in the layout (a level-1 heading, or the user's cut, even on a page not read yet: an empty
part), and its pages run to the next one (`pdf.part_ranges`). Its chunks carry its number (`chunks.part_no`).

With strict parts (`pdf.Rules.strict_parts`, the default for documents uploaded since 0.7.0), no chunk crosses the border
of a part: the preparation of a part can then change, and another part be generated, while one is being generated.
Only the pages of the parts being generated are locked, with a page of margin on each side (`locked_pages`).
"""

import json
import sqlite3
from typing import Any

from app import documents, occlusion, reading
from app.config import Settings
from app.pipeline import pdf
from app.pipeline.extractor import layout_path

ACTIVE = "status IN ('pending', 'leased')"


def _rules(doc: sqlite3.Row) -> pdf.Rules:
    try:
        return pdf.Rules.parse(json.loads(doc["prep_rules_json"]) if doc["prep_rules_json"] else None)
    except ValueError:
        return pdf.Rules()


def strict(doc: sqlite3.Row) -> bool:
    return _rules(doc).strict_parts


def auto(doc: sqlite3.Row) -> bool:
    """The level-1 headings start parts: the documents of before 0.10.0, and the ones the user asked it for."""
    return _rules(doc).auto_parts


def _layout(settings: Settings, doc: sqlite3.Row) -> list[dict]:
    path = layout_path(settings, doc["sha256"])
    try:
        return json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    except (OSError, ValueError):
        return []


def ranges(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row) -> list[dict[str, Any]]:
    """[{no, name, pages: [first, last]}] in order; [] before the first extraction."""
    layout = _layout(settings, doc)
    if not layout:
        return []
    found = {p["no"]: p for page in layout for p in page.get("parts") or []}
    names = {r["part_no"]: r["part"] for r in conn.execute(
        "SELECT part_no, part FROM chunks WHERE document_id = ? AND state = 'current' GROUP BY part_no", (doc["id"],))}
    count = max([*found, *names, 0]) + 1
    starts = [found.get(n) or {"no": n, "name": names.get(n, ""), "page": 1 if n == 0 else 0, "top": True}
              for n in range(count)]
    starts[0] = {**starts[0], "page": 1}
    if 0 not in found:  # the first part starts with the document (page 0): not on a page of the layout
        first = _rules(doc).first_part_rule()
        starts[0].update(aside=bool(first and first.aside), marked_only=bool(first and first.marked_only))
    spans = pdf.part_ranges(starts, len(layout))
    return [{"no": s["no"], "name": names.get(s["no"]) or s.get("name") or doc["title"] or doc["filename"],
             "pages": list(span), "aside": bool(s.get("aside")), "marked_only": bool(s.get("marked_only"))}
            for s, span in zip(starts, spans)]


def aside(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row) -> set[int]:
    """The parts out of the user's plan: "generate all" leaves them out (generate_part does them, when asked)."""
    return {p["no"] for p in ranges(conn, settings, doc) if p["aside"]}


def busy(conn: sqlite3.Connection, doc_id: int) -> set[int]:
    """The parts with chunks being generated."""
    return {r[0] for r in conn.execute(
        f"SELECT DISTINCT c.part_no FROM jobs j JOIN chunks c ON c.id = j.chunk_id WHERE c.document_id = ? AND j.{ACTIVE}"
        " AND c.state = 'current'", (doc_id,))}


def locked_pages(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row) -> dict[int, str]:
    """page → the name of the part being generated that locks it (with a page of margin on each side)."""
    working = busy(conn, doc["id"])
    out: dict[int, str] = {}
    for part in ranges(conn, settings, doc):
        if part["no"] in working:
            for n in range(part["pages"][0] - 1, part["pages"][1] + 2):
                out.setdefault(n, part["name"])
    return out


def lock_reason(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row, pages: set[int] | None) -> str | None:
    """Why these pages cannot change now (None: they can). `pages` None: the whole document (the chunk size, the rule
    itself). Without strict parts, any generation locks the whole document, as before 0.7.0."""
    if doc["purged_at"]:
        return "le PDF d'origine a été purgé"
    if doc["status"] != documents.GENERATING and not busy(conn, doc["id"]):
        return None
    if pages is None or not strict(doc):
        return "la génération des cartes est en cours"
    locked = locked_pages(conn, settings, doc)
    hit = sorted(n for n in pages if n in locked)
    if hit:
        return f"la partie « {locked[hit[0]]} » est en cours de génération (page {hit[0]}) : attendez la fin"
    return None


# The steps of the parts, for the progress of a document (the home page, the document's head): a part's state → its step.
PHASES = {"prepare": "prepare", "ready": "ready", "changed": "ready", "generating": "running", "failed": "running",
          "review": "review", "send": "reviewed", "done": "reviewed", "anki": "anki", "aside": "aside"}


def progress(overview: list[dict[str, Any]]) -> dict[str, int]:
    """How many parts are at each step; the parts without text count nowhere."""
    out = dict.fromkeys(("prepare", "ready", "running", "review", "reviewed", "anki", "aside"), 0)
    for p in overview:
        if p["state"] in PHASES:
            out[PHASES[p["state"]]] += 1
    return out


def overview(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row,
             stats: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Every part, with or without text: `stats` (generation.parts: chunks, jobs, cards) completed with its pages, what is
    left to prepare, the cards to send, and its state (the next thing to do)."""
    by_no = {p["no"]: p for p in stats}
    doc_id = doc["id"]
    to_read = [r[0] for r in conn.execute(
        "SELECT page_no FROM document_pages WHERE document_id = ? AND needs_ocr = 1", (doc_id,))]
    read = reading.state(conn, doc_id)
    unvalidated = [int(n) for n, e in read["pages"].items() if e["text"] is not None and not e["validated"]]
    unvalidated += [z["page"] for z in read["zones"] if z["text"] is not None and not z["validated"]]
    reading_now = [int(n) for n, e in read["pages"].items() if e["job"] in ("waiting", "running")]
    reading_now += [z["page"] for z in read["zones"] if z["job"] in ("waiting", "running")]
    failed = sorted([int(n) for n, e in read["pages"].items() if e["job"] == "failed"]
                    + [z["page"] for z in read["zones"] + occlusion.state(conn, doc_id) if z["job"] == "failed"])
    cards = {r["part_no"]: r for r in conn.execute(
        "SELECT c.part_no, COUNT(*) FILTER (WHERE d.status IN ('accepted', 'edited') AND d.anki_state != 'synced') AS to_send,"
        " COUNT(*) FILTER (WHERE d.anki_state = 'synced') AS in_anki FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND c.state = 'current' GROUP BY c.part_no", (doc_id,))}
    generated = documents.was_generated(conn, doc_id)
    gone = conn.execute(
        "SELECT c.page_start, c.page_end, COUNT(*) AS n FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND c.state != 'current' AND d.status = 'to_review' AND d.anki_state = 'none'"
        " GROUP BY c.id", (doc_id,)).fetchall()
    out = []
    for part in ranges(conn, settings, doc) or [{"no": p["no"], "name": p["name"], "pages": p["pages"], "aside": False, "marked_only": False} for p in stats]:
        a, b = part["pages"]
        inside = lambda pages: sum(a <= n <= b for n in pages)  # noqa: E731
        s = by_no.get(part["no"], {"chunks": 0, "cards": {}, "replace": 0, "busy": 0, "failed": 0, "not_started": 0})
        c = cards.get(part["no"])
        p = {**s, **part,
             # only the zones circled count: its pages are not read whole
             "to_read": 0 if part["marked_only"] else inside(to_read), "to_validate": inside(unvalidated), "reading": inside(reading_now),
             "read_failed": [n for n in failed if a <= n <= b],  # the pages of the readings that failed, once per reading
             "to_send": c["to_send"] if c else 0, "in_anki": c["in_anki"] if c else 0,
             # cards not reviewed of passages gone from this part: deleted when it is generated again
             "replace_gone": sum(g["n"] for g in gone if g["page_start"] <= b and g["page_end"] >= a)}
        total = sum(p["cards"].values())
        # generated before: some of its chunks were, or it has cards (a text changed since), or the whole document was
        # generated at once (without strict parts)
        before = p["chunks"] > p["not_started"] or total or p["replace_gone"] or (generated and not strict(doc))
        p["state"] = (
            "generating" if p["busy"] else
            "failed" if p["failed"] else
            "aside" if p["aside"] and not before else  # out of the plan, never generated: left alone
            "prepare" if p["to_read"] or p["to_validate"] or p["reading"] else
            "ready" if p["not_started"] and not before else
            "changed" if p["not_started"] or p["replace_gone"] else
            "review" if p["cards"].get("to_review") else
            "send" if p["to_send"] else
            "anki" if p["in_anki"] else
            "done" if total else
            "empty")
        out.append(p)
    return out
