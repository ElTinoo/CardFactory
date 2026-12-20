---
title: Database
tags: [server, database]
sources: [server/app/db/connection.py, server/app/db/migrate.py, server/app/db/migrations/]
updated: 2026-12-20
---

# Database

One SQLite file (`APP_DB_PATH`). No ORM: plain SQL through `sqlite3`, rows as `sqlite3.Row`.

## Connections — `db/connection.py`
`connect(path, journal_mode)` creates the parent directory and opens the database with:
- `isolation_level=None`: **autocommit**; every transaction is explicit (`BEGIN IMMEDIATE … COMMIT`);
- `check_same_thread=False`, `row_factory = sqlite3.Row`;
- `PRAGMA foreign_keys = ON`, `PRAGMA busy_timeout = 5000`, `PRAGMA journal_mode = WAL|DELETE`.

Each HTTP request gets its own connection (`deps.db_conn`), closed afterwards; threads and sync hooks open theirs.
Write transactions that must not interleave use `queue.immediate(conn)` (a context manager: `BEGIN IMMEDIATE`,
`ROLLBACK` on any exception, `COMMIT`). It is used by the queue, document claims and extraction storage, and
generation start.

## Migrations — `db/migrate.py`
- Files `db/migrations/NNNN_name.sql`, numbered 1..N **without gaps** (checked), read as package resources.
- `migrate(conn)` creates `schema_version (version, name, applied_at)`, then runs each pending file with
  `executescript("BEGIN IMMEDIATE; <sql>; INSERT INTO schema_version …; COMMIT;")`: one migration, one transaction.
- A database newer than the code refuses to start (`RuntimeError`).
- Run at every startup (lifespan) and by CLI commands that open the database.
- **A released migration is never edited**: add a new file. Comments are free to change (no checksum).

