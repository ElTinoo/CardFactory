"""Figures on cards: a page zone the user described, shown under the answer of the cards about it (docs/design.md §7).

The model proposes one per card (generation: "[Figure n]" in the passage, `figure` in its answer); the user keeps it,
changes it or removes it in the review. In Anki, the image is added to the answer field by the server, never by the model.
"""

import sqlite3
from pathlib import Path
from typing import Any

from app import reading
from app.config import Settings
from app.pipeline.render import render_page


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
    rows = conn.execute("SELECT id, page_no, text FROM page_zones WHERE document_id = ? AND validated = 1"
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
    if zone_id != draft["zone_id"]:  # changed since the last .apkg file: to export again
        conn.execute("UPDATE card_drafts SET zone_id = ?, figure_media_synced = 0, exported_at = NULL WHERE id = ?",
                     (zone_id, draft_id))
