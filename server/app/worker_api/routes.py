"""Worker API (docs/design.md §6), mounted on /api/worker."""

import json
import logging
import secrets
import sqlite3
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field

from app import journal, llm, occlusion, queue, reading, runtime_settings, similar
from app.pipeline import generation
from app.pipeline.render import RenderError
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock
from app.llm.request import EmbedRequest

log = logging.getLogger("cardfactory.worker_api")

def _ocr_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    (reading if job["occlusion_id"] is None else occlusion).handle_result(conn, job, raw, now)


HOOKS: dict[str, queue.ResultHook] = {"generate": generation.handle_generate_result, "ocr": _ocr_result,
                                     "embed": similar.handle_result}


def require_worker_token(
    settings: Annotated[Settings, Depends(get_app_settings)],
    authorization: Annotated[str | None, Header()] = None,
) -> None:
    expected = settings.worker_token_value()
    if not expected:
        raise HTTPException(503, "worker API disabled: WORKER_TOKEN is not configured")
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not secrets.compare_digest(token.encode(), expected.encode()):
        raise HTTPException(401, "invalid or missing worker token", headers={"WWW-Authenticate": "Bearer"})


router = APIRouter(prefix="/api/worker", tags=["worker"], dependencies=[Depends(require_worker_token)])

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Now = Annotated[Clock, Depends(get_clock)]
WorkerId = Annotated[str, Field(min_length=1, max_length=100)]


class Heartbeat(BaseModel):
    worker_id: WorkerId
    version: str | None = Field(default=None, max_length=100)
    gpu_free: bool | None = None
    models: list[str] = []
    gpu_vendor: str | None = Field(default=None, max_length=20)  # amd, nvidia, off
    gpu_card: str | None = Field(default=None, max_length=50)
    gpu_reason: str | None = Field(default=None, max_length=300)  # why the card is busy
    # The worker's settings in force and the keys its own machine pins (shown on the settings page).
    config: dict[str, Any] | None = None


class Activity(BaseModel):
    worker_id: WorkerId
    job_id: int
    phase: Literal["loading", "running"]  # the model is loading into memory, or answering


class LeaseBody(BaseModel):
    worker_id: WorkerId
    # Models available on the worker; None means "any model".
    models: list[str] | None = None


class LeasedJobOut(BaseModel):
    id: int
    kind: str
    model: str
    attempt: int
    lease_until: int
    # Final HTTP request for the worker's engine: {method, path, body}.
    request: dict[str, Any]


class LeaseOut(BaseModel):
    jobs: list[LeasedJobOut]


class FailBody(BaseModel):
    error: str = Field(min_length=1)
    retryable: bool = True


class OutcomeOut(BaseModel):
    accepted: bool
    status: str


MAX_CONFIG_JSON = 4096


@router.post("/heartbeat")
def heartbeat(body: Heartbeat, request: Request, conn: Conn, settings: AppSettings, now: Now) -> dict[str, Any]:
    """Answers the worker settings set on the server (settings page or environment); the worker applies
    those its own worker.env does not pin."""
    request.app.state.worker_activity.pop(body.worker_id, None)  # between two jobs
    config_json = json.dumps(body.config) if body.config is not None else None
    if config_json is not None and len(config_json) > MAX_CONFIG_JSON:
        raise HTTPException(422, "config too large")
    conn.execute(
        "INSERT INTO worker_status (worker_id, last_seen, version, gpu_free, models_json, gpu_vendor, gpu_card,"
        " gpu_reason, config_json) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)"
        " ON CONFLICT (worker_id) DO UPDATE SET last_seen = excluded.last_seen,"
        " version = excluded.version, gpu_free = excluded.gpu_free, models_json = excluded.models_json,"
        " gpu_vendor = excluded.gpu_vendor, gpu_card = excluded.gpu_card, gpu_reason = excluded.gpu_reason,"
        " config_json = excluded.config_json",
        (
            body.worker_id,
            now(),
            body.version,
            None if body.gpu_free is None else int(body.gpu_free),
            json.dumps(body.models),
            body.gpu_vendor,
            body.gpu_card,
            body.gpu_reason,
            config_json,
        ),
    )
    return {"ok": True, "config": runtime_settings.worker_config(settings)}


