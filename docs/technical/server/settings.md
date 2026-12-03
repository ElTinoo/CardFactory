---
title: Settings page (runtime settings)
tags: [server, config, ui]
sources: [server/app/runtime_settings.py, server/app/api/settings.py, server/app/main.py, server/app/db/migrations/0009_settings.sql]
updated: 2026-12-03
---

# Settings page (runtime settings)

The environment (`.env`) gives the **defaults**; the settings page stores **overrides** in the database (table
`settings`, migration 0009). Only a whitelist can change: never secrets, paths, the journal mode or the Anki account.

## `app/runtime_settings.py`
| Name | Does |
|---|---|
| `EDITABLE` | key (a `Settings` field) → `Spec(section, label, help, choices, unit)`; the whitelist |
| `validate(key, value)` | the field's own type and constraints (`TypeAdapter` of its annotation and metadata); `""` → `None` for optional text settings; `SettingError` with a French message |
| `load(conn)` | stored overrides, each re-validated (a key no longer editable or a value no longer valid is ignored) |
| `save(conn, changes, now)` | validates **all** changes first; `None` deletes the override (back to the default) |
| `effective(base, overrides)` | `base.model_copy(update=overrides)`: the configuration in force |
| `describe(base, overrides, env)` | for the page: value, default, origin (`default`, `env`, `ui`), bounds, unit, choices |
| `worker_config(settings)` | `worker_*` settings that are set, without the prefix (sent to the worker) |

## Applying at once — `main.apply_settings(app, overrides)`
`app.state.base_settings` is the environment; `app.state.settings` the configuration in force, read by every request
(`get_app_settings`), the session middleware and `/`. `apply_settings` also hands it to the components that keep a
reference: `extractor`, `maintenance`, `anki` (the bridge; its `settings.purge_after_days` is read by the export
hooks). Called at startup (lifespan, after the migrations) and after each `PUT`.

`purge_after_days` applies to documents entering Anki afterwards (`purge_after` is computed then).

## API
| Method | Path | |
|---|---|---|
| GET | `/api/settings` | `{settings: [describe…], worker: {id, pinned, effective} | null, info}` |
| PUT | `/api/settings` | `{key: value, key2: null}` in one transaction; 422 and nothing saved if any change is invalid or not editable; answers like GET |

`info` is read-only: data paths, journal mode, Anki endpoint and user name, **presence** of the secrets (`true`/`false`,
never the values), engine, versions.

## The page (`#/settings`)
A menu of sections (`#/settings/<section>`), one shown at a time, each split in subsections (`Spec.group`); the order of
`EDITABLE` is the order of the page. Built from `GET /api/settings` (input type, bounds, choices, unit). "Enregistrer" shows
up once a value changes and sends the changed values of that section; values typed and not saved are kept from one section
to another (`settingsDraft`). An emptied field goes back to the default; "Rétablir" removes one override.
A setting shows its origin when it is not the default, its default when changed here, and for worker settings whether the worker's machine
pins it. The "Serveur" section shows the server configuration, read-only. `default_profile` marks one profile `default` in
`GET /api/profiles`, preselected on the document page and in the Laboratory. Unset: the
first profile that is not a domain example (`exemple-*`), whose learning goal would select nothing in another subject.

## Editable settings
| Section | Keys |
|---|---|
| Worker et GPU | `worker_gpu_check`, `worker_gpu_card`, `worker_min_free_vram_mb`, `worker_max_gpu_use`, `worker_poll_interval` (default `None`: the worker's own value); job queue: `lease_seconds`, `max_attempts` |
| Génération | `generation_model`, `generation_max_ctx`, `generation_max_tokens`, `generation_think_max_tokens`, `default_profile` |
| Cartes proches | `similar_cards` (on/off), `similar_threshold`, `embedding_model` |
| Documents | `max_upload_mb`, `max_pages`, `chunk_target_tokens`, `purge_after_days`, `extract_max_memory_mb`, `extract_timeout` |
| Connexion | `session_idle_hours`, `session_max_days` |

Adding one: a `Settings` field with its constraints, an `EDITABLE` entry, and make sure the code reads it from the
configuration in force (not from a copy taken at startup); document it here and in [Configuration](configuration.md).
