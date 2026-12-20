"""Job queue (docs/design.md §6).

Plain functions over a SQLite connection (autocommit mode, see db.connection).
Rules:
- a pending job never expires, it may wait for days;
- a lease expires after `lease_seconds`; the job then goes back to pending;
- an attempt is counted when the job is leased; after `max_attempts` the job
  is failed (on lease expiry as on reported failure);
- a result for a job that is already done or failed is ignored; a result that
  arrives after its lease expired, while the job waits again, is accepted.

Job contents (prompts, LLM answers) are never logged. What happens to a job is kept in its journal (app/journal.py).
"""

import json
import sqlite3
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from typing import Any

from app import journal
from app.llm.request import EmbedRequest, LLMRequest

KINDS = ("generate", "ocr", "embed")
# Kinds whose output must be constrained by a JSON schema.
STRUCTURED_KINDS = ("generate", "ocr")
MAX_ERROR_LENGTH = 4096
LEASE_EXPIRED = "réservation expirée"


class JobNotFound(LookupError):
    pass


class InvalidJobRequest(ValueError):
    pass


class InvalidResult(ValueError):
    """Raised by a result hook: the answer is unusable, the job is retried."""


# hook(conn, job_row, raw_result, now): runs inside complete()'s transaction.
ResultHook = Callable[[sqlite3.Connection, sqlite3.Row, Any, int], None]


@dataclass(frozen=True)
class LeasedJob:
    id: int
    kind: str
    model: str
    attempt: int
    lease_until: int
    request: LLMRequest | EmbedRequest


@dataclass(frozen=True)
class Outcome:
    accepted: bool
    status: str


