---
title: Operations
tags: [server, ops, backup]
sources: [server/app/ops.py, server/app/maintenance.py, server/app/logging_setup.py, deploy/backup.sh]
updated: 2026-12-20
---

# Operations

## Backup — `ops.backup(settings, dest, keep=7)`
CLI: `python -m app.cli backup DEST --keep N`; Compose service `backup`; nightly via `deploy/backup.sh`.

1. Work in `DEST/.tmp-cardfactory-<stamp>/`, renamed to `DEST/cardfactory-YYYYmmdd-HHMMSS/` at the end (a failed
   backup leaves nothing half-written).
2. `app/app.db` copied with `_sqlite_copy`.
3. Under `SYNC_BASE`: every SQLite file (`.anki2`, `.db`, `.db2` with the SQLite magic) copied with `_sqlite_copy`;
   media directories (`media/`, `*.media/`) copied as they are (`copytree`).
4. `MANIFEST.json`: `created`, and for every file its path, size and SHA-256.
5. Rotation: only directories starting with `cardfactory-` are counted; the newest `keep` stay.

`_sqlite_copy(src, dst)`:
- opens the source with `timeout = LOCK_WAIT` (10 s) and reads it once: **`anki.syncserver` holds its collections
  under an exclusive lock**, so with `sync` running this fails fast with "le service sync doit être arrêté pendant
  le dump" (Python's backup API would otherwise retry forever);
- `source.backup(target, pages=1024)` with a progress callback enforcing `COPY_DEADLINE` (600 s);
- target in journal mode `DELETE` (one self-contained file);
- check: `integrity_check` for the app database, `quick_check` for Anki files (their indexes use Anki's `unicase`
  collation, replaced by a case-folding stand-in).

Unless `SYNC_USER1` is empty in `.env` (no sync server: only the backup runs),
`deploy/backup.sh` stops `sync`, runs the `backup` service, **always** restarts `sync` (trap), and sends optional
monitoring pings (`HC_URL`: `/start`, success, `/fail`) without printing the URL. Restore: [`docs/restore.md`](../../restore.md).

## Self-check — `ops.selfcheck(settings, role, min_free_mb)`
CLI: `python -m app.cli selfcheck [--role app|sync] [--min-free-mb N]`; prints each `Check(name, ok, detail, blocking)`
and ends with `selfcheck : OK` or a failure (exit code 1 if a blocking check failed).

| Check | Role | Blocking |
|---|---|---|
| write + owner of each data directory and `TMPDIR` | app: db dir, collection dir, files; sync: `SYNC_BASE` | yes |
| free space ≥ `min_free_mb` on the first directory | both | yes |
| `sqlite_concurrency` in `DELETE` and `WAL`: two writer processes (300 rows each) + concurrent reads, all rows seen, integrity ok | both | app: the configured mode; sync: WAL |
| sync endpoint reachable (any HTTP answer counts) | app | no (warning before `up`) |
| versions of `anki` and `pymupdf` | both | no |

## Purge of original PDFs — `maintenance.py`
The same hourly run drops the [journal](journal.md) events older than 30 days.

`Maintenance` runs `purge_due` at start and then hourly (`INTERVAL_SECONDS`): documents `in_anki` with
`purge_after <= now` and `purged_at IS NULL` → the PDF file is deleted and `purged_at` set. Chunks, drafts and
excerpts stay. A purged document can no longer be re-extracted (409). Disabled with `MAINTENANCE_ENABLED=false`.

## Logging — `logging_setup.py`
`setup_logging(level)` attaches one stderr handler to the `cardfactory` logger (children `cardfactory.anki`,
`.extractor`, `.worker_api`, `.documents`, `.auth`, `.profiles`, `.maintenance`, `.anki_export`).
Logged: ids, counts, durations, statuses. **Never** logged: secrets, prompts, LLM answers, card text.
