---
title: Review
tags: [server, review]
sources: [server/app/review.py, server/app/api/review.py]
updated: 2026-12-06
---

# Review

`server/app/review.py`; routes in [HTTP API](http-api.md#review--apireviewpy).

## Actions — `apply(conn, draft_id, action, now, *, fields, tags, available)`
| Action | Status | Notes |
|---|---|---|
| `accept` | `accepted` | |
| `reject` | `rejected` | |
| `edit` | `edited` | `fields` (subset of the current ones; unknown → 422) merged, then checked with `generation.check_fields` (same rules as generation; invalid → 422 "carte invalide : …"). The first edit saves the generated version in `original_fields_json`. |
| `reset` | `to_review` | `reviewed_at` cleared |

- Any action from any status, while `anki_state = 'none'`; a card in Anki → 409 ("carte déjà ajoutée à Anki").
- `tags` (optional on any action): whitespace-normalized, ≤ 1000 chars.
- The note type used to check an edit is the one stored in the job context (`_note_type`), else the collection's.
- `bulk(conn, ids, action, now)`: `accept`, `reject` or `reset` only (no bulk edit); unknown ids skipped.

After each action, `refresh_status` recomputes the document status (`in_review` ⇄ `validated`, and back to `in_anki`
when every kept card is already there); see [Life cycles](../overview/lifecycles.md).

## Listing
`list_for_document(conn, doc_id, status=None, part=None)` → drafts in chunk order (`part`: only those of this part of the
document), as `to_dict`: `id, document_id, chunk_id, chunk_idx, pages, heading_path, passage_gone, part_no, part, note_type, fields, original_fields, tags, importance, source_excerpt, excerpt_found,
zone_id (the figure under the answer), suggested_zone_id (a figure proposed for it, null once it has one), lesson ([Lessons](lessons.md)), status, anki_state, reviewed_at` (+ `chunk_text` and [`similar`](similar.md) for a single draft).

## Overview
`GET /api/overview` feeds the UI banner: the most recent worker (`seconds_ago`, `gpu_free`), job counts, document
counts per status, cards to review, Anki status.
