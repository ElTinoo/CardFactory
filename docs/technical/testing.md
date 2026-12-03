---
title: Testing
tags: [tests]
sources: [server/tests/, worker/tests/, server/pyproject.toml, worker/pyproject.toml, .github/workflows/ci.yml]
updated: 2026-12-03
---

# Testing

`pytest` in `server/` and in `worker/`. Write tests with the code; a bug fix comes with a test that fails without it.

## Markers (server)
| Marker | Default run | Needs |
|---|---|---|
| none | yes | nothing (fast, ~40 s) |
| `ui` | yes, skipped without Chromium | `python -m playwright install chromium` |
| `ollama` | no (`-m ollama`) | local Ollama with the model |
| `e2e` | no (`-m e2e`) | Ollama, the model, a free GPU, `rocm-smi`; ~2 min |
| `eval` | skipped without files | your PDFs and tests in `eval/local/` |

`pyproject.toml` sets `addopts = "-m 'not e2e and not ollama'"`. The image's test stage runs
`-m 'not e2e and not ollama and not ui and not eval'`.

## Fixtures and helpers (`server/tests/`)
| Name | Gives |
|---|---|
| `settings` (`conftest.py`) | `Settings` on `tmp_path`, `WORKER_TOKEN=test-token`, a cheap password hash (`PASSWORD`), insecure cookies, extractor and maintenance threads **off** |
| `clock` | `FakeClock` (`advance(seconds)`), installed as `app.state.clock` |
| `db` | a migrated connection |
| `client` | `TestClient` on `create_app(settings)` (worker API: `AUTH` headers) |
| `auth_client` (`test_documents_api.py`) | a logged-in client |
| `pdf_factory.py` | builds PDFs page by page (`PageSpec`, `build`, `with_footer`) for the chunking rules |
| `gen_helpers.py` | `spec(**overrides)` profile, `raw(content, done_reason)` fake Ollama answer, `basic`, `cloze`, `fact` items |
| `anki_server.py` | a **real** `anki.syncserver` on a free port (`SyncServer`) and a "desktop" client that uploads a collection |
| `test_generation_api.py` | `app_client`, `chunked_doc`, `profile_id`, `run_worker(client, answer_fn)` — a fake worker leasing and answering jobs |

Tests drive the extractor by hand (`app.state.extractor.process_next()`), and time with `clock.advance`.

## What is covered where
| File | Area |
|---|---|
| `test_queue.py`, `test_worker_api.py` | lease, expiry, attempts, late results, hooks rollback, token |
| `test_auth.py` | password, sessions, throttling, CSRF, **every route requires a session**, public list not stale |
| `test_pdf.py`, `test_extractor.py`, `test_documents_api.py` | chunking rules, child process limits, upload |
| `test_generation.py`, `test_generation_api.py`, `test_ollama_live.py` | schemas, prompts, `num_ctx`, validation, flows, real model |
| `test_review_api.py` | actions, edits, bulk, overview |
| `test_anki_bridge.py`, `test_anki_export.py` | real sync server: download only, empty server refused, millisecond and same-second pitfalls, GUIDs, re-adding, **guard rail scanning `app/` for forbidden Anki calls** |
| `test_changes.py` | text changed after the generation: no card lost, only the changed chunks generated |
| `test_ops.py` | backup content and integrity, during writes, rotation, locked collection fails fast, selfcheck, purge |
| `test_ui.py` | Playwright: login, upload, generation, keyboard review, edit, bulk, status, send to Anki, XSS card |
| `test_migrations.py`, `test_health.py`, `test_cli.py`, `test_llm.py`, `test_evaluation.py` | the rest |
| `e2e/test_local.py` | real server + real worker + real Ollama: nominal, worker killed mid-job, PDF → drafts |

## Worker
`worker/tests/`: `test_config.py`, `test_http.py`, `test_gpu.py` (real `rocm-smi` captures), `test_loop.py`
(`FakeServer`, `FakeEngine`, `NoWaitEvent` so retry delays cost nothing).

## Continuous integration — `.github/workflows/ci.yml`
On every push and pull request, read-only permissions, actions pinned by commit SHA:
| Job | Runs |
|---|---|
| `server` (Python 3.12, 3.14) | `pip install -e '.[dev]'`, Chromium for Playwright, `deploy/check_lock.py`, `pytest` (default markers: UI and the real sync server included) |
| `worker` (Python 3.12, 3.14) | `pytest` |
| `image` | builds the `test` stage and runs the suite inside (Python 3.13), builds `runtime`, starts it read-only as UID 10001 and waits for `/health` |

Not in CI: `e2e`, `ollama` (need Ollama and a GPU) and `eval` (private documents). Run them locally when touching
the worker, the engine adapters, generation or chunking.

Updating a pinned action: look up the commit of the new tag (`git ls-remote --tags https://github.com/actions/checkout`)
and replace the SHA and its `# vX.Y.Z` comment.

## In the image
```sh
docker build -f server/Dockerfile --target test -t cardfactory:test . && docker run --rm cardfactory:test
```
