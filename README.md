# CardFactory

[![CI](https://github.com/ElTinoo/CardFactory/actions/workflows/ci.yml/badge.svg)](https://github.com/ElTinoo/CardFactory/actions/workflows/ci.yml)

Self-hosted tool that turns your documents (PDF, scans, photos) into Anki cards with a **local** LLM.
You review every card before it enters Anki.

![Reviewing a card next to its source passage](docs/images/review.png)

- **Local first**: no document, prompt or card leaves your machines.
- **Quality over speed**: the model first selects the facts worth learning, then writes the cards. Every card is
  validated, and its source quote is checked against the document.
- **Scans and figures too**: a vision model reads scanned pages and describes the diagrams you point at; you check the
  text before it is used.
- **Hidden labels**: draw a frame around a diagram, the model proposes a mask over each label, you adjust them, and each
  one becomes an Image Occlusion card in Anki.
- **Your highlights count**: what you highlighted in the PDF, or with a marker on a photographed page, is never dropped by
  the selection.
- **Possible duplicates are flagged** during the review, against your other cards and your Anki collection.
- **You stay in control**: card-by-card review with keyboard shortcuts or swipes, on a computer or a phone.
- **Safe with your collection**: your note types are never created or modified, a full upload is never done, and sending
  or importing the same cards again creates no duplicate.

| | |
|---|---|
| ![Documents and their stage](docs/images/documents.png) | ![Describing a figure of a page](docs/images/figure.png) |
| Each document, its stage and the next action | Describing a figure before the generation |

**Status**: usable, single user, still evolving. **The interface is in French only for now**; cards can be generated in
French, in English or in the language of the document. See the [roadmap](docs/design.md#12-roadmap).

## How it works

```
documents ─▶ server (text extraction, prompts, job queue, review) ─▶ Anki (sync server or .apkg file)
                ▲  HTTPS polling
GPU machine: worker ─▶ Ollama (e.g. qwen3.8, 27B)
```

- **`server/`**: a FastAPI app, and an optional Anki sync server, in one image.
- **`worker/`**: a small standard-library script on the GPU machine. It relays the requests prepared by the server to
  Ollama, only when the GPU is free. It opens no port.
- Both can run on the same machine. The GPU machine may also be off most of the time: jobs wait in the queue.

## What you need

- A machine with Docker or Podman for the server (about 150 MB of RAM and 1 GB of disk).
- A GPU able to run a good vision model with [Ollama](https://ollama.com). Developed with a 24 GB AMD card and
  `qwen3.8:latest`; NVIDIA cards are supported but have had less testing.
- Anki 2.1.50 or later. Either import the `.apkg` files the app produces and keep AnkiWeb, or sync your devices with the
  included server.

## Try it on one machine

This starts the app without the sync server. The complete guide is [`docs/deployment.md`](docs/deployment.md).

```sh
git clone https://github.com/ElTinoo/CardFactory.git && cd CardFactory
cp .env.example .env && chmod 600 .env
mkdir -p data/{app,files,tmp,sync,backups}
# Podman only: cp deploy/compose.podman.example.yml compose.override.yml   (and podman-compose instead of docker compose)
docker compose build
docker compose run --rm --no-deps app python -m app.cli hash-password
```

In `.env`, replace the `APP_PASSWORD_HASH` line by the one just printed, set `WORKER_TOKEN` to a long random value, and
`APP_UID` / `APP_GID` to yours (`id -u`, `id -g`). Then:

```sh
docker compose up -d --no-deps app       # http://localhost:8000
```

Then the worker, on the same machine, with Ollama running:

```sh
ollama pull qwen3.8:latest
python3 -m venv worker/.venv && worker/.venv/bin/pip install ./worker
CARDFACTORY_URL=http://localhost:8000 WORKER_TOKEN=the-same-value worker/.venv/bin/cardfactory-worker
```

Drop a PDF in the app, launch the generation, review, and click "Télécharger pour Anki (.apkg)".

## Documentation

- [`docs/deployment.md`](docs/deployment.md): installing the server, the reverse proxy, Anki and the worker;
- [`docs/restore.md`](docs/restore.md): backups and restoring;
- [`worker/README.md`](worker/README.md): the worker;
- [`.env.example`](.env.example): the settings;
- [`docs/development.md`](docs/development.md): running from source, the command-line tools, the tests;
- [`docs/design.md`](docs/design.md): design, decisions and measurements;
- [`docs/technical/`](docs/technical/README.md): technical documentation, module by module (an Obsidian vault).

## Contributing

See [`CONTRIBUTING.md`](CONTRIBUTING.md). Security issues: [`SECURITY.md`](SECURITY.md).

## License

Copyright (C) 2026 ElTinoo

Distributed under the [GNU AGPL-3.0](LICENSE), the same license as Anki, whose library this project uses.
