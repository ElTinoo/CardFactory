---
title: Changing the text after the generation
tags: [server, generation, preparation]
sources: [server/app/documents.py, server/app/pipeline/generation.py, server/app/api/generation.py, server/app/db/migrations/0018_chunk_state.sql]
updated: 2026-12-06
---

# Changing the text after the generation

The preparation, the texts read by the model and the chunk size can change at any time, except while cards are being
generated or once the PDF is purged. Chunking again never deletes a card.

## What happens to the chunks — `documents._replace_chunks`
A chunk is recognized by its **text**: unchanged, it stays the same row, with its jobs and its cards. `chunks.state`:
- `current`: part of the text. The only ones seen by `documents.chunks`, the progress, the retries and the Laboratory;
- `retired`: gone from the text, `idx = -id`. It keeps its cards, and is current again if its text comes back (a change undone);
- `replaced`: gone, and its cards not reviewed were deleted. Never current again: the same text would be generated anew.

A chunk gone from which nothing was made (no job, no card) is deleted. The document goes back to the state its cards give
it (`review.refresh_status`), not to `chunked`.

## Updating the cards — `generation.generate_changes`
`changes()` (in `GET /generation`) → `{chunks, replaced, kept}`: the current chunks without any job, the cards not reviewed of
the chunks gone, and those already reviewed; null when there is nothing to do.

`POST /api/documents/{id}/generate-changes {"replace": n}`, in one transaction: deletes the cards not reviewed of the chunks
gone, then queues the new chunks with the document's profile and deck. `replace` is the number the user agreed to lose; 409 if
it is not the current one. Cards kept, edited, rejected or in Anki are never touched, even when their passage is excluded; the
list shows "ancien texte" on them (`passage_gone`). A new card close to one of them is flagged by [Similar cards](similar.md).

Ids of deleted cards are not given again (`remember_draft_ids`, see [Anki export](anki-export.md)).

## One part again — `generation.regenerate_part`
`parts()` (`GET /api/documents/{id}/parts`) lists the parts of the current text ([Extraction](extraction.md#parts)): pages,
chunks, cards by status, `replace` (its cards not reviewed), and its chunks waiting, running or failed.

`POST /api/documents/{id}/parts/{no}/regenerate {"replace": n, "profile_id"?}` deletes the part's cards not reviewed (`n`
must be their number) and queues each of its chunks again, with another profile if chosen (the document keeps its own). The
reviewed cards stay; the other parts do not move. One generation at a time per document.

Each part can be a sub-deck (`documents.subdecks`, [Anki export](anki-export.md)); part names are made fit for it
(`pdf.part_name`: no `::`, no control character).

The review can be limited to a part: `GET /review?part=no` (and `#/review/<id>/part/<no>` in the UI).

## Measured
Excluding one line, 30 times on two real documents (4 and 11 chunks): 1 chunk changed 29 times, 3 chunks once. Changing the
chunk size changes nearly all of them.
