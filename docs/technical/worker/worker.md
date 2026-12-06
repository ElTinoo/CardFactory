---
title: Worker
tags: [worker]
sources: [worker/cardfactory_worker/main.py, worker/cardfactory_worker/config.py, worker/cardfactory_worker/server_api.py, worker/cardfactory_worker/engine.py, worker/cardfactory_worker/http.py, worker/systemd/cardfactory-worker.service]
updated: 2026-12-06
---

# Worker

A **dumb relay** on the GPU machine: no prompt, no Anki logic, Python standard library only. It polls the
server, checks the GPU, relays the prepared request to the local engine and reports the raw answer.
Install: [`worker/README.md`](../../../worker/README.md).

## Modules
| Module | Role |
|---|---|
| `config.py` | `Config.from_env()`; `ConfigError` on missing or invalid values |
| `http.py` | `request_json(method, url, body, headers, timeout, ssl_context)` over `urllib` → `Response(status, body)`; `TransportError` on network failures |
| `server_api.py` | `ServerAPI`: `heartbeat`, `lease`, `result`, `fail` with `Authorization: Bearer`; `ServerError` on HTTP errors |
| `engine.py` | `Engine`: `models()` (`GET /api/tags`), `loaded_vram_bytes()` and `loaded_models()` (`GET /api/ps`; a model being loaded is not listed yet), `relay(request)` restricted to `ALLOWED` |
| `gpu.py` | [GPU check](gpu-check.md) |
| `main.py` | `Worker` loop, `build(config)`, `main()` (signals) |

## Loop — `Worker.run_once()`
1. Ask the engine for its models and loaded VRAM; unreachable → heartbeat `gpu_free=false, models=[]`, wait.
2. GPU check (or "contrôle GPU désactivé" when `GPU_CHECK=off`); only **changes** of availability are logged.
3. Heartbeat (version, `gpu_free`, models, and the GPU state: vendor, card, reason when busy).
4. GPU busy, no model, or stopping → wait `POLL_INTERVAL`. **Right after a job** the engine itself keeps the GPU
   busy for a few seconds: a busy GPU is then re-checked every `QUICK_CHECK_DELAY` (5 s), at most `QUICK_CHECKS` (6)
   times, instead of losing a whole poll interval between two jobs.
5. `lease(models)` (`max=LEASE_MAX`, `kinds=LEASE_KINDS`); nothing → wait; else process each job and poll again at once.

`run()` repeats; server unreachable (`TransportError`, `ServerError`) → back-off doubling from `POLL_INTERVAL` up to
`MAX_BACKOFF` (300 s).

## Several servers, by priority
`CARDFACTORY_URL_2`/`WORKER_TOKEN_2` … `_9` add servers after the first (`Config.servers`, one `ServerAPI` each). Each
round, every reachable server gets the heartbeat; then `lease` is asked **in order**: the first server with work gets
the GPU, the next ones only when those before have nothing. A job under way is never interrupted; results and
`/activity` go to the job's own server (`process(job, api)`). Every `BUSY_EVERY` pulses (30 s), the other servers get
a heartbeat `gpu_free=false`, reason "au travail pour un autre serveur", so their UI shows the worker waiting, not
gone. Only the **first** server's settings apply (`_apply`). With several servers, an unreachable one is skipped for a
back-off of its own (`_guard`: doubling from `POLL_INTERVAL` to `MAX_BACKOFF`, logged once, then "reachable again"),
and the others carry on; with one, errors go up to `run()` as before. The servers do not know of each other. SIGTERM/SIGINT set a stop event: the current job finishes, remaining leases expire.

## One job — `process(job)`
While the engine works, a thread (`_pulse`) posts `/activity` every `PULSE_INTERVAL` (5 s): `loading` while the job's
model is not in `loaded_models()`, then `running`. The server knows the worker is alive during a long job, and the UI
shows "chargement du modèle" (a 27B model takes about a minute to load). An error there is only logged at debug level.

| Engine outcome | Report |
|---|---|
| endpoint not in `ALLOWED` (`RequestRejected`) | `fail`, not retryable |
| network error / timeout | `fail`, retryable |
| 2xx with a JSON object | `result` (raw body) |
| 4xx | `fail`, not retryable (invalid request, unknown model) |
| 5xx or non-JSON | `fail`, retryable |

`_report` retries after `REPORT_DELAYS` (5, 15, 30, 60, 120 s) since a result may have cost minutes of GPU;
a 4xx from the server (e.g. unknown job) stops retrying. `accepted: false` (late result) is only logged.

`ALLOWED` = `POST /api/chat`, `/api/generate`, `/api/embed`: the server can never make the worker pull or delete models.

## Configuration
| Variable | Default | |
|---|---|---|
| `CARDFACTORY_URL` | required | server base URL |
| `WORKER_TOKEN` | required | same as the server's |
| `CARDFACTORY_URL_2` … `_9`, `WORKER_TOKEN_2` … `_9` | none | more servers, served when the ones before have nothing to do (each URL with its token) |
| `WORKER_ID` | host name | shown in the UI |
| `ENGINE_URL` | `http://127.0.0.1:11434` | |
| `ENGINE_TIMEOUT` | 900 | seconds per relayed request |
| `SERVER_TIMEOUT` | 30 | seconds per server call |
| `POLL_INTERVAL` | 30 | seconds between polls when idle |
| `LEASE_MAX` | 1 | jobs per lease (≥ 1) |
| `LEASE_KINDS` | `generate,ocr,embed` | |
| `GPU_CHECK` | `auto` | `auto` (installed tool), `amd`, `nvidia`, `off`; `on` is read as `auto` |
| `GPU_CARD` | largest VRAM | `card0` (AMD) or `0` (NVIDIA index) |
| `MIN_FREE_VRAM_MB` | 20000 | |
| `MAX_GPU_USE` | 30 | % |
| `CA_BUNDLE` | none | CA file for an internal certificate authority |

## Settings from the server
The settings page can set `gpu_check`, `gpu_card`, `min_free_vram_mb`, `max_gpu_use` and `poll_interval`
(`config.REMOTE`). Each heartbeat answer carries them (`{"ok": true, "config": {…}}`); the worker computes
`base_config.with_remote(config)` — from its **environment** configuration each time, so a setting removed on the
server goes back to the local value — and logs what changed. A setting present in the worker's own environment
(`worker.env`) is **pinned** (`Config.pinned`) and wins over the server. Invalid values are ignored. The heartbeat
reports `config: {pinned, effective}`, shown on the settings page. The GPU check reads the settings in force at each
round (`build`: `worker.config`), and resolves the vendor once per `GPU_CHECK` value.

## Logs
Job ids, attempts, durations, errors and GPU state changes. Never the token, prompts or answers.
The example unit `worker/systemd/cardfactory-worker.service` runs it as a systemd **user** service with
`EnvironmentFile=%h/.config/cardfactory/worker.env` (mode 600), `Restart=on-failure`, `NoNewPrivileges=yes`.
