---
title: HTTP API
tags: [server, api]
sources: [server/app/main.py, server/app/api/, server/app/worker_api/routes.py]
updated: 2026-12-20
---

# HTTP API

FastAPI also serves an OpenAPI description on `/docs` (Swagger UI), `/redoc` and `/openapi.json`.
Error bodies are `{"detail": "…"}`; many messages are in French because the UI shows them as they are.

## Guards
- **User API** (`/api/*`): routes are declared on the router `app.api.protected` (prefix `/api`), whose dependency
  `deps.require_session` checks the `cf_session` cookie and refreshes it. On top, a middleware refuses any
  `/api/*` request without a valid session **before routing** unless `app.api.is_public()` allows it:
  a route that forgets its guard stays closed. Without `APP_PASSWORD_HASH`: 503.
- **Worker API** (`/api/worker/*`): `Authorization: Bearer <WORKER_TOKEN>` (constant-time comparison); 401 with
  `WWW-Authenticate: Bearer`, or 503 when no token is configured.
- **Writes** with an `Origin` header that does not match `Host` → 403 (see [Authentication](auth.md)).

## Pages and public files
| Method | Path | |
|---|---|---|
| GET | `/health` | `{"status","db","schema_version"}`; 503 on database error. No auth. |
| GET | `/login` | login page |
| GET | `/` | the PWA (`index.html`) with a valid session, else 303 → `/login` |
| GET | `/sw.js`, `/manifest.webmanifest`, `/static/*` | PWA shell |