@contextmanager
def immediate(conn: sqlite3.Connection) -> Iterator[None]:
    """Write transaction taken up front, so two callers never lease the same job."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def enqueue(
    conn: sqlite3.Connection,
    kind: str,
    model: str,
    request: LLMRequest | EmbedRequest,
    now: int,
    *,
    chunk_id: int | None = None,
    context: dict[str, Any] | None = None,
    batch: int | None = None,
) -> int:
    """Queue an engine-neutral request; it is translated for the engine at lease time.

    `chunk_id` and `context` are optional: the queue itself stays generic, they are
    for the result hook of the job's kind. `batch`: the launch the job belongs to (its
    first job's id), else the job starts its own; jobs are leased batch by batch.
    """
    if kind not in KINDS:
        raise InvalidJobRequest(f"unknown job kind: {kind!r}")
    if (kind == "embed") != isinstance(request, EmbedRequest):
        raise InvalidJobRequest(f"wrong kind of request for a {kind} job")
    if not model:
        raise InvalidJobRequest("model is required")
    if kind in STRUCTURED_KINDS and request.output_schema is None:
        raise InvalidJobRequest(f"{kind} requests need an output_schema")
    cur = conn.execute(
        "INSERT INTO jobs (kind, model, payload_json, created_at, chunk_id, context_json) VALUES (?, ?, ?, ?, ?, ?)",
        (
            kind,
            model,
            request.model_dump_json(),
            now,
            chunk_id,
            None if context is None else json.dumps(context, ensure_ascii=False),
        ),
    )
    conn.execute("UPDATE jobs SET batch = ? WHERE id = ?", (batch or cur.lastrowid, cur.lastrowid))
    return cur.lastrowid


def requeue_expired(conn: sqlite3.Connection, now: int, max_attempts: int) -> None:
    """Return expired leases to the queue, or fail them when out of attempts.

    Must be called inside a transaction.
    """
    for r in conn.execute("SELECT id, attempts FROM jobs WHERE status = 'leased' AND lease_until <= ?", (now,)).fetchall():
        journal.record(conn, r["id"], r["attempts"], "failed" if r["attempts"] >= max_attempts else "retry", now, LEASE_EXPIRED)
    conn.execute(
        "UPDATE jobs SET status = 'failed', lease_until = NULL, error = ?, finished_at = ?"
        " WHERE status = 'leased' AND lease_until <= ? AND attempts >= ?",
        (LEASE_EXPIRED, now, now, max_attempts),
    )
    conn.execute(
        "UPDATE jobs SET status = 'pending', lease_until = NULL, error = ?"
        " WHERE status = 'leased' AND lease_until <= ?",
        (LEASE_EXPIRED, now),
    )


def lease(
    conn: sqlite3.Connection,
    *,
    kinds: list[str],
    models: list[str] | None,
    max_jobs: int,
    now: int,
    lease_seconds: int,
    max_attempts: int,
) -> list[LeasedJob]:
    """Lease up to `max_jobs` pending jobs, all for the same model.

    The model is that of the oldest eligible job. `models=None` means the
    worker accepts any model.
    """
    if not kinds or max_jobs <= 0 or models == []:
        return []
    where = f"status = 'pending' AND kind IN ({_marks(kinds)})"
    params: list[Any] = list(kinds)
    if models is not None:
        where += f" AND model IN ({_marks(models)})"
        params += models

    with immediate(conn):
        requeue_expired(conn, now, max_attempts)
        first = conn.execute(
            f"SELECT model FROM jobs WHERE {where} ORDER BY batch, id LIMIT 1", params
        ).fetchone()
        if first is None:
            return []
        rows = conn.execute(
            "UPDATE jobs SET status = 'leased', lease_until = ?, started_at = ?, attempts = attempts + 1"
            f" WHERE id IN (SELECT id FROM jobs WHERE {where} AND model = ? ORDER BY batch, id LIMIT ?)"
            " RETURNING id, kind, model, attempts, lease_until, payload_json",
            [now + lease_seconds, now, *params, first["model"], max_jobs],
        ).fetchall()
        for r in rows:
            journal.record(conn, r["id"], r["attempts"], "leased", now)

    jobs = [
        LeasedJob(
            r["id"],
            r["kind"],
            r["model"],
            r["attempts"],
            r["lease_until"],
            (EmbedRequest if r["kind"] == "embed" else LLMRequest).model_validate_json(r["payload_json"]),
        )
        for r in rows
    ]
    jobs.sort(key=lambda j: j.id)
    return jobs


def complete(
    conn: sqlite3.Connection,
    job_id: int,
    result: Any,
    now: int,
    *,
    hooks: Mapping[str, ResultHook] | None = None,
    max_attempts: int = 3,
) -> Outcome:
    """Store a result; the hook of the job's kind processes it in the same transaction.

    A hook raising InvalidResult makes the result count as a failed attempt: the job
    goes back to pending (or to failed after max_attempts), and whatever the hook wrote
    is rolled back. Late results are ignored before any hook runs.
    """
    with immediate(conn):
        row = conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()
        if row is None:
            raise JobNotFound(job_id)
        if not (row["status"] == "leased" or (row["status"] == "pending" and row["attempts"] > 0)):
            return Outcome(False, row["status"])
        raw = json.dumps(result, ensure_ascii=False)
        conn.execute(
            "UPDATE jobs SET status = 'done', lease_until = NULL, result_json = ?,"
            " error = NULL, finished_at = ? WHERE id = ?",
            (raw, now, job_id),
        )
        started = row["started_at"]
        journal.record(conn, job_id, row["attempts"], "answer", now, seconds=None if started is None else max(0, now - started),
                       **journal.measures(result))
        hook = (hooks or {}).get(row["kind"])
        if hook is None:
            journal.record(conn, job_id, row["attempts"], "done", now)
            return Outcome(True, "done")
        conn.execute("SAVEPOINT result_hook")
        try:
            hook(conn, row, result, now)
        except InvalidResult as exc:
            conn.execute("ROLLBACK TO result_hook")
            conn.execute("RELEASE result_hook")
            error = f"résultat invalide : {exc}"[:MAX_ERROR_LENGTH]
            retry = row["attempts"] < max_attempts
            journal.record(conn, job_id, row["attempts"], "retry" if retry else "failed", now, error)
            if retry:
                conn.execute(
                    "UPDATE jobs SET status = 'pending', finished_at = NULL, error = ? WHERE id = ?", (error, job_id)
                )
                return Outcome(True, "pending")
            conn.execute("UPDATE jobs SET status = 'failed', error = ? WHERE id = ?", (error, job_id))
            return Outcome(True, "failed")
        conn.execute("RELEASE result_hook")
        note = conn.execute("SELECT error FROM jobs WHERE id = ?", (job_id,)).fetchone()  # what the hook says of the answer
        journal.record(conn, job_id, row["attempts"], "done", now, note and note["error"])
        return Outcome(True, "done")


def fail(
    conn: sqlite3.Connection, job_id: int, error: str, *, retryable: bool, now: int, max_attempts: int
) -> Outcome:
    error = error[:MAX_ERROR_LENGTH]
    with immediate(conn):
        row = _get(conn, job_id)
        if row["status"] != "leased":
            return Outcome(False, row["status"])
        retry = retryable and row["attempts"] < max_attempts
        journal.record(conn, job_id, row["attempts"], "retry" if retry else "failed", now, error)
        if retry:
            conn.execute(
                "UPDATE jobs SET status = 'pending', lease_until = NULL, error = ? WHERE id = ?",
                (error, job_id),
            )
            return Outcome(True, "pending")
        conn.execute(
            "UPDATE jobs SET status = 'failed', lease_until = NULL, error = ?, finished_at = ? WHERE id = ?",
            (error, now, job_id),
        )
        return Outcome(True, "failed")


def _get(conn: sqlite3.Connection, job_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT status, attempts FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise JobNotFound(job_id)
    return row


def _marks(values: list[Any]) -> str:
    return ", ".join("?" for _ in values)
