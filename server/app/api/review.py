"""Review API and the status overview (session required)."""

import json
import os
import sqlite3
from typing import Annotated, Literal

from fastapi import Depends, HTTPException, Request
from pydantic import BaseModel, Field

from app import documents, figures, journal, lessons, progress, review, similar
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


class FigureBody(BaseModel):
    zone_id: int | None  # None: no figure


@protected.put("/drafts/{draft_id}/figure", tags=["review"])
def set_figure(draft_id: int, body: FigureBody, conn: Conn) -> dict:
    """The described figure under the card's answer; its review state does not change."""
    try:
        figures.set_figure(conn, draft_id, body.zone_id)
    except figures.FigureError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return review.to_dict(review.get(conn, draft_id))


@protected.delete("/drafts/{draft_id}/figure-suggestion", status_code=204, tags=["review"])
def dismiss_figure_suggestion(draft_id: int, conn: Conn) -> None:
    """The figure the model proposed for this card (described after it) is not wanted."""
    try:
        figures.dismiss_suggestion(conn, draft_id)
    except figures.FigureError as exc:
        raise HTTPException(exc.status, str(exc)) from None


@protected.get("/documents/{doc_id}/figures", tags=["review"])
def document_figures(doc_id: int, conn: Conn) -> list[dict]:
    """[{id, page, text}]: the described figures its cards can show."""
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    return figures.for_document(conn, doc_id)


class LessonBody(BaseModel):
    reason: str = Field(default="", max_length=lessons.MAX_REASON)


class LessonPatch(BaseModel):
    active: bool | None = None
    reason: str | None = Field(default=None, max_length=lessons.MAX_REASON)


def _lesson_error(exc: lessons.LessonError):
    raise HTTPException(exc.status, str(exc)) from None


@protected.post("/drafts/{draft_id}/lesson", tags=["lessons"])
def make_lesson(draft_id: int, body: LessonBody, conn: Conn, clock: Now) -> dict:
    """Show this edited or rejected card to the model, with its profile's next generations (app/lessons.py)."""
    try:
        return lessons.from_draft(conn, draft_id, body.reason, clock())
    except lessons.LessonError as exc:
        _lesson_error(exc)


@protected.delete("/drafts/{draft_id}/lesson", status_code=204, tags=["lessons"])
def forget_lesson(draft_id: int, conn: Conn) -> None:
    lessons.forget_draft(conn, draft_id)


@protected.get("/profiles/{profile_id}/lessons", tags=["lessons"])
def profile_lessons(profile_id: int, conn: Conn) -> dict:
    """{lessons: most recent first, reasons: those offered, max: how many the model sees}."""
    if conn.execute("SELECT 1 FROM profiles WHERE id = ?", (profile_id,)).fetchone() is None:
        raise HTTPException(404, "profil introuvable")
    return {"lessons": lessons.for_profile(conn, profile_id), "reasons": list(lessons.REASONS), "max": lessons.MAX_SHOWN}


@protected.patch("/lessons/{lesson_id}", tags=["lessons"])
def change_lesson(lesson_id: int, body: LessonPatch, conn: Conn) -> dict:
    try:
        return lessons.update(conn, lesson_id, active=body.active, reason=body.reason)
    except lessons.LessonError as exc:
        _lesson_error(exc)


@protected.delete("/lessons/{lesson_id}", status_code=204, tags=["lessons"])
def delete_lesson(lesson_id: int, conn: Conn) -> None:
    try:
        lessons.delete(conn, lesson_id)
    except lessons.LessonError as exc:
        _lesson_error(exc)


@protected.post("/drafts/bulk", tags=["review"])
def review_bulk(body: BulkBody, request: Request, conn: Conn, clock: Now) -> dict:
    try:
        return {"updated": review.bulk(conn, body.ids, body.action, clock(),
                                       purge_days=request.app.state.settings.purge_after_days)}
    except review.ReviewError as exc:
        _raise(exc)


