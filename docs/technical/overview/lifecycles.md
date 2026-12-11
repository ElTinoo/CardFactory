---
title: Life cycles
tags: [overview, status]
sources: [server/app/documents.py, server/app/parts.py, server/app/queue.py, server/app/pipeline/generation.py, server/app/review.py, server/app/anki_export.py, server/app/maintenance.py]
updated: 2026-12-11
---

# Life cycles

## Document (`documents.status`)

Constants in `server/app/documents.py`. Not constrained by a `CHECK` in SQL (the vocabulary may still change).

```mermaid
stateDiagram-v2
  [*] --> uploaded: POST /api/documents
  uploaded --> extracting: extractor claims it (claim_next)
  extracting --> chunked: store_extraction
  extracting --> in_review: store_extraction, cards already generated (then refreshed)
  extracting --> error: ExtractionError
  extracting --> uploaded: restart (reset_stale)
  chunked --> uploaded: reextract
  error --> uploaded: reextract
  in_review --> uploaded: text changed (also from validated, in_anki)
  chunked --> generating: start_generation, generate_part
  generating --> uploaded: preparation changed outside the parts being generated (strict parts)
  uploaded --> generating: chunked again while another part is still generated (store_extraction)
  generating --> in_review: no active job left, cards to review or a failed chunk
  generating --> validated: no active job, nothing to review
  in_review --> generating: retry-failed, generate-changes, a part generated (also from validated, in_anki)
  in_review --> validated: last card reviewed (review.refresh_status)
  validated --> in_review: a card reset to to_review
  validated --> in_anki: every kept card synced (anki_export.refresh_status)
  in_anki --> in_review: a card reset to to_review
```

| Transition | Code |
|---|---|
| `generating` → `in_review`/`validated` | `generation.refresh_document_status`, called by result hooks, after a final `fail`, and on `GET /documents/{id}/generation` (catches jobs failed by lease expiry) |
| `in_review` ⇄ `validated` | `review.refresh_status` → `generation.review_state`: `validated` when no draft is `to_review` and no chunk's **last** job is `failed` |
| `validated` → `in_anki` | `anki_export.refresh_status`: at least one kept card and all kept cards `synced`; sets `purge_after = now + 30 days` |
| PDF purge | `maintenance.purge_due`: `in_anki` and `purge_after <= now` → file deleted, `purged_at` set (status unchanged) |

The status is the document's as a whole: `generating` while any job of any part is active. Each part has its own state,
computed from its chunks and cards ([Parts](../server/parts.md#the-state-of-a-part--partsoverview)).

Guards: `reextract` refuses while `extracting` or `generating`, or once purged; with strict parts the preparation of the
parts not being generated stays open ([Parts](../server/parts.md)) ([Changing the text after the generation](../server/changes.md)); `DELETE` refuses only while `extracting` (it removes the drafts and jobs too).

## Job (`jobs.status`)

```mermaid
stateDiagram-v2
  [*] --> pending: enqueue
  pending --> leased: lease (attempts + 1)
  leased --> done: result accepted by the hook
  leased --> pending: fail(retryable) / InvalidResult / lease expired — attempts left
  leased --> failed: no attempts left, or fail(retryable=false)
  pending --> done: late result after expiry (first result wins)
  done --> [*]
  failed --> [*]
```
Details in [Job queue](../server/job-queue.md). `CHECK`: `lease_until` is set if and only if the status is `leased`.

## Generation stages (`jobs.context_json.stage`)

```mermaid
flowchart LR
  S[single] -->|drafts| D[(card_drafts)]
  F[facts] -->|kept facts ≥ min_importance| C[cards]
  F -->|no fact kept| R[refresh document status]
  C -->|drafts| D
```

## Card draft (`card_drafts.status` and `anki_state`)

```mermaid
stateDiagram-v2
  [*] --> to_review: inserted by the result hook
  to_review --> accepted: accept
  to_review --> edited: edit (validated, original kept)
  to_review --> rejected: reject
  accepted --> to_review: reset
  edited --> to_review: reset
  rejected --> to_review: reset
  accepted --> rejected
  rejected --> accepted
```
Any action is allowed from any status while `anki_state = 'none'`; once a card is in Anki it is frozen (409).

`anki_state`: `none` → `added_local` (note added to the app's copy, `anki_guid` and `anki_note_id` set) →
`synced` (Anki pushed it: note `usn >= 0`). See [Anki export](../server/anki-export.md).
