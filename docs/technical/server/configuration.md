---
title: Configuration
tags: [server, config]
sources: [server/app/config.py, .env.example]
updated: 2026-12-02
---

# Configuration

`app.config.Settings` (pydantic-settings) reads environment variables; names are the field names in upper case.
`get_settings()` caches one instance; tests build their own `Settings(...)` and pass it to `create_app(settings)`.
Unknown variables are ignored (`extra="ignore"`). Secrets are `SecretStr`: they never appear in a `repr` or a log;
read them through `worker_token_value()`, `password_hash_value()`, `anki_sync_password_value()`.

Some settings can also be changed from the UI: see [Settings page](settings.md) (the environment then only gives
their default).

Defaults target development (`./data` relative to the working directory, i.e. `server/data/`).
The container values are in [`.env.example`](../../../.env.example).

## Paths
| Variable | Default | Use |
|---|---|---|
| `APP_DB_PATH` | `data/app/app.db` | [app database](database.md) |
| `APP_COLLECTION_DIR` | `data/app/collection` | [collection copy](anki-bridge.md) (`collection.anki2`) |
| `FILES_DIR` | `data/files` | uploaded PDFs, `<sha256>.pdf`; uploads in progress in `.incoming/` |
| `SYNC_BASE` | `data/sync` | read by `backup` and `selfcheck --role sync` (the `sync` service has its own `SYNC_BASE`) |
| `PROMPTS_DIR` | `<repo>/prompts` | base prompt versions ([Generation](generation.md)); in Compose, the host folder `CARDFACTORY_PROMPTS` |
| `PROFILES_DIR` | `<repo>/profiles` | [profiles](profiles.md) loaded at startup |
| `APP_DB_JOURNAL_MODE` | `WAL` | `WAL` or `DELETE` (use `DELETE` on network or virtualized filesystems) |

## Secrets and access
| Variable | Default | Use |
|---|---|---|
| `WORKER_TOKEN` | none | Bearer token of the [worker API](http-api.md#worker-api); unset → 503 |
| `APP_PASSWORD_HASH` | none | `scrypt$n$r$p$salt$hash` from `app.cli hash-password`; validated at startup; unset → UI and API 503 |
| `SESSION_IDLE_HOURS` | 24 | [session](auth.md) idle timeout |
| `SESSION_MAX_DAYS` | 7 | session absolute lifetime |
| `SESSION_COOKIE_SECURE` | true | `false` only for plain-http tests |
| `LOG_LEVEL` | INFO | level of the `cardfactory` logger |

## Anki
| Variable | Default | Use |
|---|---|---|
| `ANKI_SYNC_ENDPOINT` | none | sync server URL; a trailing `/` is added |
| `ANKI_SYNC_USERNAME`, `ANKI_SYNC_PASSWORD` | none | the account of `SYNC_USER1` on the sync server |
| `ANKI_SYNC_ON_STARTUP` | true | background sync when the app starts |

The bridge is "configured" only when all three of endpoint, user name and password are set.

## Documents
| Variable | Default | Use |
|---|---|---|
| `MAX_UPLOAD_MB` | 100 | upload size limit (413 beyond) |
| `MAX_PAGES` | 500 | page limit, checked by the extraction |
| `CHUNK_TARGET_TOKENS` | 1500 | default chunk size (200–100 000); per document via `reextract` |
| `EXTRACT_MAX_MEMORY_MB` | 1024 | `RLIMIT_AS` of the extraction child (0 = none); 300 in `.env.example` |
| `EXTRACT_TIMEOUT` | 300 | seconds before the child is killed |
| `PURGE_AFTER_DAYS` | 30 | original PDFs deleted this long after their cards reached Anki |
| `EXTRACTOR_ENABLED` | true | the background extraction thread (off in some tests) |
| `MAINTENANCE_ENABLED` | true | the hourly purge thread (off in tests) |

## Generation and queue
| Variable | Default | Use |
|---|---|---|
| `GENERATION_MODEL` | `qwen3.8:latest` | model name put in every generation job |
| `GENERATION_MAX_CTX` | 32768 | upper bound of the computed `num_ctx` (≥ 4096) |
| `GENERATION_MAX_TOKENS` | 4096 | output budget of passes without thinking (`cards`) |
| `GENERATION_THINK_MAX_TOKENS` | 8192 | output budget with thinking (`single`, `facts`); reasoning counts |
| `SIMILAR_CARDS` | `on` | flag the cards close to another one ([Similar cards](similar.md)) |
| `SIMILAR_THRESHOLD` | 92 | % of similarity from which a card is flagged (50–100) |
| `EMBEDDING_MODEL` | `qwen3-embedding:4b` | must be installed on the worker's machine; without it, nothing is flagged |
| `DEFAULT_PROFILE` | none | profile preselected in the UI; unset: the first one, `exemple-*` excepted |
| `WORKER_GPU_CHECK`, `WORKER_GPU_CARD`, `WORKER_MIN_FREE_VRAM_MB`, `WORKER_MAX_GPU_USE`, `WORKER_POLL_INTERVAL` | none | worker settings sent with each heartbeat answer; a value pinned in the worker's `worker.env` wins |
| `WORKER_ENGINE` | `ollama` | engine the leased requests are translated for |
| `LEASE_SECONDS` | 600 | lease duration |
| `MAX_ATTEMPTS` | 3 | attempts before `failed` |
| `OLLAMA_URL` | `http://127.0.0.1:11434` | **development tools only** (`generate-preview`, `eval-run`) |

## Compose-level variables
Read by `docker-compose.yml`, not by the app: `CARDFACTORY_DATA`, `APP_UID`, `APP_GID`, `CARDFACTORY_IMAGE_TAG`,
`APP_BIND`, `APP_PORT`, `SYNC_BIND`, `SYNC_PORT_PUBLISHED`, `GIT_REVISION`, and `SYNC_USER1` (read by the `sync`
service). See [Image and Compose](../deployment/image-and-compose.md).

Worker variables: see [Worker](../worker/worker.md#configuration).
