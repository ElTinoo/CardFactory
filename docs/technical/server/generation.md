---
title: Generation
tags: [server, generation, llm]
sources: [server/app/pipeline/generation.py, server/app/api/generation.py, server/app/figures.py, prompts/figure, prompts/figure-match, server/app/db/migrations/0023_figure_suggestions.sql]
updated: 2026-12-17
---

# Generation

`server/app/pipeline/generation.py` turns chunks into card drafts through [`generate` jobs](job-queue.md).
Strategy comparison and form rules: [`design.md` §7](../../design.md#7-generation-pipeline).

## Strategies and stages
| Strategy | Jobs per chunk | Stages |
|---|---|---|
| `single` | 1 | `single`: thinking on, select and write cards |
| `two_pass` (default) | 2 | `facts`: thinking on, temperature 0.2, list facts → `cards`: thinking off, write one or more cards per kept fact |

The stage is in `jobs.context_json["stage"]`; the `cards` job is enqueued **by the result hook of the `facts` job,
in the same transaction**, only if some facts reach `min_importance`.

## Starting — `start_generation(conn, doc_id, profile_id, available, settings, now)`
Refused (`GenerationError` → 409) unless the document is `chunked`, has no drafts and no active job, the profile
exists, its note types resolve ([Profiles](profiles.md)) and there is at least one chunk. Then, in one transaction:
one first-stage job per chunk, and the document becomes `generating` with `profile_id` and `deck` (the one
chosen, else the profile's, through `profiles.deck_path`).
`available` is the note type list of the last [Anki sync](anki-bridge.md); without a collection copy the API answers 409.

`retry_failed` re-enqueues the first stage for chunks whose **last** job is `failed` and that have no draft.

One part at a time: `generate_part` ([Parts](parts.md#generating-a-part--generationgenerate_part)) queues the chunks of a
part without any job, the first one setting the document's profile and deck as `start_generation` does.

## Job context (`context_json`)
Built by `_base_context`, so a result can be processed without reading mutable state:
`prompt_version`, `strategy`, `profile_id`, `profile` (full spec), `note_types` (resolved: id, name, kind, fields,
sort field, stock kind, `has_source_field`), `params` (`GenParams`: model, max_ctx, max_tokens, think_max_tokens),
`document` {id, title}, `stage`, `chunk_id`, and for `cards` the kept `facts`.

## The base prompt — `prompts/<version>/*.md`
The wording of the prompts is **not in the code**: `app/prompts.py` reads `prompts/<version>/` (task per stage,
card form, common rules, language rule, note type rules, instructions and examples wrappers, closing line), checks
that every file is there and uses only its known `$placeholders`, and caches it until a file changes.
`generation.system_prompt(stage, spec, note_types, version)` only fills the placeholders. A profile may choose its
version (`prompt_version`, None = `PROMPT_VERSION`); the version used is stored in each job's context. To try a change:
copy the folder under a new name, edit, compare blind in the Laboratory. Never edit a version already used for real
cards. `tests/test_prompts.py` checks the files reproduce the former in-code prompt character for character.

## Requests — `build_request(stage, spec, note_types, chunk, params, facts)`
- **System prompt** (`system_prompt`): the stage's task, then `_common_rules` (learner and goal, importance scale
  5…1, things never to use: legal notices, TOC, changelogs…, language rule `LANGUAGE_RULES`, verbatim
  `source_excerpt`), then `CARD_FORM_RULES` and `_type_rules` for card stages, then the profile's `instructions` and
  `examples` (`_profile_extras`), then "Answer with the JSON object only." **Fixed parts first** for the prompt cache.
- **User prompt** (`user_prompt`): `Document`, `Section` (heading path), `Pages`, the numbered facts for `cards`,
  and the chunk last in `<passage>…</passage>`.
- **Schema**: `facts_schema()` (`facts[{fact, kind ∈ FACT_KINDS, importance 1–5, source_excerpt}]`) or
  `cards_schema(note_types, stage)`: one list `cards`, each item one of the note types (`anyOf`,
  `note_type`) with that type's **real field names**, plus
  `importance` and `source_excerpt` (`single`) or `fact` (index, `cards`).
- **`num_ctx`** (`compute_num_ctx`): `prompt_chars / 3 × 1.1 + max_output + 512`, rounded up to a multiple of 4096,
  at least 8192, at most `GENERATION_MAX_CTX`; a prompt that alone exceeds the max → `GenerationError`.
- **Budget**: `max_tokens` = `GENERATION_THINK_MAX_TOKENS` with thinking, else `GENERATION_MAX_TOKENS`.
- **Temperature**: 0.2 for `facts`, the profile's otherwise.

`PROMPT_VERSION` (currently `2026-11-28.2`) is stored in each job's context. **Bump it whenever a prompt changes.**

## Lessons
The profile's lessons ([Lessons](lessons.md)): in the job context (`lessons`), and in the system prompt by
`lessons_rule` (rejections only for `facts`).

## Figures on cards (`app/figures.py`)
A chunk's `[Figure] <description>` lines come from the figures the user described ([Reading pages](reading.md)); its
`[Illustration] <description>` lines from the figures that only illustrate the text (`page_zones.purpose`). Both are
numbered together (`numbered_figures`: `[Figure 1]`, `[Illustration 2]`…) and matched to their zones by purpose; an
illustration is left out of the passage when the figures are not numbered (`without_illustrations`: the facts stage, a
chunk whose zones are gone), so that nothing is learnt from it, and the figure prompt (since `2026-12-17.1`) asks for no
card about it. Tried with `qwen3.8` (`single`, twice) on a passage about the aerodrome circuit with two
illustrations, a photo of a plane on the ground and a diagram of the circuit: the diagram went to the 3 to 5 cards about
the circuit, the photo to none, and no card was about either image.
`chunk_figures` finds the validated page zone of each, in order (whitespace ignored); none found (a page read by the
model may say "[Figure]" on its own) → `()`, and the request does not change. Otherwise, for the card stages only
(`single`, `cards`; never `facts`):
- the passage shows `[Figure 1]`, `[Figure 2]`… (`numbered_figures`; the chunk's text itself does not change);
- the latest `prompts/figure/<version>.md` comes before the passage: say which figure shows what the card teaches, 0
  for most cards; it is only shown with the answer;
- each card item gets `figure` (integer, 0…n);
- the job context keeps `figures` (the zone ids, in order), so a zone changed meanwhile does not shift the numbers;
- `validate_cards(..., figures)`: a number out of range gives no figure, the card is kept; `Draft.zone_id` →
  `card_drafts.zone_id`.

Tried on a passage with a diagram and a decorative photo: the diagram went to the 5 cards about its geometry, not to
the 3 others, and the photo to none. A deleted zone leaves its cards, without figure (`ON DELETE SET NULL`).

The user decides in the review: `set_figure(conn, draft, zone_id)` (`PUT /api/drafts/{id}/figure`) adds, changes or
removes it, before the card is in Anki, like its text; `for_document` lists the choices.

### A figure described after the cards
A figure validated once the cards of its page exist was not in their passage. Two ways, both offered:
- **generate again**: the new text changes the chunk, and "Texte modifié : mettre à jour" ([Changes](changes.md))
  generates it with the figure; the cards not reviewed are replaced, the reviewed ones stay without it;
- **propose it** (`figures.suggest`), automatic: when a zone becomes validated or its validated text changes (`PUT
  …/zones/{zone}/text`, "Tout valider"), a `generate` job (context `figure_match`: zone, document, the drafts asked
  about; `jobs.document_id` set, `chunk_id` NULL) gives the text model the description and the cards of its page
  (`candidates`: not rejected, not in Anki, without a figure, and from a passage that did not have this description:
  otherwise the generation already chose). Answer `{"cards": [n…]}`, latest `prompts/figure-match/`, no thinking,
  temperature 0, at most `MATCH_MAX_CARDS` (60) cards. `handle_match_result` sets `card_drafts.suggested_zone_id`;
  out-of-range numbers are ignored, a non-list is an `InvalidResult` (retried).

Tried with `qwen3.8` (about 1 s once loaded): a holding pattern went to the 4 cards about its entries, legs, turns and
sectors, not to holding speed nor fuel; a cockpit panel to the 3 cards about its switches, not to minimum fuel; a group
photo to none; a Case I pattern (English description, French cards, a cloze among them) to the 4 cards about its
positions and altitudes, not to the Air Boss nor the LSO's callsign.

The review shows "Schéma proposé" with "Ajouter sous la réponse" (`PUT …/figure`) and "Ignorer" (`DELETE
/api/drafts/{id}/figure-suggestion`); any decision on the card's figure drops the proposal. Validating the zone again
with another text closes the pending question (status `done`, never deleted: its id could be given again to the new one) and
drops its proposals; a zone no longer validated, described again or deleted drops them too. Proposals are not exported
with the cards to Anki; a `.cardfactory` file keeps them.

## Processing a result — `handle_generate_result` (hook of `generate` jobs)
1. `parse_content(raw)`: Ollama response → JSON object. No `message.content`, `done_reason == "length"`
   (truncated), invalid JSON or not an object → **`InvalidResult`** (the attempt fails, the job is retried).
2. **`facts` stage**: `validate_facts` drops invalid items silently (empty, > 1000 chars, bad importance,
   duplicates), unknown kinds become `other`, computes `excerpt_found` (a quote with cuts, "A […] B", needs every piece found); `select_facts` keeps
   `importance >= min_importance`, renumbered 1..n. A note "N fait(s) retenu(s) sur M" goes into `jobs.error`.
   Kept facts → enqueue `cards`; none → refresh the document status.
3. **`single` / `cards` stage**: `validate_cards` → `insert_drafts`, a summary of dropped cards in `jobs.error`,
   then `refresh_document_status`.

### Card validation (`validate_cards`, `check_fields`)
No `cards` list in the answer → `InvalidResult` (the former shape, one list per note type, is still accepted for jobs
created before it changed). Otherwise each card is checked alone and a bad one
is **dropped with a counted reason** (French labels, shown in the UI):

| Reason | Rule |
|---|---|
| `champ non textuel`, `champ trop long` | every field a string, ≤ `MAX_FIELD_CHARS` (2000) |
| `premier champ vide` | the first field is required |
| `cloze sans trou valide`, `cloze mal formé` | Cloze: at least one non-empty `{{cN::…}}`, balanced braces |
| `syntaxe cloze dans une carte question/réponse` | `{{c` in a standard note |
| `réponse vide` | standard note with an empty second field |
| `fait inconnu` | `cards` stage: `fact` must be the index of a kept fact (importance and excerpt come from it) |
| `importance invalide`, `importance sous le seuil` | `single` stage |
| `doublon` | same first field after normalization (Cloze markers removed) |
| `même fait en question/réponse` | `_drop_repeated_clozes`: a cloze whose hidden texts are all in the **answer** of one question/answer card of the same fact (`single`: same excerpt) |
| `carte invalide` | not an object, or an unknown `note_type` |
| `au-delà du maximum` | over `max_cards_per_chunk`: the most important are kept (stable sort) |

### `excerpt_found(excerpt, chunk_text)`
Normalized (quotes, dashes, case, spaces); < 8 chars → false; substring → true; else anchor on the longest common
run and require ≥ 85 % (`EXCERPT_MATCH_RATIO`) of the excerpt to match the window around it. False hints at a
paraphrase or a hallucination; the review UI warns.

### Drafts (`insert_drafts`)
Fields stored as plain text; the profile's `source_field` filled with "title — p. a–b" when the note type has it;
tags = profile tags + `src::<slug of the document title>`; status `to_review`.

Highlighted passages change the selection: [Highlighted passages](highlights.md). A `source_excerpt: …` the model adds at
the end of a field is removed (`LEAKED_EXCERPT`).

## Progress and status
- `progress(conn, doc_id)` → `jobs_pending` (pending + leased), `jobs_done`, `jobs_failed`, `drafts`, and **per
  chunk**: `chunks_total`, `chunks` {done, running, waiting, failed, not_started} — a chunk is as far as its latest
  job, since the `facts` job creates the `cards` job in the same transaction — `running` [{chunk (1-based), stage,
  attempt}] and `waiting` [{chunk, stage}].
- `changes`: what to update after a change of the text ([Changing the text after the generation](changes.md)).
- `refresh_document_status`: `generating` → `review_state()` once no job is active
  ([Life cycles](../overview/lifecycles.md)).
- `document_id_of_job` links a job to its document (used by the worker API after failures).

## Direct run (development tools)
`run_direct(chunk, spec, note_types, strategy, call, params)` builds the same requests and applies the same
validation, calling the engine through `call(LLMRequest) -> raw` (up to 3 tries per stage), with timings. Used by
`generate-preview` and [Evaluation](evaluation.md); no queue, no database.
