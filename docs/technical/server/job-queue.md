---
title: Job queue
tags: [server, queue]
sources: [server/app/queue.py, server/app/worker_api/routes.py]
updated: 2026-12-02
---

# Job queue

A table (`jobs`) and plain functions in `server/app/queue.py`; no broker, no background task. The worker drives
it through the [worker API](http-api.md#worker-api). Rules and reasons: [`design.md` §6](../../design.md#6-worker-api).
State diagram: [Life cycles](../overview/lifecycles.md#job-jobsstatus).

## Functions
| Function | Does |
|---|---|
| `enqueue(conn, kind, model, request, now, *, chunk_id=None, context=None)` | validates and inserts a `pending` job; `payload_json` = `LLMRequest` JSON (`EmbedRequest` for `embed`). Refuses unknown kinds, the wrong type of request, an empty model, and `generate`/`ocr` without `output_schema` (`InvalidJobRequest`). |
| `lease(conn, *, kinds, models, max_jobs, now, lease_seconds, max_attempts)` | in one `BEGIN IMMEDIATE`: `requeue_expired`, pick the model of the **oldest** eligible job, lease up to `max_jobs` jobs of that model (`attempts + 1`, `lease_until = now + lease_seconds`). `models=None` accepts any model; `[]` leases nothing. Returns `LeasedJob`s. |
| `requeue_expired(conn, now, max_attempts)` | expired leases → `failed` if out of attempts, else `pending`; `error = "réservation expirée"`. Runs inside `lease`. |
| `complete(conn, job_id, result, now, *, hooks, max_attempts)` | stores a result and runs the kind's hook (below). Returns `Outcome(accepted, status)`. |
| `fail(conn, job_id, error, *, retryable, now, max_attempts)` | only for a `leased` job: back to `pending` if retryable and attempts left, else `failed`. |
| `immediate(conn)` | context manager for `BEGIN IMMEDIATE … COMMIT` (rollback on exception). |

Errors are cut to `MAX_ERROR_LENGTH` (4096). Job contents (prompts, answers) are never logged.

## Accepting a result
`complete()` accepts a result when the job is `leased`, **or** `pending` with `attempts > 0` (its lease expired,
but the answer still arrived: the first result wins). A `done` or `failed` job ignores it → `accepted: false`.

## Result hooks
```python
ResultHook = Callable[[sqlite3.Connection, sqlite3.Row, Any, int], None]   # (conn, job_row, raw, now)
```
Inside `complete()`'s transaction: the job is set `done`, then `SAVEPOINT result_hook`, then
`hooks[job.kind](conn, row, result, now)`.
- The hook raises **`InvalidResult`** → `ROLLBACK TO result_hook` (whatever it wrote disappears), the job goes back
  to `pending` (or `failed` when `attempts >= max_attempts`), `error = "résultat invalide : …"`; `result_json` is
  kept for debugging. Outcome `accepted: true, status: pending|failed`.
- Any other exception rolls back the whole transaction: the lease will expire and the job be retried.
- The hook may enqueue new jobs in the same transaction (the `facts` → `cards` chaining of
  [Generation](generation.md)).

The worker API passes its `HOOKS` (`generate` → `generation.handle_generate_result`, `ocr` → `reading.handle_result`, `embed` → `similar.handle_result`). A `generate` job without
`context_json` (created by hand with `app.cli enqueue`) is stored without processing.

## Concurrency
Every state change is in a `BEGIN IMMEDIATE` transaction, so two workers never lease the same job.
SQLite's `busy_timeout` (5 s) absorbs contention. Index `jobs_queue (status, kind, model, id)`.

## Notes
- An attempt counts at lease time, so an expired lease costs an attempt.
- `LEASE_MAX=1` on the worker re-checks the GPU before each job; a larger batch leases several jobs whose leases
  run concurrently.
- `ocr` jobs read a page ([Reading pages](reading.md)); `embed` jobs compare cards: they are created by the lease route when the queue
  has nothing else for the worker ([Similar cards](similar.md)).