@router.post("/activity")
def activity(body: Activity, request: Request, conn: Conn, now: Now) -> dict[str, bool]:
    """Sent every few seconds while the worker waits for the engine: it is alive, and loading the model or answering."""
    t = now()
    conn.execute("UPDATE worker_status SET last_seen = ? WHERE worker_id = ?", (t, body.worker_id))
    known = request.app.state.worker_activity.get(body.worker_id)
    started = known["started"] if known and known["job_id"] == body.job_id else t
    if started == t:  # the worker starts on this job now (it may have leased several at once)
        conn.execute("UPDATE jobs SET started_at = ? WHERE id = ? AND status = 'leased'", (t, body.job_id))
    before = known["phase"] if started != t else None
    if body.phase != before and (body.phase == "loading" or before == "loading"):
        journal.phase(conn, body.job_id, body.phase, t)
    request.app.state.worker_activity[body.worker_id] = {"job_id": body.job_id, "phase": body.phase, "started": started, "at": t}
    return {"ok": True}


@router.post("/lease")
def lease(
    body: LeaseBody,
    conn: Conn,
    settings: AppSettings,
    now: Now,
    max_jobs: Annotated[int, Query(alias="max", ge=1, le=50)] = 1,
    kinds: Annotated[str, Query()] = ",".join(queue.KINDS),
) -> LeaseOut:
    kind_list = [k for k in (s.strip() for s in kinds.split(",")) if k]
    unknown = set(kind_list) - set(queue.KINDS)
    if unknown:
        raise HTTPException(422, f"unknown job kinds: {', '.join(sorted(unknown))}")

    def take() -> list[queue.LeasedJob]:
        return queue.lease(conn, kinds=kind_list, models=body.models, max_jobs=max_jobs, now=now(),
                           lease_seconds=settings.lease_seconds, max_attempts=settings.max_attempts)

    jobs = take()
    if not jobs and "embed" in kind_list and similar.next_batch(conn, settings, body.models, now()):
        jobs = take()  # nothing else to do: cards still to compare
    if jobs:
        log.info("worker %s leased jobs %s", body.worker_id, [j.id for j in jobs])
    out = []
    for j in jobs:
        try:
            request = j.request if isinstance(j.request, EmbedRequest) else reading.attach_images(conn, settings, j.request)
        except RenderError as exc:
            queue.fail(conn, j.id, f"image de la page : {exc}", retryable=False, now=now(), max_attempts=settings.max_attempts)
            log.warning("job %d: page image unavailable: %s", j.id, exc)
            continue
        if j.kind == "ocr":
            request = reading.retried(request, j.attempt)
        out.append(LeasedJobOut(
            id=j.id, kind=j.kind, model=j.model, attempt=j.attempt, lease_until=j.lease_until,
            request=llm.translate(settings.worker_engine, j.model, request),
        ))
    return LeaseOut(jobs=out)


@router.post("/jobs/{job_id}/result")
def result(
    job_id: int, body: Annotated[dict[str, Any], Body()], conn: Conn, settings: AppSettings, now: Now
) -> OutcomeOut:
    try:
        outcome = queue.complete(
            conn, job_id, body, now(), hooks=HOOKS, max_attempts=settings.max_attempts
        )
    except queue.JobNotFound:
        raise HTTPException(404, "job not found") from None
    if not outcome.accepted:
        log.info("late result for job %d ignored (status %s)", job_id, outcome.status)
    elif outcome.status != "done":
        log.warning("job %d: unusable result, job now %s", job_id, outcome.status)
        _refresh_document(conn, job_id)
    return OutcomeOut(accepted=outcome.accepted, status=outcome.status)


def _refresh_document(conn: sqlite3.Connection, job_id: int) -> None:
    """A generation job that ends in failure may end its document's generation."""
    doc_id = generation.document_id_of_job(conn, job_id)
    if doc_id is not None:
        generation.refresh_document_status(conn, doc_id)


@router.post("/jobs/{job_id}/fail")
def fail(job_id: int, body: FailBody, conn: Conn, settings: AppSettings, now: Now) -> OutcomeOut:
    try:
        outcome = queue.fail(
            conn, job_id, body.error, retryable=body.retryable, now=now(), max_attempts=settings.max_attempts
        )
    except queue.JobNotFound:
        raise HTTPException(404, "job not found") from None
    log.info("job %d failure reported: accepted=%s status=%s", job_id, outcome.accepted, outcome.status)
    if outcome.status == "failed":
        _refresh_document(conn, job_id)
    return OutcomeOut(accepted=outcome.accepted, status=outcome.status)
