"""Figures on cards: a page zone the user described, shown under the answer of the cards about it (docs/design.md §7).

The model proposes one per card (generation: "[Figure n]" in the passage, `figure` in its answer); the user keeps it,
changes it or removes it in the review. In Anki, the image is added to the answer field by the server, never by the model.

A figure validated once the cards of its page exist (`suggest`): the model reads its description and those cards, and
proposes it to the ones it illustrates (`card_drafts.suggested_zone_id`); the user adds it or ignores it.
"""

import json
import logging
import sqlite3
from pathlib import Path
from typing import Any

from app import queue, reading
from app.config import Settings
from app.llm.request import LLMRequest, Message
from app.pipeline.render import render_page
from app.queue import InvalidResult

log = logging.getLogger("cardfactory.figures")

MATCH_MAX_CARDS = 60  # a page's cards: more is unusual, and the rest keep "Ajouter un schéma"
MATCH_MAX_TOKENS = 512
MATCH_SCHEMA = {"type": "object", "properties": {"cards": {"type": "array", "items": {"type": "integer"}}},
                "required": ["cards"]}


def image_file(settings: Settings, sha256: str, zone: Any) -> Path:
    """The zone as the model, the review and Anki see it (RenderError when impossible)."""
    return render_page(settings, sha256, zone["page_no"], reading.IMAGE_WIDTH, fmt="jpg",
                       timeout=reading.RENDER_TIMEOUT, clip=tuple(zone[k] for k in ("x0", "y0", "x1", "y1")))


def image_name(instance: str, zone_id: int) -> str:
    """In the user's media folder, shared by all their notes: the instance keeps it unique."""
    return f"cf-{instance}-z{zone_id}.jpg"


class FigureError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def for_document(conn: sqlite3.Connection, doc_id: int) -> list[dict[str, Any]]:
    """The described figures a card of this document can show."""
    rows = conn.execute("SELECT id, page_no, text FROM page_zones WHERE document_id = ? AND validated = 1 AND kind = 'figure'"
                        " ORDER BY page_no, y0, x0, id", (doc_id,)).fetchall()
    return [{"id": r["id"], "page": r["page_no"], "text": r["text"]} for r in rows]