## Auth — `api/auth.py`
| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/api/auth/login` | `{"password"}` | 204 + cookie; 401 wrong password; 429 + `Retry-After` when throttled |
| POST | `/api/auth/logout` | | 204, session revoked, cookie deleted |
| GET | `/api/auth/me` | | `{"authenticated", "expires_at"}` |

## Documents — `api/documents.py`
| Method | Path | Notes |
|---|---|---|
| POST | `/api/documents` | multipart `file`. 413 too large, 415 not a PDF (`%PDF-`), 409 `{"detail","id"}` duplicate (sha256). 201 → `DocumentOut`; wakes the extractor |
| POST | `/api/documents/images` | multipart `files` (JPEG, PNG, at most 200): one document, a page each, in the order received; 409 same images, 413, 415, 422 unreadable image |
| PUT | `/api/documents/{id}/reader` | `{page}`: where the reading stopped (`reader_page` of `DocumentOut`) → 204; 422 out of the document |
| PUT | `/api/documents/order` | `{"ids": [...]}`: the home page's order (these documents first, in this order) → 204; 422 a document twice, 409 an unknown one |
| GET | `/api/documents` | list in the user's order (`position`; a new document first), with `chunk_count`, `ocr_pages`, `texts_to_validate`, `readings_failed`, `drafts_total`, `drafts_to_review`, `drafts_kept`, `drafts_to_send`, `drafts_to_export`, `strict_parts`, `auto_parts` (the level-1 headings start parts), and `progress`: the parts at each step (`parts.progress`: `prepare`, `ready`, `running`, `review`, `reviewed`, `anki`, `aside`; none before the first cut) |
| GET | `/api/documents/{id}` | `DocumentDetail` (+ `page_info[]`) |
| GET | `/api/documents/{id}/chunks` | chunks with an estimated `tokens` and `read_pages` (pages read by the model) |
| POST | `/api/documents/{id}/reextract` | `{"target_tokens"?}`; 409 while extracting or generating, or once purged |
| PATCH | `/api/documents/{id}` | `{"title"?, "deck"?, "subdecks"?}`. `subdecks`: one sub-deck per part, for the cards not in Anki yet. `title` (1–200 chars, spaces normalized): the displayed name; cards already generated keep their source field and `src::` tag. `deck`: for the cards not in Anki yet; 409 before the first generation, 422 if empty |
| GET | `/api/documents/{id}/layout` | the preparation: `{rules, pages: [{page, width, height, excluded, needs_ocr, chunks, lines: [{x0, y0, x1, y1, text, decision, heading}]}], locked, status}` |
| GET | `/api/documents/{id}/placement` | where each card comes from on the pages ([Cards on the page](placement.md)) |
| PUT | `/api/documents/{id}/preparation` | `{pages: {"3": "exclude"|"include"}, zones: [{page, mode: exclude|keep|restore|important, x0, y0, x1, y1}], cuts: [{page, y, cut, name, aside, marked_only}], strict_parts?, auto_parts?}` (PDF points; cuts: [Extraction](extraction.md#parts); `strict_parts`, `auto_parts` left out: unchanged) → saved, document re-chunked; 409 while extracting, once purged, or while generating: the whole document without strict parts, else when a page changed is in a part being generated ([Parts](parts.md#the-lock--partslock_reason)); 422 invalid rules |
| GET | `/api/documents/{id}/pages/{n}/image?w=&f=` | the page as PNG, or JPEG with `f=jpg` (the page viewer) (width 480, 960, 1440 or 2400), rendered in a child process and cached; 410 once the PDF is purged |
| GET | `/api/documents/{id}/reading` | `{pages: {"3": {job: waiting/running/failed/null, error, failure: {attempts, answer, done_reason, output_tokens}/null, text, validated, edited, prompt_version}}, zones: [{id, page, x0, y0, x1, y1, + same fields}], occlusions: [{id, page, x0, y0, x1, y1, title, masks, hide_all, validated, anki_state, media_synced, exported_at, job, error, failure}], active, to_validate, status}` ([Reading pages](reading.md)) |
| POST | `/api/documents/{id}/reading` | `{pages?: [n]}` (none: every page without text) → `{jobs}`; 409 once the generation started |
| DELETE | `/api/documents/{id}/reading` | drops the readings not finished |
| POST | `/api/documents/{id}/reading/validate` | validates every page read and figure described → `{validated, proposed_to}` (`proposed_to`: cards the model is asked about, [Generation](generation.md#a-figure-described-after-the-cards)) |
| PUT, DELETE | `/api/documents/{id}/pages/{n}/text` | `{text, validated}`: correct, validate; or remove the text; re-chunks when a validated text changes |
| POST | `/api/documents/{id}/zones` | `{page, x0, y0, x1, y1, kind?, purpose?, text?}` (points; `kind`: `figure` by default, `keep`, `important`; a figure's `purpose`: `learn` by default, `illustrate`; `text`: its caption, validated at once, no model) → `{id}` (+ `proposed_to` with a caption): a figure to describe, or a passage to transcribe ([Reading pages](reading.md#zones-of-interest-the-reader)) |
| PUT | `/api/documents/{id}/zones/{zone}/purpose` | `{purpose: learn|illustrate}` → `{changed}` (a validated figure: the document is cut again); 404 not a figure ([Reading pages](reading.md#figures)) |
| POST | `/api/documents/{id}/zones/{zone}/reading` | describe again → `{jobs}` |
| PUT | `/api/documents/{id}/zones/{zone}/text` | `{text, validated}` → `{proposed_to}`: when it becomes validated or its validated text changes, the cards of its page the model is asked about |
| DELETE | `/api/drafts/{id}/figure-suggestion` | 204: the figure the model proposed is not wanted |
| PUT | `/api/drafts/{id}/figure` | `{zone_id}` (null: none) → the draft, its proposal dropped; a validated figure of the same document (422), not once in Anki (409); its review state does not change, `exported_at` is cleared |
| GET | `/api/documents/{id}/figures` | `[{id, page, text}]`: the described figures its cards can show |
| GET | `/api/documents/{id}/zones/{zone}/image` | the figure as cards show it (JPEG, longest side 1600 px); 404 unknown, 410 PDF purged |
| DELETE | `/api/documents/{id}/zones/{zone}` | removes the figure and its description |
| POST | `/api/documents/{id}/occlusions` | `{page, x0, y0, x1, y1}` (points) → `{id}`: a [figure whose labels are hidden](occlusion.md); 409 once purged |
| POST | `/api/occlusions/{id}/locate` | ask the model for the masks again → `{jobs}` |
| PUT | `/api/occlusions/{id}` | `{masks: [{label, x0, y0, x1, y1}], title, hide_all, validated}` (0 to 1 of the figure); 409 if invalid or already in Anki |
| DELETE | `/api/occlusions/{id}` | removes the figure; 409 once in Anki |
| GET | `/api/occlusions/{id}/image` | the figure (JPEG); 410 once purged |
| DELETE | `/api/documents/{id}[?anki=true]` | 204; 409 while extracting. Deletes the PDF, its layout and images, chunks, card drafts and jobs. Notes already in Anki stay there, unless `anki=true`: they are first removed from the collection (sync → remove → sync); if that fails (503 not configured, 409 busy, 502 sync error), nothing is deleted |

`DocumentOut`: `id, filename, title, status, error, pages, size_bytes, chunk_target_tokens, created_at,
chunk_count, ocr_pages, drafts_total, drafts_to_review, purge_after, purged_at`.

## Generation — `api/generation.py`
| Method | Path | Notes |
|---|---|---|
| GET | `/api/profiles` | `[{id, …ProfileSpec, default, origin, updated_at, documents, lessons}]` (`lessons`: active lessons, [Lessons](lessons.md)) |
| POST | `/api/documents/{id}/generate` | `{"profile_id", "deck"?}` (default: the profile's deck) → `{"jobs", jobs_pending, jobs_done, jobs_failed, drafts}`; 409 if no collection copy, wrong status, already generated, unknown note type |
| POST | `/api/documents/{id}/generate-changes` | `{"replace": n}` → `{jobs, deleted, …}` ([Changing the text after the generation](changes.md)); 409 if `n` is not the number of cards to delete, or nothing changed |
| GET | `/api/documents/{id}/parts` | every part, empty ones included: `[{no, name, pages, chunks, cards, replace, busy, failed, not_started, to_read, to_validate, reading, read_failed: [page], aside, marked_only, to_send, in_anki, replace_gone, state}]` ([Parts](parts.md#the-state-of-a-part--partsoverview)) |
| POST | `/api/documents/{id}/parts/{no}/generate` | `{"replace": n, "profile_id"?, "deck"?}` → `{jobs, deleted, …}`: the part's chunks without cards yet; 409 if `n` is not the number of cards not reviewed of passages gone from the part, if it is being generated or read |
| POST | `/api/documents/{id}/parts/{no}/regenerate` | `{"replace": n, "profile_id"?}` → `{jobs, deleted, …}`; 409 if `n` is not the number of cards not reviewed of the part |
| POST | `/api/documents/{id}/retry-failed` | relaunch failed chunks; same answer |
| GET | `/api/documents/{id}/generation` | `{status, …progress}` (per-chunk progress, see [Generation](generation.md#progress-and-status)); also refreshes the status (lease-expiry failures) |
| GET | `/api/documents/{id}/drafts` | drafts of the document |

## Review — `api/review.py`
| Method | Path | Notes |
|---|---|---|
| GET | `/api/drafts/{id}` | draft + `chunk_text` |
| GET | `/api/documents/{id}/similar` | `{card id: [match]}` for the cards close to another one ([Similar cards](similar.md)); `GET /api/drafts/{id}` has the same list in `similar` |
| PATCH | `/api/drafts/{id}` | `{"action": accept|reject|edit|reset, "fields"?, "tags"?}`; 404, 409 (in Anki), 422 (invalid edit) |
| POST | `/api/drafts/bulk` | `{"ids": [...≤1000], "action": accept|reject|reset}` → `{"updated"}` |
| GET | `/api/documents/{id}/review` | `{document, part, counts, drafts}`; `?status=` and `?part=` (number of a part) filters; each draft has `part_no` (null once its passage is gone) and `part` |
| POST | `/api/queue/{batch}/stop` | `{stopped}`: the jobs stopped ([Job queue](job-queue.md#batches-and-the-visible-queue)); 404 if nothing is left to stop |
| GET | `/api/journal?document_id=&problems=&excerpts=` | `{now, jobs, more, waiting, waiting_models}`: the last tasks, attempt by attempt ([Journal](journal.md)); the start of each passage only with `excerpts=true` |
| GET | `/api/journal/{job}/answer` | `{answer}`: the model's last answer for a task (4000 characters at most, null without one); 404 |
| GET | `/api/overview` | `{now, version, revision, worker, jobs, queue, documents, cards_to_review, anki}` (status banner; `queue`: the launches still running, their progress and time left, `progress.queue`; `revision`: `CARDFACTORY_REVISION`, the commit of the image, or null) |

## Anki — `api/anki.py`
| Method | Path | Notes |
|---|---|---|
| GET | `/api/anki/status` | `{configured, ready, busy, last_sync_at, last_result, last_error, server_message}` |
| POST | `/api/anki/sync` | `{"result": synced|full_download, "server_message"}`; 503 not configured, 409 busy, 502 sync error |
| GET | `/api/anki/decks`, `/api/anki/notetypes` | snapshot of the last sync |
| GET | `/api/documents/{id}/export?anki=` | the document as a `.cardfactory` file; `anki=true` keeps the link to the Anki notes; 409 while being processed ([Export and import](transfer.md)) |
| POST | `/api/documents/import` | multipart `file`: a `.cardfactory` file → `{id, title, profile, anki, copy, pdf}`; 413, 422 refused, nothing written |
| GET | `/api/profiles/{id}/export` | the profile and its lessons, YAML |
| POST | `/api/profiles/import` | multipart `file`: a profile export or a `profiles/*.yaml` file → `{id, name, renamed, lessons}` |
| POST | `/api/documents/{id}/apkg` | the kept cards as a file (`X-Card-Count` header), marked as exported; 409 no kept card ([Anki package](anki-package.md)) |
| POST | `/api/documents/{id}/send-to-anki` | `{added, already_present, errors[], second_sync_error, status}`; 503/404/409/502 |

## Settings — `api/settings.py`
| Method | Path | Notes |
|---|---|---|
| GET | `/api/settings` | editable settings with value, default, origin; worker pins; read-only info (never secret values) |
| PUT | `/api/settings` | `{key: value | null}`, all or nothing (422) — see [Settings page](settings.md) |

## Worker API — `worker_api/routes.py`
| Method | Path | Body | Result |
|---|---|---|---|
| POST | `/api/worker/heartbeat` | `{worker_id, version?, gpu_free?, models[], gpu_vendor?, gpu_card?, gpu_reason?, config?}` (`config` ≤ 4 KiB: `{pinned, effective}`) | `{"ok": true, "config": {worker settings set on the server}}` |
| POST | `/api/worker/activity` | `{worker_id, job_id, phase: "loading" \| "running"}`, every 5 s while a job runs | `{"ok": true}`; refreshes `last_seen`; kept in memory (`app.state.worker_activity`), cleared by the next heartbeat; the overview shows it as `worker.activity` `{phase, kind, document, page, seconds}` while the job is leased and the last signal is under 30 s old; the first signal for a job sets its `started_at` (time left, [Job queue](job-queue.md#batches-and-the-visible-queue)) |
| POST | `/api/worker/lease?max=1..50&kinds=generate,ocr,embed` | `{worker_id, models?}` (`null` = any model) | `{"jobs": [{id, kind, model, attempt, lease_until, request: {method, path, body}}]}`; 422 unknown kind |
| POST | `/api/worker/jobs/{id}/result` | raw engine JSON | `{accepted, status}`; 404 unknown job |
| POST | `/api/worker/jobs/{id}/fail` | `{error, retryable=true}` | `{accepted, status}` |

`accepted: false` means a late answer for a finished job (ignored). After a result that the hook rejected, or a
final failure, the document status is refreshed. See [Job queue](job-queue.md).
