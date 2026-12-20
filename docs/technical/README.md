---
title: CardFactory technical documentation
tags: [index]
updated: 2026-12-20
---

# CardFactory technical documentation

How the code works, module by module. This folder is an [Obsidian](https://obsidian.md) vault
(open `docs/technical/` as a vault) and reads just as well on GitHub: links are plain relative Markdown links,
diagrams are Mermaid.

The *why* behind the choices lives in [`../design.md`](../design.md); this vault describes the *how*,
and points to the source files. Keep it up to date with the code: see [Maintaining these docs](maintaining.md).

## Overview
- [Architecture](overview/architecture.md): components, processes, threads, data flow
- [Life cycles](overview/lifecycles.md): document, job and card state machines
- [Glossary](overview/glossary.md)

## Server (`server/app/`)
| Page | Covers |
|---|---|
| [Configuration](server/configuration.md) | `Settings`, every environment variable |
| [Database](server/database.md) | schema, migrations, connections, transactions |
| [HTTP API](server/http-api.md) | every route, guards, error codes |
| [Authentication](server/auth.md) | password hash, sessions, throttling, CSRF, CSP |
| [Job queue](server/job-queue.md) | enqueue, lease, complete, fail, result hooks |
| [Journal of the tasks](server/journal.md) | what happened to each job, attempt by attempt |
| [LLM requests](server/llm-requests.md) | neutral `LLMRequest`, Ollama adapter |
| [Extraction and chunking](server/extraction.md) | upload, child process, PDF rules |
| [Highlighted passages](server/highlights.md) | what the learner highlighted is never dropped by the selection |
| [Lessons](server/lessons.md) | the corrections and rejections the user chose to show to the model, per profile |
| [Export and import](server/transfer.md) | a profile or a document as a file, with everything done on it, to share or keep |
| [Figures with hidden labels](server/occlusion.md) | Image Occlusion: masks proposed by the model, corrected, sent to Anki |
| [Changing the text after the generation](server/changes.md) | which cards stay, which chunks are generated |
| [Independent parts](server/parts.md) | strict parts, the lock per part, generating a part, the state of a part |
| [Cards on the page](server/placement.md) | each card shown on the passage it comes from |
| [Similar cards](server/similar.md) | possible duplicates flagged during the review |
| [Reading pages](server/reading.md) | photos and scans read by the vision model, validated texts |
| [Profiles](server/profiles.md) | YAML profiles, note type resolution |
| [Generation](server/generation.md) | strategies, base prompt files, schemas, validation |
| [Review](server/review.md) | review actions, document status |
| [Anki bridge](server/anki-bridge.md) | collection copy, lock, sync rules and pitfalls |
| [Anki export](server/anki-export.md) | GUIDs, sending cards, sync hooks |
| [Anki package](server/anki-package.md) | `.apkg` files, without a sync server |
| [Web UI](server/web-ui.md) | the PWA: views, API client, service worker |
| [Operations](server/operations.md) | backup, selfcheck, purge, logging |
| [Settings page](server/settings.md) | runtime settings: UI overrides of the environment |
| [CLI](server/cli.md) | `python -m app.cli` commands |
| [Laboratory](server/laboratory.md) | drafts, test sets, blind A/B trials, scores, adoption |
| [Evaluation](server/evaluation.md) | blind comparison of strategies (command line) |

## Worker (`worker/cardfactory_worker/`)
- [Worker](worker/worker.md): loop, server API, engine relay, configuration
- [GPU check](worker/gpu-check.md): `rocm-smi` rules

## Around the code
- [Testing](testing.md): suites, markers, fixtures, fakes
- [Image and Compose](deployment/image-and-compose.md): Dockerfile, lock file, services
