---
title: Image and Compose
tags: [deployment, docker]
sources: [server/Dockerfile, .dockerignore, deploy/lock.sh, deploy/check_lock.py, deploy/requirements.lock, docker-compose.yml, deploy/compose.proxy.example.yml, deploy/compose.podman.example.yml, deploy/backup.sh, deploy/systemd/]
updated: 2026-12-06
---

# Image and Compose

Procedure for operators: [`docs/deployment.md`](../../deployment.md). This page explains the files.

## `server/Dockerfile`
Build context: the repository root (`.dockerignore` keeps out `.git`, venvs, data, `eval/`, docs, the worker, `.env`).

**Stage `runtime`**
- Base `python:3.13-slim-trixie` **pinned by digest** (`BASE_IMAGE`); `apt-get upgrade` applies Debian fixes, so
  rebuild with `--no-cache` to pick them up.
- `pip install -r deploy/requirements.lock`, then an assertion that the installed `anki` and `pymupdf` versions match
  `ANKI_VERSION` (Anki's spelling, `26.09.4`) and `PYMUPDF_VERSION`.
- Labels `org.opencontainers.image.{title,version,revision,licenses}`; env `ANKI_VERSION`, `PYMUPDF_VERSION`,
  `CARDFACTORY_VERSION` (inventory tools read them from the image), `PYTHONPATH=/app/server`, `HOME=/tmp`,
  `PROFILES_DIR=/app/profiles`.
- Copies `server/app`, `server/web`, `profiles`; `compileall` (the root filesystem is read-only at run time); then
  `CARDFACTORY_REVISION=${GIT_REVISION}`, last so that a new commit does not rebuild the layers above (shown on the home page).
- `USER 10001:10001` (Compose overrides it with `APP_UID:APP_GID`), `WORKDIR /app/server`, `CMD uvicorn
  app.main:create_app --factory --host 0.0.0.0 --port 8000 --proxy-headers --forwarded-allow-ips '*'`.

**Stage `test`**: adds pytest and httpx, the tests, `examples/` and `pyproject.toml`; runs the suite without the
`e2e`, `ollama`, `ui` and `eval` markers.

## `deploy/lock.sh` and `requirements.lock`
`lock.sh` installs `server/` in the **same base image** (Podman or Docker, source mounted read-only) and writes
`pip freeze --exclude cardfactory-server` to `deploy/requirements.lock`. Run it after any dependency change in
`server/pyproject.toml`; commit both. `deploy/check_lock.py` (run in CI) fails when a dependency declared in
`pyproject.toml` is missing from the lock or not satisfied by its pinned version.

## `docker-compose.yml`
Project `cardfactory`; anchor `x-common`: image `cardfactory:${CARDFACTORY_IMAGE_TAG}`, `user: ${APP_UID}:${APP_GID}`,
`read_only`, `no-new-privileges`, `tmpfs /tmp` (64 MB), `env_file: .env`, `restart: unless-stopped`.

| Service | Command | Memory | Volumes (`${CARDFACTORY_DATA}` →) | Network | Health |
|---|---|---|---|---|---|
| `app` | image CMD | 512 MB | `app`, `files`, `tmp` → `/data/…`; `TMPDIR=/data/tmp` | default + `internal` | `GET /health` |
| `sync` | `python -m anki.syncserver` (`SYNC_HOST=0.0.0.0`, `SYNC_PORT=8080`, `SYNC_BASE=/data/sync`) | 256 MB | `sync` | default + `internal` | TCP connect 8080 |
| `backup` (profile `backup`) | `python -m app.cli backup /data/backups --keep 7` | 256 MB | `app`, `sync`, `backups` | `none` | — |

Ports are published on `${APP_BIND}:${APP_PORT}` and `${SYNC_BIND}:${SYNC_PORT_PUBLISHED}` (127.0.0.1 by default).
The `internal` network (no outside access) carries the app → sync traffic (`ANKI_SYNC_ENDPOINT=http://sync:8080/`).

`deploy/compose.proxy.example.yml`: removes the ports (`!reset`, Compose ≥ 2.24) and joins an external `proxy` network.
`deploy/compose.podman.example.yml`: rootless Podman (`userns_mode: keep-id`, `label=disable`). Either is copied to
`compose.override.yml` (ignored by Git), which Compose loads automatically.

## `deploy/backup.sh` and `deploy/systemd/`
See [Operations](../server/operations.md#backup--opsbackupsettings-dest-keep7). `STACK` and `COMPOSE` are overridable
(e.g. `COMPOSE="podman compose"`); the systemd units are examples to adapt (user, paths, `OnFailure=`).

## Measured footprint
App ~82 MB idle, ~94 MB while extracting a 98-page PDF; sync ~30 MB ([`design.md` §10](../../design.md#10-deployment)).
