---
title: Laboratory
tags: [server, lab, generation, ui]
sources: [server/app/lab.py, server/app/api/lab.py, server/app/db/migrations/0012_lab.sql, server/web/static/app.js]
updated: 2026-12-02
---

# Laboratory

Compare profiles, drafts and base prompt versions on chosen chunks, blind, before adopting them. It brings into the
UI what `eval-run` / `eval-score` do for `eval/local/` ([Evaluation](evaluation.md)).

## Objects (`app/lab.py`, migration 0012)
| Object | Table | What it is |
|---|---|---|
| Draft | `profile_drafts` | a full `ProfileSpec` (prompt version included) copied from a profile, edited freely; **adopt** copies it into the profile (which becomes personal) |
| Test set | `test_sets`, `test_set_items` | chunks picked **at random** (`pick_random`: round robin over the chosen documents, chunks under ~300 tokens skipped when possible) or **by hand**; their text, title, heading path and pages are **copied**, so the set survives a re-chunking or the document's deletion (`document_id` set to NULL) |
| Trial | `trials` | a test set and **one or two variants** (`{kind: profile|draft, id}`), frozen at start (label, spec, resolved note types, prompt version); `swap_json` draws, per item, which variant is shown first |
| Output | `trial_outputs` | the cards (and facts, drops) a variant produced for an item |
| Rating | `trial_ratings`, `trial_prefs` | per card keep / edit / reject; per item a preference (variant `0`, `1` or `tie`) and a note |

## Running a trial
`start_trial` resolves each variant's note types against the collection copy and checks its prompt version, then
enqueues the first stage (`single` or `facts`) for every item × variant, as ordinary `generate` jobs **without
chunk** and with `context.trial = {trial_id, item_id, variant}`. `generation.handle_generate_result` hands such jobs
to `lab.handle_trial_result`: same `parse_content`, `validate_facts` / `select_facts` (and the `cards` job chained in
the same transaction), `validate_cards`; the result goes to `trial_outputs`, **never** to `card_drafts`, documents or
Anki. An unusable answer is retried like any job. `progress()` counts outputs, active jobs and items whose last job
failed. Deleting a trial drops its pending jobs (a late answer gets a 404).

## Blind rating and scores
While a two-variant trial is not revealed, `get_trial` omits the variants' labels; each item lists its outputs in the
drawn order (the UI names them "Jeu 1", "Jeu 2"). Ratings and preferences are saved as they are clicked (`PUT
/rating`, `/preference`). `reveal` lifts the blind; `scores()` gives per variant: kept cards per item (main
criterion), kept or to edit, cards per item, rating counts and shares, preferences and ties, validation drops,
excerpts found, and `evaluation.form_metrics` (preambles, double questions, list answers…). A one-variant trial is
never blind and shows its scores at once.

## API (`/api/lab/…`)
`drafts` (GET, POST `{profile_id, label?}`), `drafts/{id}` (GET, PUT `{label?, spec}`, DELETE), `drafts/{id}/adopt`;
`sets` (GET, POST `{name, mode: random|manual, size?, document_ids?, chunk_ids?}`), `sets/{id}` (GET, DELETE — 409 if
used by a trial); `trials` (GET, POST `{name, test_set_id, variants: [ref, ref?]}` — 409 without a collection copy),
`trials/{id}` (GET, DELETE), `trials/{id}/rating`, `trials/{id}/preference`, `trials/{id}/reveal`.

## UI (`#/lab`)
Tabs **Essais** (new trial form; trial cards with their state: generating, to rate, results), **Jeux d'essai**
(random or manual creation, view), **Brouillons** (new from a profile, edit with the profile editor in draft mode,
adopt, delete). A trial page follows the progress, then shows each item: its text, the two columns of cards with
rating buttons, the preference and a note; "Lever l'aveugle" reveals the scores table and offers to adopt a draft.
