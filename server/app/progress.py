"""The queue as the user sees it: each launch still running (a batch of jobs, app/queue.py), its progress and an
estimate of the time left, from how long the last jobs of the same kind took (docs/design.md §7)."""

from __future__ import annotations

import json
import sqlite3
import statistics

from app import journal
from app import queue as jobs_queue
from app.pipeline import generation

SAMPLES = 20  # recent jobs measured per kind of work
MIN_SAMPLES = 3  # below this, no estimate


def _step(kind: str, context_json: str | None) -> str:
    """The kind of work a job does, as far as its duration goes: a page read, a facts or a cards stage…"""
    if kind != "generate":
        return kind
    ctx = json.loads(context_json) if context_json else {}
    return "generate:figure_match" if "figure_match" in ctx else f"generate:{ctx.get('stage', 'single')}"


def durations(conn: sqlite3.Connection) -> dict[str, float]:
    """Median seconds per kind of work, over its last SAMPLES done jobs; absent below MIN_SAMPLES."""
    found: dict[str, list[int]] = {}
    rows = conn.execute(
        "SELECT kind, context_json, finished_at - started_at AS s FROM jobs WHERE status = 'done' AND kind != 'embed'"
        " AND started_at IS NOT NULL AND finished_at >= started_at ORDER BY id DESC LIMIT 2000")
    for r in rows:
        bucket = found.setdefault(_step(r["kind"], r["context_json"]), [])
        if len(bucket) < SAMPLES:
            bucket.append(r["s"])
    return {k: statistics.median(v) for k, v in found.items() if len(v) >= MIN_SAMPLES}


def queue(conn: sqlite3.Connection, now: int) -> dict:
    """{"batches": [...] oldest first (the worker's order), "remaining_seconds": all of them, or None if unknown}."""
    active = [r["batch"] for r in conn.execute(
        "SELECT DISTINCT batch FROM jobs WHERE status IN ('pending', 'leased') AND kind != 'embed' ORDER BY batch")]
    if not active:
        return {"batches": [], "remaining_seconds": 0}
    median = durations(conn)
    batches, total = [], 0.0
    for b in active:
        jobs = conn.execute(
            "SELECT j.kind, j.status, j.context_json, j.started_at, j.page_no, j.zone_id, j.occlusion_id,"
            " COALESCE(j.document_id, c.document_id, o.document_id) AS doc FROM jobs j"
            " LEFT JOIN chunks c ON c.id = j.chunk_id LEFT JOIN occlusions o ON o.id = j.occlusion_id"
            " WHERE j.batch = ? ORDER BY j.id", (b,)).fetchall()
        done = sum(j["status"] == "done" for j in jobs)
        failed = sum(j["status"] == "failed" for j in jobs)
        left: float | None = 0.0
        expected = 0  # jobs not created yet: the cards stage of a facts job still to run
        for j in jobs:
            if j["status"] not in ("pending", "leased"):
                continue
            steps = [_step(j["kind"], j["context_json"])]
            if steps[0] == "generate:facts":
                steps.append("generate:cards")
                expected += 1
            for i, step in enumerate(steps):
                if left is None or step not in median:
                    left = None
                    break
                spent = now - j["started_at"] if i == 0 and j["status"] == "leased" and j["started_at"] else 0
                left += max(median[step] - spent, 0)
        first = jobs[0]
        ctx = json.loads(first["context_json"]) if first["context_json"] else {}
        what, doc_id, trial_id = _what(first, ctx)
        title = None
        if trial_id is not None:
            row = conn.execute("SELECT name FROM trials WHERE id = ?", (trial_id,)).fetchone()
            title = row["name"] if row else None
        elif doc_id is not None:
            row = conn.execute("SELECT title, filename FROM documents WHERE id = ?", (doc_id,)).fetchone()
            title = (row["title"] or row["filename"]) if row else None
        batches.append({
            "batch": b, "what": what, "document_id": doc_id, "trial_id": trial_id, "title": title,
            "done": done, "failed": failed, "total": len(jobs) + expected,
            "running": any(j["status"] == "leased" for j in jobs),
            "remaining_seconds": None if left is None else round(left)})
        total = None if total is None or left is None else total + left
    return {"batches": batches, "remaining_seconds": None if total is None else round(total)}


def _what(job: sqlite3.Row, ctx: dict) -> tuple[str, int | None, int | None]:
    """(kind of launch, document, trial): reading, figure, occlusion, match, cards, trial, other."""
    if "trial" in ctx:
        return "trial", None, ctx["trial"]["trial_id"]
    if "figure_match" in ctx:
        return "match", job["doc"], None
    if job["kind"] == "ocr":
        return ("occlusion" if job["occlusion_id"] else "figure" if job["zone_id"] else "reading"), job["doc"], None
    if job["kind"] == "generate" and job["doc"] is not None:
        return "cards", job["doc"], None
    return "other", job["doc"], None


STOPPED = "arrêté à votre demande"


def stop(conn: sqlite3.Connection, batch: int, now: int) -> int:
    """Stop a launch: the jobs not done yet leave the queue. Readings are dropped (their pages are to read again, as a
    cancelled reading); generation and trial jobs fail, so "Relancer les morceaux en échec" resumes a document. A job the
    worker is on still runs to its end on the worker, its answer is then ignored. Returns the jobs stopped."""
    with jobs_queue.immediate(conn):
        docs = {r[0] for r in conn.execute(
            "SELECT DISTINCT c.document_id FROM jobs j JOIN chunks c ON c.id = j.chunk_id"
            " WHERE j.batch = ? AND j.status IN ('pending', 'leased')", (batch,))}
        dropped = conn.execute(
            "DELETE FROM jobs WHERE batch = ? AND kind = 'ocr' AND status IN ('pending', 'leased')", (batch,)).rowcount
        for j in conn.execute("SELECT id, attempts FROM jobs WHERE batch = ? AND status IN ('pending', 'leased')", (batch,)).fetchall():
            journal.record(conn, j["id"], j["attempts"], "stopped", now, STOPPED)
        failed = conn.execute(
            "UPDATE jobs SET status = 'failed', lease_until = NULL, error = ?, finished_at = ?"
            " WHERE batch = ? AND kind != 'ocr' AND status IN ('pending', 'leased')", (STOPPED, now, batch)).rowcount
        for doc_id in docs:
            generation.refresh_document_status(conn, doc_id)
    return dropped + failed

