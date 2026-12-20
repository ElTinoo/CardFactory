---
title: Job queue
tags: [server, queue]
sources: [server/app/queue.py, server/app/worker_api/routes.py, server/app/progress.py]
updated: 2026-12-20
---

# Job queue

A table (`jobs`) and plain functions in `server/app/queue.py`; no broker, no background task. The worker drives
it through the [worker API](http-api.md#worker-api). Rules and reasons: [`design.md` §6](../../design.md#6-worker-api).
State diagram: [Life cycles](../overview/lifecycles.md#job-jobsstatus).

## Functions
| Function | Does |
|---|---|
| `enqueue(conn, kind, model, request, now, *, chunk_id=None, context=None, batch=None)` | validates and inserts a `pending` job; `batch`: the launch it belongs to (the id of the launch's first job; a job without one starts its own); `payload_json` = `LLMRequest` JSON (`EmbedRequest` for `embed`). Refuses unknown kinds, the wrong type of request, an empty model, and `generate`/`ocr` without `output_schema` (`InvalidJobRequest`). |
| `lease(conn, *, kinds, models, max_jobs, now, lease_seconds, max_attempts)` | in one `BEGIN IMMEDIATE`: `requeue_expired`, pick the model of the first eligible job **by `batch`, then `id`**, lease up to `max_jobs` jobs of that model in that order (`attempts + 1`, `lease_until = now + lease_seconds`, `started_at = now`). `models=None` accepts any model; `[]` leases nothing. Returns `LeasedJob`s. |
| `requeue_expired(conn, now, max_attempts)` | expired leases → `failed` if out of attempts, else `pending`; `error = "réservation expirée"`. Runs inside `lease`. |
| `complete(conn, job_id, result, now, *, hooks, max_attempts)` | stores a result and runs the kind's hook (below). Returns `Outcome(accepted, status)`. |
| `fail(conn, job_id, error, *, retryable, now, max_attempts)` | only for a `leased` job: back to `pending` if retryable and attempts left, else `failed`. |
| `immediate(conn)` | context manager for `BEGIN IMMEDIATE … COMMIT` (rollback on exception). |

Errors are cut to `MAX_ERROR_LENGTH` (4096). Job contents (prompts, answers) are never logged. Each change of state is written in the [journal](journal.md).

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

## Batches and the visible queue
A **batch** is one launch: a document's generation (`start_generation`, a part, the changes, `retry_failed`), a reading
of pages, a Laboratory trial; a figure or an occlusion reading is a batch of one. The cards stage of a two-pass chunk is
enqueued by the facts hook **in its parent's batch**, so the worker finishes a document, both passes, before the next
one: ordering by id alone put the cards of document A behind the facts of a document B launched later. No reordering.

`started_at` is set at lease, and again by `/api/worker/activity` when the worker reports a job it was not on (a
worker leasing several jobs runs them one by one). `server/app/progress.py`:

| Function | Does |
|---|---|
| `durations(conn)` | median `finished_at - started_at` of the last 20 `done` jobs per kind of work (`ocr`, `generate:single`, `generate:facts`, `generate:cards`); none below 3 |
| `queue(conn, now)` | the batches with active jobs (not `embed`: background work), oldest first: `{batch, what (cards, reading, figure, occlusion, match, trial, other), document_id, trial_id, title, done, failed, total, running, remaining_seconds}`, and the sum `remaining_seconds`. `total` counts the cards stage each active facts job will create; the time left is a median per job still to run, minus what the running one has spent; `null` if a kind of work is not measured yet |
| `stop(conn, batch, now)` | "Arrêter" in the queue: in one transaction, a reading's active jobs are deleted (its pages are to read again, as `DELETE /documents/{id}/reading`), other active jobs fail with `STOPPED` ("arrêté à votre demande"), so "Relancer les morceaux en échec" resumes a document; then `refresh_document_status`. The job the worker is on runs to its end there; its answer is ignored (404 or not leased). |
