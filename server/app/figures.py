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


def choices(conn: sqlite3.Connection, doc_id: int, pages: tuple[int | None, int | None]) -> list[dict[str, Any]]:
    """The described figures a card of these pages can show: those of its pages first, then the others of the document."""
    first, last = pages[0] or 0, pages[1] or pages[0] or 0
    rows = conn.execute(
        "SELECT id, page_no, text FROM page_zones WHERE document_id = ? AND validated = 1"
        " ORDER BY page_no NOT BETWEEN ? AND ?, page_no, y0, x0, id", (doc_id, first, last)).fetchall()
    return [{"id": r["id"], "page": r["page_no"], "text": r["text"], "on_pages": first <= r["page_no"] <= last} for r in rows]
