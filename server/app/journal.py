"""The journal of the tasks (docs/design.md §6): what happened to each job, attempt by attempt, for the user to see where
a problem is.

Events hold measures and reasons, never a document's text nor a model's answer: the start of the passage is read from the
document when the journal is shown (`excerpts`), the last answer from the job (`answer`).
"""

from __future__ import annotations

import json
import re
import sqlite3
from typing import Any

from app import highlights

KEEP_DAYS = 30
MAX_JOBS = 200  # shown at once, the last ones
EXCERPT_CHARS = 90
MAX_ANSWER_CHARS = 4000
PROBLEMS = ("retry", "failed")


def record(conn: sqlite3.Connection, job_id: int, attempt: int, event: str, now: int, detail: str | None = None, **data: Any) -> None:
    data = {k: v for k, v in data.items() if v is not None}
    conn.execute("INSERT INTO job_events (job_id, attempt, at, event, detail, data_json) VALUES (?, ?, ?, ?, ?, ?)",
                 (job_id, attempt, now, event, detail, json.dumps(data) if data else None))


def measures(raw: Any) -> dict[str, Any]:
    """What an engine's answer says of itself (Ollama's fields); what is missing or odd is left out."""
    if not isinstance(raw, dict):
        return {}
    number = lambda key: raw[key] if isinstance(raw.get(key), int) else None  # noqa: E731
    seconds = lambda key: None if number(key) is None else round(number(key) / 1e9, 1)  # noqa: E731
    reason = raw.get("done_reason")
    return {"tokens_in": number("prompt_eval_count"), "tokens_out": number("eval_count"), "load_seconds": seconds("load_duration"),
            "engine_seconds": seconds("total_duration"), "done_reason": reason[:40] if isinstance(reason, str) else None}


def phase(conn: sqlite3.Connection, job_id: int, name: str, now: int) -> None:
    """The worker says the model is loading for this job, or that it is answering (after a loading)."""
    conn.execute("INSERT INTO job_events (job_id, attempt, at, event) SELECT id, attempts, ?, ? FROM jobs"
                 " WHERE id = ? AND status = 'leased'", (now, name, job_id))


def prune(conn: sqlite3.Connection, now: int) -> int:
    return conn.execute("DELETE FROM job_events WHERE at < ?", (now - KEEP_DAYS * 86400,)).rowcount


def read(conn: sqlite3.Connection, *, doc_id: int | None = None, problems: bool = False, excerpts: bool = False) -> dict[str, Any]:
    """{"jobs": the last MAX_JOBS started or finished, oldest first, "waiting": jobs not started yet, "waiting_models": their
    models, "more": older ones are left out}. `problems`: only the jobs an attempt of which went wrong."""
    source = (" FROM jobs j LEFT JOIN chunks c ON c.id = j.chunk_id LEFT JOIN occlusions o ON o.id = j.occlusion_id"
              " LEFT JOIN documents d ON d.id = COALESCE(j.document_id, c.document_id, o.document_id)")
    where, args = "(j.kind != 'embed' OR j.status = 'failed')", []  # comparing cards is background work
    if doc_id is not None:
        where, args = where + " AND d.id = ?", [doc_id]
    waiting = conn.execute(f"SELECT j.model, COUNT(*) AS n{source} WHERE {where} AND j.status = 'pending' AND j.attempts = 0"
                           " GROUP BY j.model", args).fetchall()
    shown = where + " AND (j.status != 'pending' OR j.attempts > 0)"
    if problems:
        shown += (f" AND (j.status = 'failed' OR EXISTS (SELECT 1 FROM job_events e WHERE e.job_id = j.id AND e.event IN"
                  f" ({', '.join('?' * len(PROBLEMS))})))")
        args = [*args, *PROBLEMS]
    rows = conn.execute(
        "SELECT j.id, j.kind, j.model, j.status, j.attempts, j.error, j.started_at, j.finished_at, j.batch, j.page_no, j.zone_id,"
        " j.chunk_id, j.occlusion_id, j.context_json, c.idx, c.page_start, c.page_end, o.page_no AS occlusion_page,"
        f" d.id AS doc, COALESCE(d.title, d.filename) AS title{source} WHERE {shown} ORDER BY j.id DESC LIMIT ?",
        [*args, MAX_JOBS + 1]).fetchall()
    more, rows = len(rows) > MAX_JOBS, rows[:MAX_JOBS][::-1]
    ids = [r["id"] for r in rows]
    events: dict[int, list[dict]] = {i: [] for i in ids}
    for e in conn.execute("SELECT job_id, attempt, at, event, detail, data_json FROM job_events WHERE job_id IN"
                          f" ({', '.join('?' * len(ids))}) ORDER BY id", ids):
        events[e["job_id"]].append({"attempt": e["attempt"], "at": e["at"], "event": e["event"], "detail": e["detail"],
                                    **(json.loads(e["data_json"]) if e["data_json"] else {})})
    places = _places(conn, {r["batch"] for r in rows})
    jobs = []
    for r in rows:
        ctx = json.loads(r["context_json"]) if r["context_json"] else {}
        n, total = places.get(r["id"], (1, 1))
        job = {"id": r["id"], "what": _what(r, ctx), "model": r["model"], "status": r["status"], "attempts": r["attempts"],
               "note": r["error"], "started_at": r["started_at"], "finished_at": r["finished_at"], "document_id": r["doc"],
               "title": r["title"], "chunk": None if r["idx"] is None else r["idx"] + 1,
               "pages": _pages(r), "n": n, "total": total, "events": events[r["id"]]}
        if excerpts:
            job["excerpt"] = _excerpt(conn, r)
        jobs.append(job)
    return {"jobs": jobs, "more": more, "waiting": sum(w["n"] for w in waiting), "waiting_models": [w["model"] for w in waiting]}


