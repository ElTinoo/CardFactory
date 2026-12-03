---
title: Profiles
tags: [server, generation, profiles]
sources: [server/app/profiles.py, profiles/]
updated: 2026-12-03
---

# Profiles

A profile describes **what to learn and how to write it**. Files `PROFILES_DIR/*.yaml` (or `.yml`).

## Loading
`load_profiles(conn, dir)` runs at every startup: each file is parsed (`yaml.safe_load`) and validated as
`ProfileSpec`; valid ones are upserted by `name` into `profiles` (`settings_json` holds the full spec); an invalid
file is logged (`profile ignored: …`) and skipped. Profiles are never deleted from the database (a removed file
leaves its row, since documents reference it).

## Editing in the UI
Profiles have an **origin** (migration 0011): `file` (from `profiles/*.yaml`, reloaded at each startup) or `ui`.
Creating a profile in the UI, or **modifying any profile there, makes it `ui`**: `load_profiles` then skips its YAML
file (logged), so a restart never overwrites UI edits. `create`, `update` (unique name), `free_name` (`<name>-copie`,
`-copie-2`…), `usage` (documents using it), `delete` (refused while a document uses it: its cards' history points to it).
API: `GET/POST /api/profiles`, `GET/PUT/DELETE /api/profiles/{id}`, `POST /api/profiles/{id}/duplicate`; bodies
validated by `ProfileSpec` (422 with the failing field). UI: `#/profiles` (cards with origin, default, usage;
modify, duplicate, delete) and `#/profiles/<id|new>` (a form: identity and deck with the collection's decks
suggested, goal and instructions, note types from the collection, source field, tags, strategy, thresholds,
temperature, and an examples editor whose fields follow the chosen note type).

## `ProfileSpec` (pydantic, `extra="forbid"`)
| Field | Default | Meaning |
|---|---|---|
| `name` | required | `^[a-z0-9][a-z0-9_-]{0,63}$` |
| `description` | "" | shown in the UI |
| `deck` | required | Anki deck (created if missing; `::` for sub-decks; `{document}` = the document's name, see `deck_path`); only proposed, each document can have another |
| `language` | `source` | card language: `fr`, `en`, or `source` (the document's) |
| `goal` | required (≥ 10 chars) | who learns and what for: **the selection criterion** given to the LLM |
| `strategy` | `two_pass` | `single` or `two_pass` ([Generation](generation.md)) |
| `note_types` | `[Basic, Cloze]` | note types the LLM may use |
| `source_field` | none | a field the **app** fills ("title — p. a–b") when the note type has it; removed from the LLM schema |
| `tags` | [] | added to every card, plus `src::<document slug>` |
| `min_importance` | 3 | cards/facts below are dropped |
| `max_cards_per_chunk` | 25 | cap per chunk (1–60) |
| `temperature` | 0.3 | for `single` and `cards` (the `facts` pass uses 0.2) |
| `instructions` | "" | extra instructions appended to the system prompt |
| `prompt_version` | none | version of the base prompt (`prompts/<version>/`); none: the current one |
| `examples` | [] | `{note_type, fields, importance}`; must not come from evaluated documents |

## Note type resolution
`resolve_note_types(spec, available)` maps each name to a `NoteType` of the [collection copy](anki-bridge.md):
1. exact name wins;
2. else `Basic` / `Cloze` are **stock aliases** (`STOCK_ALIASES`): the unique note type whose `originalStockKind`
   is 1 / 5 — so "Basique" and "Texte à trous" in a French Anki. Several candidates → error asking for the exact name;
3. Image Occlusion (stock kind 6) is refused: such notes come from a [figure](occlusion.md), not from a profile;
4. `source_field` is removed from the fields given to the LLM; a type left with no field is refused.

Errors are `ProfileError` with a UI-ready (French) message; generation turns them into 409.
Profile examples written with `Front`/`Back` are mapped in order onto the real field names
(`generation._example_fields`).

`DEFAULT_NOTE_TYPES` (Basic `Front`/`Back`, Cloze `Text`/`Back Extra`) is used only by offline tools
(`generate-preview`, `eval-run`) when there is no local collection copy.

## Shipped profiles
- `general-fr`: cards in French whatever the document's language.
- `general-source`: cards in the document's language.
- `exemple-dcs-en`: a domain example (flight procedures in a simulator), used for the evaluations.

`slug(text)`: tag-safe slug (Anki tags have no spaces), ≤ 80 chars.
