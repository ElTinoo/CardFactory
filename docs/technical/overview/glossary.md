---
title: Glossary
tags: [overview]
updated: 2026-12-02
---

# Glossary

| Term | Meaning |
|---|---|
| **Chunk** | A slice of a document's text (≈ `CHUNK_TARGET_TOKENS`), cut along headings; the unit of generation. Table `chunks`. |
| **Heading path** | The headings above a chunk (`Part 1 › 4.2 Recovery`), given to the LLM as context. |
| **Draft** | A generated card awaiting or after review. Table `card_drafts`. Becomes an Anki *note* when sent. |
| **Profile** | A YAML file in `profiles/` describing deck, language, learning goal, strategy, note types. See [Profiles](../server/profiles.md). |
| **Strategy** | `single` (one pass) or `two_pass` (facts, then cards). |
| **Stage** | Step of a strategy carried by a job: `single`, `facts` or `cards`. |
| **Fact** | Output of the `facts` stage: a self-contained statement with kind, importance (1–5) and source excerpt. |
| **Importance** | 1 (trivia) to 5 (must know by heart); cards under `min_importance` are dropped. |
| **Source excerpt** | Text the LLM quotes from the chunk to justify a card; `excerpt_found` says whether it is really there. |
| **Neutral request** | `LLMRequest`: an engine-independent description of an LLM call, stored in the job. |
| **Lease** | Temporary reservation of a job by a worker (`lease_until`); expires if the worker disappears. |
| **Attempt** | Counted at lease time; `MAX_ATTEMPTS` (3) then `failed`. |
| **Result hook** | Function run inside `queue.complete()`'s transaction to process a job's answer (`HOOKS` in `worker_api/routes.py`). |
| **Collection copy** | The app's own `collection.anki2`, a cache synced with the `sync` service. |
| **Full sync** | Anki's whole-collection transfer; the app only ever *downloads*. |
| **usn** | Anki's update sequence number; `-1` means "changed locally, not yet pushed". |
| **Stock kind** | Anki's `originalStockKind` of a note type: 1 Basic, 5 Cloze, 6 Image Occlusion. |
| **Instance id** | Random id of an installation (`app_meta`), part of every note GUID. |
| **Purge** | Deletion of an original PDF 30 days after its cards reached Anki. |
