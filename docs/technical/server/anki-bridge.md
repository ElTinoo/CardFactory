---
title: Anki bridge
tags: [server, anki, sync]
sources: [server/app/anki_bridge/bridge.py, server/app/api/anki.py]
updated: 2026-12-03
---

# Anki bridge

`AnkiBridge` (`server/app/anki_bridge/bridge.py`) owns the app's copy of the collection
(`APP_COLLECTION_DIR/collection.anki2`) and syncs it with the `sync` service through the `anki` library, like one
more device. The copy is a **cache**: the reference is the sync server. Reasons: [`design.md` §8](../../design.md#8-anki-bridge-and-sync).

## Invariants
1. **One operation at a time**: a `threading.Lock`; `session(wait=False)` raises `Busy` (API: 409).
2. **Full sync = download only**: `_full_download` calls `full_upload_or_download(upload=False)`. A server asking for
   a full *upload* (empty server) → `AnkiError(EMPTY_SERVER)`.
3. **Note types are read, never written.** A test scans `server/app/` for `upload=True`, `models.add`,
   `update_dict`, `add_field`, `mod_schema`… and fails if it finds any.
4. **The sync key (`hkey`) lives in memory only**; refused once → log in again; refused twice → error.
5. **Only a downloaded copy is trusted.** `ready` is true once the marker `APP_COLLECTION_DIR/.downloaded` exists; it is
   written by `_full_download` when the downloaded collection holds at least one card. Until then the first sync
   **forces a full download**, `snapshot()` is empty (so generation is refused), and a collection without cards is
   refused (`NO_CARDS`). Reason: a fresh local collection and an empty server look "in sync" to Anki; the app would
   otherwise work on Anki's default note types (English "Basic") instead of the user's ("Basique").

## API
| Method | Does |
|---|---|
| `configured` | endpoint, user name and password all set |
| `session(wait=True)` | context manager: lock, open the collection (kept open), wait past the last sync (below), yield it |
| `sync(wait=True)` | one checked sync → `SyncResult(kind: "synced" | "full_download", server_message)` |
| `between_syncs(action, wait=True)` | sync → `action(col)` → sync under one lock. The first sync must succeed; a failure of the second returns `(result, error)`: changes go out with the next sync |
| `sync_in_background()` | thread `anki-startup-sync` (errors recorded in `status`) |
| `reset()` | close, delete the copy's directory (marker included), forget the key, sync (downloads again) |
| `snapshot()` | `Snapshot(decks, notetypes)` of the last sync, read from the copy if never synced |
| `status_dict()` | `configured, ready, busy, last_sync_at, last_result, last_error, server_message` |
| `ready` | the copy came from a full download of a collection with cards |
| `close()` | close the collection (shutdown) |

Hooks, filled by [Anki export](anki-export.md):
- `after_full_download: [fn(col) -> int]` — run after a download; if they added notes, the bridge syncs again to push them;
- `after_sync: [fn(col)]` — run after every successful sync.

## A sync, step by step (`_sync_locked`)
0. Copy not `ready` → `_full_download(col, login, None)` and stop there (`full_download`).
1. `sync_login` if no key; `sync_collection(auth, sync_media=False)` (media apart: `sync_media`);
   a `SyncErrorKind.AUTH` error drops the key and retries once.
2. `new_endpoint` in the answer → keep it.
3. `out.required` tells what is **still** required after the sync: `FULL_UPLOAD` → refuse; `FULL_SYNC` or
   `FULL_DOWNLOAD` → `_full_download` (close for full sync, download, reopen, hooks).
4. Refresh the snapshot (`read_decks`, `read_notetypes`).

`_sync_checked` turns `SyncError` / `NetworkError` into `AnkiError` with French messages, updates `status`, logs
`anki sync: <kind>`, then runs `after_sync`.

## Pitfalls handled
- **Same millisecond**: Anki pushes local changes only if the collection's modification time is *after* the last
  sync. `_wait_past_last_sync(col)` waits (≤ 2 s) until the clock passes `col.ls`; called on every `session()`,
  between the two syncs of `between_syncs`, and before the post-download hooks. A test fails without it.
- **Same second**: Anki may skip a sync entirely when both sides have the same modification time to the second;
  [Anki export](anki-export.md) therefore checks each note's `usn` instead of trusting "nothing to do".
- **Duplicate GUIDs**: `add_note()` accepts them; `find_note_by_guid(col, guid)` (SQL, since `guid:` search does
  not work) must be called first.

## Media — `sync_media(col, timeout)`
Called by [Anki export](anki-export.md) only, inside a session, when a [figure](occlusion.md) waits for its image. It waits for
a media sync already running, starts one, and waits for its end (`MEDIA_TIMEOUT`); failures become `AnkiError`, and the last
one is in `status.media_error`.

## Reading
- `read_notetypes(col)` → `NoteType(id, name, kind "standard"|"cloze", fields, sort_field, stock_kind)`;
  `stock_kind` = `originalStockKind` (1 Basic, 5 Cloze, 6 Image Occlusion → `image_occlusion` property).
- `users_types(candidates, key)`: among types of one stock kind, the user's own rather than `OWN_TYPES` (added to the
  collection by importing our `.apkg` files). Used wherever a type is found by its kind.
- `read_decks(col)` → `Deck(id, name)`, filtered decks excluded.
