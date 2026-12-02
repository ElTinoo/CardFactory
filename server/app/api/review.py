"""Review API and the status overview (session required)."""

import json
import sqlite3
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import documents, review, similar
from app.api import protected
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
Now = Annotated[Clock, Depends(get_clock)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


class ReviewBody(BaseModel):
    action: Literal["accept", "reject", "edit", "reset"]
    fields: dict[str, str] | None = None
    tags: str | None = Field(default=None, max_length=review.MAX_TAGS_CHARS)


class BulkBody(BaseModel):
    ids: list[int] = Field(min_length=1, max_length=1000)
    action: Literal["accept", "reject", "reset"]


def _raise(exc: review.ReviewError):
    raise HTTPException(exc.status, str(exc)) from None


@protected.get("/drafts/{draft_id}", tags=["review"])
def get_draft(draft_id: int, conn: Conn, settings: AppSettings) -> dict:
    row = review.get(conn, draft_id)
    if row is None:
        raise HTTPException(404, "carte introuvable")
    return {**review.to_dict(row, with_chunk=True),
            "similar": similar.find(conn, settings, [draft_id]).get(draft_id, [])}


@protected.get("/documents/{doc_id}/similar", tags=["review"])
def document_similar(doc_id: int, conn: Conn, settings: AppSettings) -> dict[int, list[dict]]:
    """{card: the cards and Anki notes close to it}, for the cards that have some (app/similar.py)."""
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    return similar.find_for_document(conn, settings, doc_id)


@protected.patch("/drafts/{draft_id}", tags=["review"])
def review_draft(draft_id: int, body: ReviewBody, request: Request, conn: Conn, clock: Now) -> dict:
    try:
        return review.apply(
            conn, draft_id, body.action, clock(), fields=body.fields, tags=body.tags,
            available=request.app.state.anki.snapshot().notetypes,
            purge_days=request.app.state.settings.purge_after_days,
        )
    except review.ReviewError as exc:
        _raise(exc)


@protected.post("/drafts/bulk", tags=["review"])
def review_bulk(body: BulkBody, request: Request, conn: Conn, clock: Now) -> dict:
    try:
        return {"updated": review.bulk(conn, body.ids, body.action, clock(),
                                       purge_days=request.app.state.settings.purge_after_days)}
    except review.ReviewError as exc:
        _raise(exc)


@protected.get("/documents/{doc_id}/review", tags=["review"])
def document_review(doc_id: int, conn: Conn, status: str | None = None) -> dict:
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise HTTPException(404, "document not found")
    drafts = review.list_for_document(conn, doc_id, status)
    counts = dict(
        conn.execute(
            "SELECT d.status, COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
            " WHERE c.document_id = ? GROUP BY d.status",
            (doc_id,),
        ).fetchall()
    )
    return {"document": {"id": doc["id"], "title": doc["title"] or doc["filename"], "status": doc["status"]},
            "counts": counts, "drafts": drafts}


@protected.get("/overview", tags=["review"])
def overview(request: Request, conn: Conn, clock: Now) -> dict:
    now = clock()
    worker = conn.execute(
        "SELECT worker_id, last_seen, gpu_free, gpu_vendor, gpu_card, gpu_reason, version, models_json"
        " FROM worker_status ORDER BY last_seen DESC LIMIT 1"
    ).fetchone()
    jobs = dict(conn.execute("SELECT status, COUNT(*) FROM jobs"
                             " WHERE kind != 'embed' OR status = 'failed' GROUP BY status"  # comparing cards is background work
                             ).fetchall())
    docs = dict(conn.execute("SELECT status, COUNT(*) FROM documents GROUP BY status").fetchall())
    to_review = conn.execute("SELECT COUNT(*) FROM card_drafts WHERE status = 'to_review'").fetchone()[0]
    return {
        "now": now,
        "worker": None if worker is None else {
            "id": worker["worker_id"],
            "last_seen": worker["last_seen"],
            "seconds_ago": max(0, now - worker["last_seen"]),
            "gpu_free": None if worker["gpu_free"] is None else bool(worker["gpu_free"]),
            "gpu_vendor": worker["gpu_vendor"],
            "gpu_card": worker["gpu_card"],
            "gpu_reason": worker["gpu_reason"],
            "version": worker["version"],
            "models": json.loads(worker["models_json"]),
        },
        "jobs": {"pending": jobs.get("pending", 0), "leased": jobs.get("leased", 0), "failed": jobs.get("failed", 0)},
        "documents": docs,
        "cards_to_review": to_review,
        "anki": request.app.state.anki.status_dict(),
    }
