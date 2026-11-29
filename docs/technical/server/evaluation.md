---
title: Evaluation
tags: [server, generation, eval]
sources: [server/app/pipeline/evaluation.py, server/app/cli.py]
updated: 2026-11-30
---

# Evaluation (blind comparison)

`server/app/pipeline/evaluation.py`, driven by `eval-run` and `eval-score` ([CLI](cli.md)). Results so far:
[`design.md` §7](../../design.md#7-generation-pipeline). **Everything stays local**: documents are often copyrighted,
`eval/local/` is ignored by Git, and the review page is a self-contained file.

## `run(...)` — `eval-run`
1. `pick_chunks(extraction, n)`: n chunks spread over each PDF (chunks under `MIN_CHUNK_TOKENS` = 300 skipped).
2. For each chunk and strategy, `generation.run_direct` against Ollama (`OLLAMA_URL`), with the profile's note types
   resolved against the local collection copy if there is one, else `DEFAULT_NOTE_TYPES` (`cli.local_note_types`).
3. `--baseline RUN_DIR:STRATEGY` reuses the chunks and stored cards of a previous run as one side, to compare a new
   prompt version against already-rated cards.
4. Writes `eval/local/runs/<date>/`: `run.json` (chunks, outputs, dropped cards, timings), `key.json` (which strategy
   is A or B for each chunk, drawn at random) and `review.html`.

## The review page
`review_html(record, key)` fills `REVIEW_TEMPLATE`: for each chunk, the passage and sets **A** and **B** without
naming the strategy; for each card *keep / edit / reject*; per chunk a preference (A, B, tie) and a note. Ratings
are kept in `localStorage` and exported as `notes-<run>.json`.

## `score(run_dir, ratings)` — `eval-score`
Unblinds with `key.json` and reports per strategy: kept cards per chunk (main criterion), keep/edit/reject shares,
preferences, validation drops, excerpts found, and `form_metrics`: preambles naming the source (`PREAMBLE`), double
questions (`MULTI_QUESTION`), empty answers, answer length, list answers, expected count given (`COUNT_HINT`).

## Regression checks on real documents
Put `test_*.py` files next to your PDFs in `eval/local/` (marker `eval`) and run
`pytest -c pyproject.toml --rootdir . -m eval ../eval/local` from `server/`.
