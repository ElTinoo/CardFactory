# Restoring CardFactory

Paths below are on the host, relative to the stack directory (`CARDFACTORY_DATA=./data` by default).

## What is backed up

| Data | Where | Backup |
|---|---|---|
| App database (`app.db`: documents, chunks, cards, Anki states) | `data/app/app.db` | `deploy/backup.sh` |
| Sync server (reference collection and media) | `data/sync/<account>/` | `deploy/backup.sh` |
| Original PDFs | `data/files/` | your filesystem snapshots, if any (purged 30 days after insertion) |
| App's copy of the collection | `data/app/collection/` | **nothing**: it is downloaded again |

Each backup is a directory `data/backups/cardfactory-YYYYmmdd-HHMMSS/` (7 kept) with:
- `app/app.db`;
- `sync/<account>/collection.anki2`, `media.db` and `media/`;
- `MANIFEST.json`, with the size and SHA-256 of every file.

Every SQLite copy is integrity-checked when the backup is made.

## Rule for Anki clients

After **any** restore of the sync server: full sync, **"Upload" from Anki Desktop** (the most up to date), then **"Download"** on the other devices.
If in doubt about Anki Desktop itself, first re-import your latest `.colpkg` or one of Anki's automatic backups.

## Case 1: damaged app database or sync collection

1. Stop the stack:
   ```sh
   docker compose down
   ```
2. Pick a backup, usually the latest:
   ```sh
   ls -1d data/backups/cardfactory-* | tail -3
   B=data/backups/cardfactory-YYYYmmdd-HHMMSS
   head -20 $B/MANIFEST.json
   ```
3. Set the current state aside (delete nothing):
   ```sh
   S=$(date +%Y%m%d-%H%M)
   mv data/app data/app.before-restore-$S
   mv data/sync data/sync.before-restore-$S
   mkdir data/app data/sync
   ```
4. Restore `app.db` and the sync server. The app's copy of the collection is **not** restored: the app downloads it.
   ```sh
   cp -a $B/app/app.db data/app/app.db
   cp -a $B/sync/. data/sync/
   ```
   Ownership must match `APP_UID:APP_GID`.
5. Start and check:
   ```sh
   docker compose up -d && docker compose logs --tail 30 app
   ```
   The log shows `full sync required: downloading the collection`, then `anki sync: full_download`.
6. Anki clients: apply the rule above.
7. Cards sent **after** the backup: `app.db` and the server go back to the same instant, so these cards are "to send" again. On each document concerned, *Send to Anki*. The deterministic `guid` prevents duplicates: a card that Anki Desktop already uploaded back to the server is recognized as "already present".
8. After a few days without trouble, delete the `*.before-restore-*` directories.

## Case 2: filesystem snapshot

When you need to go back further than the kept backups, or the PDFs are affected too:
1. `docker compose down`;
2. restore the data directory from the snapshot (ZFS, btrfs…);
3. apply case 1 from step 4 **with the backup contained in that snapshot** (`data/backups/`). SQLite files in a snapshot taken during a write are only crash-consistent: the backup is safer;
4. then the client rule.

## Case 3: loss of the host

1. Install a new host following `docs/deployment.md`, with the same `.env` (kept in your password manager or another safe place).
2. Bring back `data/backups/` (from your off-site copy), then apply case 1 from step 4.
3. The worker reconnects by itself, as long as the server's URL is unchanged.

## Restore drill

Rehearsed on 2026-11-29 with Podman and the production constraints (read-only containers, dedicated UID):
1. backup (sync stopped);
2. simulated loss of `app/` and `sync/`;
3. restore following case 1.

Results: the app downloads its copy of the collection again. The 50 `synced` cards and the 5 rejected ones keep their states. A new send adds nothing. Anki Desktop syncs without conflict, with the same number of notes, hence no duplicates.