@protected.get("/documents/{doc_id}/review", tags=["review"])
def document_review(doc_id: int, conn: Conn, status: str | None = None, part: int | None = None) -> dict:
    """`part`: only the cards of this part of the document (its current text)."""
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise HTTPException(404, "document not found")
    drafts = review.list_for_document(conn, doc_id, status, part)
    in_part = "" if part is None else " AND c.state = 'current' AND c.part_no = ?"
    counts = dict(
        conn.execute(
            "SELECT d.status, COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
            f" WHERE c.document_id = ?{in_part} GROUP BY d.status",
            (doc_id,) if part is None else (doc_id, part),
        ).fetchall()
    )
    name = None if part is None else conn.execute(
        "SELECT part FROM chunks WHERE document_id = ? AND state = 'current' AND part_no = ? LIMIT 1", (doc_id, part)).fetchone()
    return {"document": {"id": doc["id"], "title": doc["title"] or doc["filename"], "status": doc["status"]},
            "part": name[0] if name else None, "counts": counts, "drafts": drafts}


ACTIVITY_STALE = 30  # seconds without news: the worker no longer says what it does


def _activity(conn: sqlite3.Connection, act: dict | None, now: int) -> dict | None:
    """What the worker is on: {phase, kind, document, page, seconds}, while its job is still leased."""
    if not act or now - act["at"] > ACTIVITY_STALE:
        return None
    job = conn.execute(
        "SELECT j.kind, j.status, j.page_no, d.title FROM jobs j LEFT JOIN chunks c ON c.id = j.chunk_id"
        " LEFT JOIN documents d ON d.id = COALESCE(j.document_id, c.document_id) WHERE j.id = ?", (act["job_id"],)).fetchone()
    if job is None or job["status"] != "leased":
        return None
    return {"phase": act["phase"], "kind": job["kind"], "document": job["title"], "page": job["page_no"],
            "seconds": now - act["started"]}


@protected.post("/queue/{batch}/stop", tags=["review"])
def stop_batch(batch: int, conn: Conn, clock: Now) -> dict:
    """Stop a launch of the queue (`progress.stop`)."""
    stopped = progress.stop(conn, batch, clock())
    if not stopped:
        raise HTTPException(404, "rien à arrêter : ce travail est déjà fini")
    return {"stopped": stopped}


@protected.get("/journal", tags=["review"])
def read_journal(conn: Conn, clock: Now, document_id: int | None = None, problems: bool = False, excerpts: bool = False) -> dict:
    """What happened to the last tasks, attempt by attempt (`journal.read`)."""
    return {"now": clock(), **journal.read(conn, doc_id=document_id, problems=problems, excerpts=excerpts)}


@protected.get("/journal/{job_id}/answer", tags=["review"])
def journal_answer(job_id: int, conn: Conn) -> dict:
    """The last answer of the model for a task, as text (it comes from the model)."""
    try:
        return {"answer": journal.answer(conn, job_id)}
    except LookupError:
        raise HTTPException(404, "tâche introuvable") from None


@protected.get("/overview", tags=["review"])
def overview(request: Request, conn: Conn, clock: Now) -> dict:
    from app.main import APP_VERSION  # not at import time: app.main imports the routers
    now = clock()
    worker = conn.execute(
        "SELECT worker_id, last_seen, gpu_free, gpu_vendor, gpu_card, gpu_reason, version, models_json"
        " FROM worker_status ORDER BY last_seen DESC LIMIT 1"
    ).fetchone()
    jobs = dict(conn.execute("SELECT status, COUNT(*) FROM jobs"
                             " WHERE kind != 'embed' OR status = 'failed' GROUP BY status"  # comparing cards is background work
                             ).fetchall())
    docs = dict(conn.execute("SELECT status, COUNT(*) FROM documents GROUP BY status").fetchall())
    activity = _activity(conn, request.app.state.worker_activity.get(worker["worker_id"]) if worker else None, now)
    to_review = conn.execute("SELECT COUNT(*) FROM card_drafts WHERE status = 'to_review'").fetchone()[0]
    return {
        "now": now,
        "version": APP_VERSION,
        "revision": os.environ.get("CARDFACTORY_REVISION") or None,  # the commit the image was built from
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
            "activity": activity,
        },
        "jobs": {"pending": jobs.get("pending", 0), "leased": jobs.get("leased", 0), "failed": jobs.get("failed", 0)},
        "queue": progress.queue(conn, now),
        "documents": docs,
        "cards_to_review": to_review,
        "anki": request.app.state.anki.status_dict(),
    }
