---
title: Similar cards
tags: [server, review]
sources: [server/app/similar.py, server/app/api/review.py, server/app/db/migrations/0016_similar.sql]
updated: 2026-12-02
---

# Similar cards

`server/app/similar.py` flags, during the [review](review.md), a card close to another one: a card of the app, whatever
its document and its state (rejected ones included), or a note of the user's Anki collection. **It only informs**: two
different cards can be nearly identical, so nothing is dropped. Reasons and measures: [`design.md` §7](../../design.md#7-generation-pipeline).

## What is compared
`card_text`: the first two fields, cloze deletions filled in, at most 2000 characters. For Anki notes, `strip_html`
first. The same fact as a question and as a cloze is therefore close too.

A vector belongs to a **text**, by its hash (`embeddings.text_hash`), not to a card. `card_drafts.text_hash` is NULL
for a new card and after an edit (`review.apply`); `_hash_new_drafts` fills it.

## Computing the vectors
1. The worker asks for work and the queue has nothing for it: `POST /api/worker/lease` calls `next_batch`.
2. `next_batch` creates **one** `embed` job of 64 texts at most, the app's cards first, if the feature is on, the worker
   lists `embedding_model`, no other batch is active, and none failed in the last hour (`RETRY_AFTER`).
3. `handle_result` (hook) checks the vectors, keeps their first 512 values, normalizes them and stores them as
   `float16` (1 KB a card). The job's texts and numbers are then erased from `jobs`.

So the comparison never delays a generation, and nothing piles up without the model or with an older worker.
The overview does not count these jobs, except the failed ones.

## The user's notes — `refresh_notes`
A hook called after each sync (`install_hooks`) mirrors the text of the collection's notes in `anki_notes`: only those
whose modification time or deck changed. Image Occlusion notes are skipped. The collection is only read, and a failure
here is logged, never raised: it must not break a sync.

## Comparing — `find(conn, settings, draft_ids)`
Cosine similarity with numpy, all vectors read by blocks of 4000, at each request: nothing to keep up to date. With
20 000 notes: under 0.1 s for a document of 200 cards. The three best matches above `similar_threshold` (%) are
described: `kind` (`draft`, `note`), `id`, `score`, `text`, `state` (`to_review`, `kept`, `rejected`, `anki`), `deck`,
`document_id`, `document`. The app's own cards found in the collection (by GUID) are not compared twice.

## Cleaning — `prune`
Run by the hourly [maintenance](operations.md): vectors of texts that no longer exist, or of another model.
