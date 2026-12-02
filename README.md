# CardFactory

[![CI](https://github.com/ElTinoo/CardFactory/actions/workflows/ci.yml/badge.svg)](https://github.com/ElTinoo/CardFactory/actions/workflows/ci.yml)

Self-hosted tool that turns documents (PDF, scans, photos) into Anki cards with a **local** LLM,
with a human review before the cards enter Anki through a self-hosted sync server.

- **Local first**: no document, prompt or card leaves your machines.
- **Quality over speed**: a two-pass generation (select facts with reasoning, then write cards), schema-constrained output,
  validation of every card, and a check that the quoted source excerpt really is in the document.
- **You stay in control**: card-by-card review in a PWA (keyboard shortcuts, editing, bulk actions); nothing reaches Anki unreviewed.
- **Safe with your collection**: the app never creates or modifies note types, never uploads a full sync, and uses deterministic
  note GUIDs, so re-sending never duplicates cards.

**Status: v0.1, single user.** The full cycle works (upload → generation → review → Anki). The UI is in French for now.
See the roadmap in [`docs/design.md`](docs/design.md#12-roadmap).

## How it works

```
PDF ─▶ server (extraction, chunking, prompts, job queue, review UI, Anki bridge, Anki sync server)
              ▲  HTTPS polling
GPU machine: worker ─▶ Ollama (e.g. qwen3.8, 27B)
```

- `server/`: FastAPI app and the Anki sync server, in one image.
- `worker/`: a small standard-library script on the GPU machine. It relays LLM requests prepared by the server to Ollama,
  and only when the GPU is free. It opens no port.
- The GPU machine may be off most of the time: jobs wait in the queue.

Requirements: a server with Docker (~150 MB of RAM), a GPU machine able to run the model (developed with a 24 GB AMD card),
and Anki: either clients using the self-hosted sync server (Anki Desktop, AnkiDroid, AnkiMobile), or any Anki
importing the `.apkg` files the app produces, without a sync server.

## Documentation

- [`docs/design.md`](docs/design.md): design, decisions and measurements;
- [`docs/technical/`](docs/technical/README.md): technical documentation, module by module (an Obsidian vault);
- [`docs/deployment.md`](docs/deployment.md): installing the server, the reverse proxy, Anki and the worker;
- [`docs/restore.md`](docs/restore.md): backups and restoring;
- [`worker/README.md`](worker/README.md): the worker;
- [`.env.example`](.env.example): every setting.

## Development (server)

```sh
cd server
python3 -m venv .venv
.venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
.venv/bin/uvicorn app.main:create_app --factory --reload
curl localhost:8000/health
```

Without configuration, data goes to `server/data/` (ignored by Git).

### UI

The UI is a PWA served on `/` after login: documents, PDF upload, generation, card-by-card review
(keyboard: `G`/`→` keep, `M` edit, `R`/`←` reject, `U` undo), the worker and Anki status, and a settings page
(GPU check, generation, documents, queue, sessions; secrets and paths stay in `.env`). Its tests drive a real browser:

```sh
cd server
.venv/bin/python -m playwright install chromium    # once
.venv/bin/pytest tests/test_ui.py
```

### UI password

The web UI stays closed until a password is configured:

```sh
cd server
.venv/bin/python -m app.cli hash-password      # prints APP_PASSWORD_HASH=...
APP_PASSWORD_HASH='scrypt$...' WORKER_TOKEN=dev-secret SESSION_COOKIE_SECURE=false \
  .venv/bin/uvicorn app.main:create_app --factory
# http://localhost:8000/login
.venv/bin/python -m app.cli revoke-sessions    # logs out every session
```

### Enqueue a job by hand

```sh
cd server
.venv/bin/python -m app.cli enqueue --model qwen3.8:latest --request examples/generate_demo.json
.venv/bin/python -m app.cli jobs
.venv/bin/python -m app.cli show 1
```

### Local Anki sync server

For development, with a **test** collection (not your real one):

```sh
cd server
SYNC_USER1=dev:dev-sync-password SYNC_BASE=data/sync SYNC_HOST=127.0.0.1 SYNC_PORT=8080 \
  .venv/bin/python -m anki.syncserver
```

In a test profile of Anki Desktop, set the sync server to `http://127.0.0.1:8080/`, log in with `dev` / `dev-sync-password`,
then do **a full upload**: the app refuses an empty server and never uploads. Then:

```sh
export ANKI_SYNC_ENDPOINT=http://127.0.0.1:8080/ ANKI_SYNC_USERNAME=dev ANKI_SYNC_PASSWORD=dev-sync-password
.venv/bin/python -m app.cli anki-sync     # downloads the app's copy
.venv/bin/python -m app.cli anki-info     # decks and note types
.venv/bin/python -m app.cli anki-reset    # deletes the copy and downloads it again
```

To check insertion with a real Anki Desktop **on a test profile** linked to this local server: upload a PDF in the UI,
generate, review, then "Envoyer vers Anki". After an Anki Desktop sync, the cards are in the profile's deck, with lists
as bullets and `src::…` tags. A second send creates no duplicate.

### Calibrate the chunking of a PDF

Without a server: shows removed lines (headers, footers), skipped pages (tables of contents), detected headings and each chunk.

```sh
cd server
.venv/bin/python -m app.cli extract my-course.pdf --target-tokens 1500
# your own regression checks can live in eval/local/test_*.py (never versioned):
.venv/bin/pytest -c pyproject.toml --rootdir . -m eval ../eval/local
```

### Generate cards

Generation profiles are in `profiles/*.yaml` (deck, language, learning goal, strategy…).
To tune a prompt without queue or worker, calling Ollama directly:

```sh
cd server
.venv/bin/python -m app.cli generate-preview my-course.pdf --profile general-fr --chunk 2 --strategy single two_pass
```

To compare strategies blind on the PDFs of `eval/local/`:

```sh
.venv/bin/python -m app.cli eval-run --chunks 4          # writes eval/local/runs/<date>/review.html
# open review.html, rate the cards, click "Exporter les notes"
.venv/bin/python -m app.cli eval-score ../eval/local/runs/<date> ~/Downloads/notes-<date>.json
```

### End-to-end test

On a machine with Ollama running and the model present:

```sh
cd server
.venv/bin/pytest -m e2e -s
```

The test starts a real server (temporary database) and the real worker, with its GPU check, then:
1. processes a demo "generate" job and checks that the answer follows the card schema;
2. kills the worker mid-generation, checks that the lease expires, restarts the worker and checks that the job succeeds on the second attempt.

It is skipped (with the reason) if Ollama, the model or a free GPU is missing. Allow about 2 min.
A third scenario runs the full path: PDF → chunking → two-pass generation → drafts.
The usual `pytest` runs neither these tests nor those against Ollama (`pytest -m ollama`).

### Container image

```sh
deploy/lock.sh                                     # after a dependency change: regenerates deploy/requirements.lock
docker build -f server/Dockerfile --target test -t cardfactory:test . && docker run --rm cardfactory:test
docker compose build && docker compose up -d       # see docs/deployment.md
```

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Security issues: [`SECURITY.md`](SECURITY.md).

## License

Copyright (C) 2026 ElTinoo

Distributed under the [GNU AGPL-3.0](LICENSE), the same license as Anki, whose library this project uses.
