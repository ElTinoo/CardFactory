---
title: Architecture
tags: [overview]
sources: [server/app/main.py, worker/cardfactory_worker/main.py, docker-compose.yml]
updated: 2026-12-06
---

# Architecture

## Components

```mermaid
flowchart LR
  subgraph Clients
    B[Browser / phone PWA]
    AD[Anki Desktop / AnkiDroid]
  end
  subgraph Server["Server (Docker)"]
    APP["app: FastAPI (uvicorn)"]
    SYNC["sync: python -m anki.syncserver"]
    DB[(app.db SQLite)]
    COL[(collection copy .anki2)]
    FILES[(PDF files)]
  end
  subgraph GPU["GPU machine"]
    W[worker]
    O[Ollama]
  end
  B -- HTTPS, session cookie --> APP
  AD -- Anki sync protocol --> SYNC
  APP -- sync like a device --> SYNC
  APP --- DB & COL & FILES
  W -- "HTTPS polling, Bearer token" --> APP
  W -- "/api/chat" --> O
```

- **`app`**: one FastAPI process (`app.main:create_app`). It serves the PWA and the user API, the worker API,
  runs background threads, and owns its copy of the Anki collection.
- **`sync`**: the stock Anki sync server from the same `anki` package, same version as the app's library.
- **worker**: a standard-library Python process on the GPU machine. It only makes outgoing calls. It can serve several servers, by priority ([Worker](../worker/worker.md)).

## Inside the `app` process

`create_app(settings)` builds the application; everything lives on `app.state`:

| `app.state.` | Type | Role |
|---|---|---|
| `settings` | `Settings` | [configuration](../server/configuration.md) |
| `clock` | `() -> int` | Unix seconds; replaced in tests (`FakeClock`) |
| `login_throttle` | `LoginThrottle` | [failed login lockout](../server/auth.md) |
| `extractor` | `Extractor` | background thread: [PDF extraction](../server/extraction.md) |
| `maintenance` | `Maintenance` | hourly thread: [PDF purge](../server/operations.md) |
| `anki` | `AnkiBridge` | [collection copy and sync](../server/anki-bridge.md), with the [export hooks](../server/anki-export.md) installed |

**Startup (lifespan)**: open the database → apply [migrations](../server/database.md) → load
[profiles](../server/profiles.md) → warn about missing `WORKER_TOKEN` / `APP_PASSWORD_HASH` / Anki settings →
start the extractor and maintenance threads → start a background Anki sync if configured.
**Shutdown**: stop the threads, close the collection.

**Threads**: uvicorn's event loop and its thread pool (sync route handlers run there), `extractor`,
`maintenance`, `anki-startup-sync`. Each request opens **its own SQLite connection** (`deps.db_conn`);
background threads open theirs. Concurrency control is SQLite's (`BEGIN IMMEDIATE`, `busy_timeout` 5 s) plus
one `threading.Lock` around the Anki collection.

**Middlewares** (outermost first): cross-origin write refusal → session check on `/api/*` → security headers.
See [Authentication](../server/auth.md).

**Child processes**: each PDF extraction runs `python -m app.pipeline.extract_child` with memory and time
limits, so a malicious PDF can only kill that child.

## Main data flow

```mermaid
sequenceDiagram
  participant U as User (PWA)
  participant A as app
  participant W as worker
  participant L as Ollama
  participant S as sync
  U->>A: POST /api/documents (PDF)
  A->>A: extractor thread: child process → pages, chunks
  U->>A: POST /documents/{id}/generate {profile}
  A->>A: enqueue one generate job per chunk
  loop while jobs are pending
    W->>A: heartbeat, lease
    A-->>W: {method, path, body} for Ollama
    W->>L: relay
    L-->>W: raw answer
    W->>A: result
    A->>A: result hook: validate → facts job → cards job → drafts
  end
  U->>A: review drafts (PATCH /api/drafts/{id})
  U->>A: POST /documents/{id}/send-to-anki
  A->>S: sync → add notes → sync
```

## Code map
```
server/app/
  main.py            app factory, middlewares, lifespan, pages
  config.py          Settings (environment)
  deps.py            FastAPI dependencies: db connection, clock, session guard, cookie
  api/               user API routers (all on `protected`, except auth login/logout)
  worker_api/        worker API router (Bearer token)
  auth/              passwords (scrypt), sessions, throttle
  db/                connection, migrate, migrations/*.sql
  queue.py           job queue
  llm/               neutral request + engine adapters (ollama)
  documents.py       documents table helpers and statuses
  pipeline/          pdf.py (rules), extractor.py (thread), extract_child.py, generation.py, evaluation.py
  profiles.py        YAML profiles
  review.py          review actions
  anki_bridge/       AnkiBridge (collection copy, sync)
  anki_export.py     drafts → notes, sync hooks
  maintenance.py     purge thread
  ops.py             backup, selfcheck
  cli.py             python -m app.cli
  logging_setup.py   "cardfactory" logger → stderr
server/web/          PWA (index.html, login.html, static/, sw.js, manifest)
worker/cardfactory_worker/  config, http, server_api, engine, gpu, main
profiles/            default profiles (YAML)
```
