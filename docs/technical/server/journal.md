---
title: Journal of the tasks
tags: [server, queue]
sources: [server/app/journal.py, server/app/queue.py, server/app/db/migrations/0028_job_events.sql]
updated: 2026-12-20
---

# Journal of the tasks

What happened to each job, attempt by attempt, for the user to see where a problem is. A job only keeps its last error:
once it succeeds, why the attempts before were refused would be lost. The worker has nothing to do with it: the
server already knows everything written here.

## Events (`job_events`)
Written by the [queue](job-queue.md) in the transaction that changes the job (`journal.record`).

| Event | When | `detail`, `data_json` |
|---|---|---|
| `leased` | given to the worker: an attempt starts | |
| `loading`, `running` | the worker's `/activity`: the model is loading; it answers, after a loading | |
| `answer` | a result arrives | `seconds` since the start, `tokens_in`, `tokens_out`, `load_seconds`, `engine_seconds`, `done_reason` (`measures`: the engine's own fields, left out when missing) |
| `done` | the hook accepted it | what the hook says ("12 fait(s) retenu(s) sur 15") |
| `retry`, `failed` | refused by the hook, failure reported by the worker, lease expired | the error |
| `stopped` | "Arrêter" in the queue | |

- **No text of a document, no answer of the model** is written there. The start of the passage is read from the document
  when asked (`excerpts=true`: the chunk, or the text read of a page or a zone), the last answer from `jobs.result_json`.
- Kept `KEEP_DAYS` (30), by the hourly [maintenance](operations.md); gone with the job (cascade). A reading stopped by
  the user has its jobs deleted: it leaves the journal.
- A job from before the journal, or imported, has no event: it shows with its last state only.

## Reading it
`journal.read(conn, doc_id, problems, excerpts)`: the last `MAX_JOBS` (200) jobs started or finished, oldest first, with
their events; the number of jobs not started and their models. `problems`: only the jobs failed, or an attempt of which
was. The background comparison of cards (`embed`) shows only when it failed.

`n` / `total` is the job's place in its launch, **in passages, not in requests** (`_places`): the facts and the cards of a
passage are one, as the second job is created after the first; a count of jobs would grow on the way.

Routes: `GET /api/journal`, `GET /api/journal/{job}/answer` ([HTTP API](http-api.md)). Interface: [Web UI](web-ui.md#the-journal).