| Version | File | Content |
|---|---|---|
| 1 | `0001_init.sql` | `profiles`, `documents`, `chunks`, `jobs` (+ index `jobs_queue`), `card_drafts`, `worker_status` |
| 2 | `0002_sessions.sql` | `sessions` |
| 3 | `0003_documents.sql` | `documents.title/size_bytes/error/chunk_target_tokens`, `document_pages` |
| 4 | `0004_generation.sql` | `jobs.chunk_id/context_json`, `profiles.settings_json`, `card_drafts.excerpt_found` |
| 5 | `0005_review.sql` | `card_drafts.original_fields_json`, index `card_drafts_review` |
| 6 | `0006_anki_export.sql` | `app_meta`, `card_drafts.anki_note_id`, index on `anki_state` |
| 7 | `0007_purge.sql` | `documents.purged_at` |
| 8 | `0008_worker_gpu.sql` | `worker_status.gpu_vendor/gpu_card/gpu_reason` |
| 9 | `0009_settings.sql` | `settings` (UI overrides), `worker_status.config_json` |
| 12 | `0012_lab.sql` | `profile_drafts`, `test_sets`, `test_set_items`, `trials`, `trial_outputs`, `trial_ratings`, `trial_prefs`; index on jobs' trial |
| 13 | `0013_reading.sql` | `page_texts`; `jobs.document_id`, `jobs.page_no`; `documents.title_custom` |
| 14 | `0014_zones.sql` | `page_zones`; `jobs.zone_id` |
| 15 | `0015_apkg.sql` | `card_drafts.exported_at` |
| 16 | `0016_similar.sql` | `embeddings`, `anki_notes`; `card_drafts.text_hash` |
| 17 | `0017_occlusions.sql` | `occlusions`; `jobs.occlusion_id` |
| 18 | `0018_chunk_state.sql` | `chunks.state` |
| 19 | `0019_parts.sql` | `chunks.part_no`, `chunks.part` (filled from the first heading for chunks made before), `documents.subdecks` |
| 20 | `0020_card_figures.sql` | `card_drafts.zone_id` (→ `page_zones`, `ON DELETE SET NULL`; index `card_drafts_zone`), `card_drafts.figure_media_synced` |
| 21 | `0021_lessons.sql` | `lessons` (+ indexes `lessons_profile`, unique `lessons_draft`): [Lessons](lessons.md) |
| 22 | `0022_job_batches.sql` | `jobs.batch` (filled with `id` for older jobs, index `jobs_batch`), `jobs.started_at`: [Job queue](job-queue.md#batches-and-the-visible-queue) |
| 23 | `0023_figure_suggestions.sql` | `card_drafts.suggested_zone_id` (→ `page_zones`, `ON DELETE SET NULL`; index `card_drafts_suggested_zone`): a figure described after the card, proposed by the model ([Generation](generation.md#a-figure-described-after-the-cards)) |
| 24 | `0024_strict_parts.sql` | no schema change: `strict_parts` in `prep_rules_json` of the documents without card nor generation job, `chunked` ones back to `uploaded` ([Parts](parts.md#strict-parts)) |
| 25 | `0025_document_order.sql` | `documents.position`: the home page's order (ascending; `-id` for the existing documents, a new one gets the smallest minus 1) |
| 28 | `0028_job_events.sql` | `job_events`: [Journal of the tasks](journal.md) |
| 27 | `0027_figure_purpose.sql` | `page_zones.purpose` (`learn` for the existing zones, `illustrate`: [Reading pages](reading.md#figures)) |
| 26 | `0026_reader.sql` | `page_zones.kind` (`figure` for the existing zones, `keep`, `important`: [Reading pages](reading.md#zones-of-interest-the-reader)), `documents.reader_page` (where the reader stopped) |
| 11 | `0011_profile_origin.sql` | `profiles.origin` (`file` or `ui`), `profiles.updated_at` |
| 10 | `0010_preparation.sql` | `documents.prep_rules_json`; `document_pages` rebuilt to accept `excluded = 'user'` |

## Schema (current, v28)
All tables are `STRICT`. Timestamps are integer Unix seconds (UTC). JSON columns are `TEXT` with `json_valid()` checks.

```mermaid
erDiagram
  profiles ||--o{ documents : "profile_id"
  documents ||--o{ document_pages : "ON DELETE CASCADE"
  documents ||--o{ chunks : "ON DELETE CASCADE"
  chunks ||--o{ jobs : "chunk_id"
  chunks ||--o{ card_drafts : "chunk_id"
  jobs ||--o{ card_drafts : "job_id"
  jobs ||--o{ job_events : "ON DELETE CASCADE"
```

| Table | Key columns | Notes |
|---|---|---|
| `documents` | `sha256` UNIQUE, `status`, `profile_id`, `deck`, `pages`, `title`, `error`, `chunk_target_tokens`, `purge_after`, `purged_at` | statuses: [Life cycles](../overview/lifecycles.md) |
| `document_pages` | PK (`document_id`, `page_no`), `char_count`, `image_count`, `needs_ocr`, `excluded` (`toc`/`blank`) | rewritten at each extraction |
| `page_texts` | PK (`document_id`, `page_no`), `text` (Markdown), `validated`, `edited`, `model`, `prompt_version` | kept across extractions ([Reading pages](reading.md)) |
| `page_zones` | `document_id`, `page_no`, `x0`…`y1` (points), `text` (NULL until described), `validated`, `edited` | figures described by the model |
| `occlusions` | `document_id`, `page_no`, `x0`…`y1` (points), `title`, `masks_json`, `hide_all`, `validated`, `anki_guid`, `anki_state`, `media_synced`, `exported_at` | [Figures with hidden labels](occlusion.md) |
| `chunks` | UNIQUE (`document_id`, `idx`), `page_start`, `page_end`, `heading_path`, `text`, `state`, `part_no`, `part` | brought to the new text at each extraction ([Changing the text](changes.md)) |
| `jobs` | `kind` (`generate`/`ocr`/`embed`), `model`, `payload_json` (an `LLMRequest`), `status`, `lease_until`, `attempts`, `result_json`, `error`, `chunk_id`, `context_json`, `document_id`, `page_no`, `zone_id` and `occlusion_id` (`ocr`), `batch` (the launch), `started_at` | `CHECK ((status='leased') = (lease_until IS NOT NULL))` |
| `job_events` | `job_id`, `attempt`, `at`, `event`, `detail`, `data_json` | kept 30 days ([Journal](journal.md)) |
| `card_drafts` | `note_type`, `fields_json`, `original_fields_json`, `tags`, `source_excerpt`, `importance`, `excerpt_found`, `status`, `anki_guid` UNIQUE, `anki_state`, `anki_note_id`, `reviewed_at`, `exported_at`, `text_hash`, `zone_id`, `figure_media_synced` | `fields_json` is plain text; HTML only at export; `zone_id`: the figure under the answer ([Generation](generation.md#figures-on-cards-appfigurespy)) |
| `lessons` | `profile_id`, `draft_id`, `kind`, `note_type`, `before_json`, `after_json`, `reason`, `active`, `created_at` | an edited or rejected card shown to the model by its profile; a copy, it outlives the card ([Lessons](lessons.md)) |
| `embeddings` | (`text_hash`, `model`) PK, `vector` | 512 `float16`, normalized |
| `anki_notes` | `note_id` PK, `guid`, `mod`, `deck`, `text`, `text_hash` | cache of the collection's texts, refreshed after each sync |
| `profiles` | `name` UNIQUE, `settings_json` (full `ProfileSpec`) | `deck`, `allowed_note_types`, `prompt_template`, `examples_json` are denormalized copies |
| `sessions` | `token_hash` PK (SHA-256), `created_at`, `last_seen`, `expires_at`, `user_agent` | |
| `worker_status` | `worker_id` PK, `last_seen`, `version`, `gpu_free`, `models_json`, `gpu_vendor`, `gpu_card`, `gpu_reason` | upserted by heartbeats |
| `app_meta` | `key` PK, `value` | `instance_id`, `last_draft_id` (see [Anki export](anki-export.md)) |
| `settings` | `key` PK, `value_json`, `updated_at` | UI overrides ([Settings page](settings.md)) |
| `schema_version` | `version` PK, `name`, `applied_at` | migrations |

`jobs.error` is also used for **informative notes** on successful jobs ("12 fait(s) retenu(s) sur 15",
"3 carte(s) écartée(s) : doublon ×2, …").

Deleting a document cascades to its pages and chunks; `documents.delete` first removes its card drafts and jobs
(they reference chunks without cascade), in one transaction.