def answer(conn: sqlite3.Connection, job_id: int) -> str | None:
    """The last answer of the model for this job, cut; None without one. Raises LookupError for an unknown job."""
    row = conn.execute("SELECT result_json FROM jobs WHERE id = ?", (job_id,)).fetchone()
    if row is None:
        raise LookupError(job_id)
    try:
        content = json.loads(row["result_json"])["message"]["content"]
    except (TypeError, ValueError, KeyError):
        return None
    return content[:MAX_ANSWER_CHARS] if isinstance(content, str) else None


def _places(conn: sqlite3.Connection, batches: set[int]) -> dict[int, tuple[int, int]]:
    """Per job, its place in its launch: (n, total), counted in passages (the facts and the cards of a passage are one; the
    second job is created after the first: a count of jobs would grow on the way) or in pages."""
    out: dict[int, tuple[int, int]] = {}
    for batch in batches:
        order: dict[Any, int] = {}
        units = {}
        for j in conn.execute("SELECT id, chunk_id, json_extract(context_json, '$.trial.item_id') AS item,"
                              " json_extract(context_json, '$.trial.variant') AS variant FROM jobs WHERE batch = ? ORDER BY id", (batch,)):
            unit = ("chunk", j["chunk_id"]) if j["chunk_id"] is not None else ("trial", j["item"], j["variant"]) if j["item"] is not None else j["id"]
            units[j["id"]] = order.setdefault(unit, len(order) + 1)
        out.update({job: (n, len(order)) for job, n in units.items()})
    return out


def _what(job: sqlite3.Row, ctx: dict) -> str:
    """facts, cards, single (a generation's stages), trial, match, page, zone, occlusion, embed."""
    if job["kind"] == "embed":
        return "embed"
    if job["kind"] == "ocr":
        return "occlusion" if job["occlusion_id"] else "zone" if job["zone_id"] else "page"
    return "trial" if "trial" in ctx else "match" if "figure_match" in ctx else ctx.get("stage", "single")


def _pages(job: sqlite3.Row) -> list[int] | None:
    first = job["page_no"] or job["occlusion_page"] or job["page_start"]
    return None if first is None else [first, job["page_end"] or first]


def _excerpt(conn: sqlite3.Connection, job: sqlite3.Row) -> str | None:
    """The start of the passage sent, or of the text read once it is."""
    if job["chunk_id"] is not None:
        row = conn.execute("SELECT substr(text, 1, 600) FROM chunks WHERE id = ?", (job["chunk_id"],)).fetchone()
    elif job["zone_id"] is not None:
        row = conn.execute("SELECT substr(text, 1, 600) FROM page_zones WHERE id = ?", (job["zone_id"],)).fetchone()
    elif job["page_no"] is not None:
        row = conn.execute("SELECT substr(text, 1, 600) FROM page_texts WHERE document_id = ? AND page_no = ?",
                           (job["doc"], job["page_no"])).fetchone()
    else:
        return None
    if row is None or not row[0]:
        return None
    text = " ".join(re.sub(r"^[#>\s|*-]+", "", highlights.strip(row[0]), flags=re.M).split())
    return text if len(text) <= EXCERPT_CHARS else text[:EXCERPT_CHARS].rsplit(" ", 1)[0] + "…"
