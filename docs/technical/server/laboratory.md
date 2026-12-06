---
title: Laboratory
tags: [server, generation, eval, ui]
sources: [server/app/lab.py, server/app/api/lab.py, server/app/db/migrations/0012_lab.sql, server/web/static/app.js, prompts/]
updated: 2026-12-06
---

# Laboratory

Compare profiles, drafts and base prompt versions on test sets, blind, before adopting them. It brings into the UI
what `eval-run` / `eval-score` do from the command line ([Evaluation](evaluation.md)).

## Objects (migration 0012)
| Table | Holds |
|---|---|
| `profile_drafts` | a full `ProfileSpec` (prompt version included) tied to a profile; `label` |
| `test_sets`, `test_set_items` | a named selection of chunks (`random` or `manual`), their **text copied** (survives re-chunking and deleting the document; `document_id` set to NULL) |
| `trials` | a test set and 1 or 2 **variants frozen at start** (`variants_json`: kind, id, label, spec, resolved note types, prompt version, and for a profile, or a draft's profile, its [lessons](lessons.md), frozen too); `swap_json`: per item, whether variant 1 is shown first; `revealed` |
| `trial_outputs` | per item and variant: the validated cards, the facts (two passes), the validation drops |
| `trial_ratings`, `trial_prefs` | per card: keep / edit / reject; per item: preference (`0`, `1`, `tie`) and a note |

## Trials through the queue — `app/lab.py`
`start_trial` resolves each variant's note types against the collection copy and checks its prompt version, then
enqueues one first-stage `generate` job per item and variant, **without `chunk_id`**, with `context.trial =
{trial_id, item_id, variant}`. `generation.handle_generate_result` hands such jobs to `lab.handle_trial_result`:
same `parse_content`, `validate_facts` / `select_facts` (and the `cards` job enqueued in the same transaction),
`validate_cards` as a real generation, but the result goes to `trial_outputs` — never to `card_drafts`, documents
or Anki. Unusable answers are retried by the queue as usual; `progress()` counts outputs, active jobs and items whose
last job failed. Deleting a trial drops its pending jobs (a late answer then gets a 404).

## Blind rating and scores
`get_trial` returns items with their outputs **in the shown order**; while two variants are not revealed, variant
labels are withheld (`variants: null`, columns named "Jeu 1" / "Jeu 2"). `rate`, `prefer` are saved as the user goes.
`reveal` lifts the blind; `scores()` gives per variant: kept cards per item (main criterion; only over the items reviewed and generated for every
variant), kept-or-edit per item, cards per item, ratings, preferences and ties, validation drops, excerpts found, and
`evaluation.form_metrics` (preambles, double questions, list answers…). A single-variant trial shows scores at once.
`adopt_draft` copies a draft into its profile (which becomes personal).

## API
`/api/lab/drafts` (GET, POST `{profile_id, label?}`), `/api/lab/drafts/{id}` (GET, PUT `{label, spec}`, DELETE),
`POST /api/lab/drafts/{id}/adopt`; `/api/lab/sets` (GET, POST `{name, mode, size, document_ids}` or
`{name, mode: manual, chunk_ids}`), `/api/lab/sets/{id}` (GET, DELETE — refused while trials use it);
`/api/lab/trials` (GET, POST `{name, test_set_id, variants: [{kind, id, lessons?}] (1–2)}`; a profile, or a draft, comes with the lessons of its profile, as in a real generation, unless `lessons: false`: the same profile with and without them measures what they change), `/api/lab/trials/{id}` (GET,
DELETE), `PUT …/rating {item_id, variant, card, rating|null}`, `PUT …/preference {item_id, preference, note}`,
`POST …/reveal`.

## UI — `#/lab`
Tabs Essais (new trial form, trial cards with their state), Jeux d'essai (random draw over checked documents with a
size, or chunks ticked by hand), Brouillons (create from a profile, edit with the profile editor in draft mode, adopt,
delete). `#/lab/trials/<id>`: progress while generating, then per item the chunk text and the two columns with
Garder / À retoucher / Rejeter on each card, the preference and a note; "Lever l'aveugle", the scores table and
"Adopter" for draft variants.

## Trying a base prompt change
The folder is mounted from the host (`CARDFACTORY_PROMPTS`, `./prompts`), so no rebuild is needed.
Copy `prompts/<version>/` under a new name, edit the `.md` files, create a draft that uses this version, and compare
it with the profile on a test set.
