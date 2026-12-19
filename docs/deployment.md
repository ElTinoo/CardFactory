# Deploying CardFactory

This guide installs the server (web app and Anki sync server) on a Linux host with Docker
(or Podman with `podman compose`), and the worker on the GPU machine. See `docs/design.md` §2 and §10 for the reasons behind the choices.

## 1. Server

### Prerequisites
- Docker 24+ with Compose v2 (or Podman 4+), about 1 GB of disk for the image, ~150 MB of RAM.
- To reach it from other devices: a reverse proxy with HTTPS in front (Caddy, Traefik, nginx…), ideally restricted to
  your LAN or VPN, with a host name for the app (e.g. `cards.example.org`) and one for the sync server
  (e.g. `anki-sync.example.org`). On a single machine, none of this is needed: use `http://localhost:8000`.

Two ways to get the cards into Anki, to choose now (you can change later):
- **with the sync server** of this stack: cards arrive in Anki at the next sync, but all your devices must then sync
  with your server instead of AnkiWeb;
- **without it**: you download the cards as `.apkg` files and import them. Nothing changes in your Anki.

### Install
```sh
git clone https://github.com/ElTinoo/CardFactory.git /opt/cardfactory
cd /opt/cardfactory
git checkout v0.10.1
cp .env.example .env && chmod 600 .env
```

Create the data directory, owned by the user the containers will run as:
```sh
mkdir -p data/{app,files,tmp,sync,backups}
# APP_UID / APP_GID in .env must match its owner (id -u / id -g)
```

Fill in `.env` (never commit it, never paste its values anywhere):
- `WORKER_TOKEN`: `python3 -c "import secrets; print(secrets.token_urlsafe(32))"`;
- with the sync server: `SYNC_USER1=user:password`, and the same account in `ANKI_SYNC_USERNAME` / `ANKI_SYNC_PASSWORD`;
  without it, leave the three empty;
- `APP_PASSWORD_HASH`, after the build:
  ```sh
  docker compose build
  docker compose run --rm --no-deps app python -m app.cli hash-password
  ```
  It asks for a password of at least 12 characters, twice, and prints the line to paste. Keep the single quotes:
  Compose would interpolate the `$` signs. With rootless Podman, do the section below first.

### Without the Anki sync server
Leave `SYNC_USER1`, `ANKI_SYNC_USERNAME` and `ANKI_SYNC_PASSWORD` empty, and **everywhere this guide says
`docker compose up -d`, run `docker compose up -d --no-deps app`**: the `sync` service cannot start without an account.
Cards are then generated for Basic and Cloze, and each document offers "Télécharger pour Anki (.apkg)": open the file
with Anki (2.1.50 or later), which can keep syncing with AnkiWeb. Skip "Anki: first sync" below.

### Check and start
```sh
docker compose run --rm --no-deps app python -m app.cli selfcheck   # paths, permissions, disk, SQLite modes
docker compose up -d
docker compose ps        # both services "healthy" after ~30 s
```
The `sync` endpoint check of `selfcheck` is only a warning before `up`, and always without the sync server.
Then open the app (`http://localhost:8000`, or your host name) and log in.

`APP_DB_JOURNAL_MODE=DELETE` is the safe default. On a local filesystem (ext4, XFS, ZFS without virtualization), `selfcheck` tells whether `WAL` works too.

### Rootless Podman
`podman compose` (with `podman-compose` installed) works with the same files. Add the override that maps your user
into the containers and handles SELinux:
```sh
cp deploy/compose.podman.example.yml compose.override.yml
```
To restart the stack after a reboot, enable Podman's restart service for your user:
`systemctl --user enable podman-restart.service` (and `loginctl enable-linger $USER` if it must run without a session).

### Reverse proxy
The app listens on `127.0.0.1:8000` and the sync server on `127.0.0.1:8080` (see `APP_BIND`, `APP_PORT`, `SYNC_BIND`, `SYNC_PORT_PUBLISHED`).
With a proxy running in Docker, use the override instead of published ports:
```sh
cp deploy/compose.proxy.example.yml compose.override.yml   # Compose picks it up automatically
docker compose up -d
```
The proxy then reaches `cardfactory-app-1:8000` and `cardfactory-sync-1:8080`.

Caddy example:
```caddyfile
cards.example.org {
	request_body {
		max_size 110MB    # a bit above MAX_UPLOAD_MB
	}
	reverse_proxy cardfactory-app-1:8000
}
anki-sync.example.org {
	reverse_proxy cardfactory-sync-1:8080
}
```
The app trusts the proxy's `X-Forwarded-*` headers: do not publish its port to untrusted networks.

### Anki: first sync
The app refuses an empty sync server and never uploads. In Anki Desktop:
1. **Back up first**: *File → Export → Anki Collection Package (.colpkg)*, with media.
2. *Preferences → Syncing → Self-hosted sync server*: `https://anki-sync.example.org/`, then log in with the `SYNC_USER1` account.
3. Sync, and choose **Upload** when asked for a full sync.
4. In the app, click the "Anki" pill at the top, then *Synchroniser maintenant*: the app downloads its copy.
5. Other devices (AnkiDroid, AnkiMobile): same server setting, then **Download**.

If you used AnkiWeb before, your devices now sync with your server only; AnkiWeb keeps its last copy.

## 2. Backups

```sh
deploy/backup.sh     # stops sync for a few seconds, backs up to data/backups/, restarts sync
# with Podman: COMPOSE=podman-compose deploy/backup.sh
```
Nightly, with systemd: adapt `deploy/systemd/cardfactory-backup.{service,timer}` (user, paths, `OnFailure=`), then
```sh
sudo install -m 644 deploy/systemd/cardfactory-backup.* /etc/systemd/system/
sudo systemctl daemon-reload && sudo systemctl enable --now cardfactory-backup.timer
```
Optional monitoring: put `HC_URL=https://hc-ping.com/<uuid>` in `/etc/cardfactory/backup.env` (mode 600).
Copy `data/backups/` off the host (or snapshot and replicate the data directory). Restoring: `docs/restore.md`.

## 3. Worker (GPU machine)

See `worker/README.md`. In short: install Ollama and the model (`ollama pull qwen3.8:latest`, and `ollama pull qwen3-embedding:4b` to have possible duplicates flagged), install the worker in a venv,
set `CARDFACTORY_URL=https://cards.example.org` and `WORKER_TOKEN` in `~/.config/cardfactory/worker.env`, enable the user service.
The GPU check uses `rocm-smi` (AMD) or `nvidia-smi` (NVIDIA), whichever is installed; without either, set `GPU_CHECK=off`.
The "Worker" pill of the app turns green once the worker has made contact.

If your server uses an internal certificate authority, set `CA_BUNDLE`.

## 4. Updates

```sh
cd /opt/cardfactory
deploy/backup.sh
git fetch --tags && git checkout vX.Y.Z
$EDITOR .env                                # CARDFACTORY_IMAGE_TAG=X.Y.Z; compare with .env.example for new settings
grep '^anki==' deploy/requirements.lock     # Anki version changed? check your clients' compatibility first
GIT_REVISION=$(git rev-parse --short HEAD) docker compose build --no-cache
docker compose up -d
docker compose exec app python -m app.cli selfcheck
```
Read the version's notes in `CHANGELOG.md` first. On the GPU machine, update the worker too:
`~/.local/share/cardfactory-worker/venv/bin/pip install --upgrade ./worker`, then `systemctl --user restart cardfactory-worker`.

Migrations run at startup. There is no automatic rollback: restore the backup and check out the previous tag.