def set_figure(conn: sqlite3.Connection, draft_id: int, zone_id: int | None) -> None:
    """Show this figure under the card's answer (None: none). Not once the card is in Anki, like its text."""
    draft = conn.execute("SELECT d.anki_state, d.zone_id, c.document_id FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                         " WHERE d.id = ?", (draft_id,)).fetchone()
    if draft is None:
        raise FigureError("carte introuvable", 404)
    if draft["anki_state"] != "none":
        raise FigureError("carte déjà ajoutée à Anki : elle ne se modifie plus ici")
    if zone_id is not None and conn.execute("SELECT 1 FROM page_zones WHERE id = ? AND document_id = ? AND validated = 1",
                                            (zone_id, draft["document_id"])).fetchone() is None:
        raise FigureError("schéma introuvable dans ce document (il doit être décrit et validé)", 422)
    conn.execute("UPDATE card_drafts SET suggested_zone_id = NULL WHERE id = ?", (draft_id,))  # decided
    if zone_id != draft["zone_id"]:  # changed since the last .apkg file: to export again
        conn.execute("UPDATE card_drafts SET zone_id = ?, figure_media_synced = 0, exported_at = NULL WHERE id = ?",
                     (zone_id, draft_id))


def dismiss_suggestion(conn: sqlite3.Connection, draft_id: int) -> None:
    """The user does not want the proposed figure."""
    if conn.execute("UPDATE card_drafts SET suggested_zone_id = NULL WHERE id = ?", (draft_id,)).rowcount == 0:
        raise FigureError("carte introuvable", 404)


# --- proposing a figure described after the cards -----------------------------------------------

_flat = lambda s: " ".join(s.split())  # noqa: E731 - the chunking may join the lines of a description


def candidates(conn: sqlite3.Connection, zone: sqlite3.Row) -> list[sqlite3.Row]:
    """The cards of the zone's page that could show it: still changeable here, without a figure, not rejected, and made
    from a passage that did not have this figure yet (otherwise the generation already decided)."""
    rows = conn.execute(
        "SELECT d.id, d.fields_json, c.text AS chunk_text FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND c.state != 'replaced' AND ? BETWEEN COALESCE(c.page_start, 0) AND COALESCE(c.page_end, 0)"
        " AND d.anki_state = 'none' AND d.zone_id IS NULL AND d.status != 'rejected' ORDER BY d.id",
        (zone["document_id"], zone["page_no"])).fetchall()
    text = _flat(zone["text"] or "")
    return [r for r in rows if text not in _flat(r["chunk_text"])]


def _cancel_matches(conn: sqlite3.Connection, zone_id: int) -> None:
    # closed, not deleted: a deleted job's id could be given again, and a late answer reach the new question
    conn.execute("UPDATE jobs SET status = 'done', lease_until = NULL, error = 'remplacé : schéma modifié'"
                 " WHERE kind = 'generate' AND status IN ('pending', 'leased')"
                 " AND json_extract(context_json, '$.figure_match.zone_id') = ?", (zone_id,))
    conn.execute("UPDATE card_drafts SET suggested_zone_id = NULL WHERE suggested_zone_id = ?", (zone_id,))


def suggest(conn: sqlite3.Connection, settings: Settings, zone_id: int, now: int) -> int:
    """After a zone is validated (or its validated text changed): ask which cards of its page it illustrates.
    Former proposals of this zone are dropped. Returns the number of cards asked about (0: nothing to ask)."""
    version, system = reading.prompt("figure-match")
    with queue.immediate(conn):
        zone = conn.execute("SELECT z.*, d.title, d.filename FROM page_zones z JOIN documents d ON d.id = z.document_id"
                            " WHERE z.id = ?", (zone_id,)).fetchone()
        if zone is None:
            return 0
        _cancel_matches(conn, zone_id)
        if zone["kind"] != "figure" or not zone["validated"] or not (zone["text"] or "").strip():
            return 0
        cards = candidates(conn, zone)
        if len(cards) > MATCH_MAX_CARDS:
            log.info("zone %d: %d cards on its page, only the first %d asked about", zone_id, len(cards), MATCH_MAX_CARDS)
            cards = cards[:MATCH_MAX_CARDS]
        if not cards:
            return 0
        from app.similar import card_text  # the question and the answer, cloze deletions filled in
        from app.pipeline.generation import compute_num_ctx

        listed = "\n".join(f"{i}. " + card_text(list(json.loads(c["fields_json"]).values())).replace("\n", " / ")
                           for i, c in enumerate(cards, 1))
        user = (f"Document: {zone['title'] or zone['filename']}\nPage: {zone['page_no']}\n\n"
                f"<figure>\n{zone['text'].strip()}\n</figure>\n\n<cards>\n{listed}\n</cards>")
        request = LLMRequest(
            messages=[Message(role="system", content=system), Message(role="user", content=user)],
            output_schema=MATCH_SCHEMA, num_ctx=compute_num_ctx(len(system) + len(user), MATCH_MAX_TOKENS,
                                                               settings.generation_max_ctx),
            temperature=0, think=False, max_tokens=MATCH_MAX_TOKENS)
        context = {"prompt_version": version, "figure_match": {
            "zone_id": zone_id, "document_id": zone["document_id"], "drafts": [c["id"] for c in cards]}}
        job_id = queue.enqueue(conn, "generate", settings.generation_model, request, now, context=context)
        conn.execute("UPDATE jobs SET document_id = ? WHERE id = ?", (zone["document_id"], job_id))
    return len(cards)


def handle_match_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of a figure_match job (inside queue.complete()'s transaction)."""
    from app.pipeline.generation import parse_content

    ctx = json.loads(job["context_json"])["figure_match"]
    data = parse_content(raw)
    numbers = data.get("cards")
    if not isinstance(numbers, list) or not all(isinstance(n, int) and not isinstance(n, bool) for n in numbers):
        raise InvalidResult("liste de cartes absente")
    drafts = ctx["drafts"]
    chosen = sorted({drafts[n - 1] for n in numbers if 1 <= n <= len(drafts)})
    zone = conn.execute("SELECT validated FROM page_zones WHERE id = ?", (ctx["zone_id"],)).fetchone()
    proposed = 0
    if zone is not None and zone["validated"] and chosen:
        marks = ",".join("?" * len(chosen))
        proposed = conn.execute(
            f"UPDATE card_drafts SET suggested_zone_id = ? WHERE id IN ({marks}) AND anki_state = 'none'"
            " AND zone_id IS NULL AND status != 'rejected'", (ctx["zone_id"], *chosen)).rowcount
    conn.execute("UPDATE jobs SET error = ? WHERE id = ?",
                 (f"schéma proposé à {proposed} carte(s) sur {len(drafts)}", job["id"]))
