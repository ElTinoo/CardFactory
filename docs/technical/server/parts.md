---
title: Independent parts
tags: [server, preparation, generation, ui]
sources: [server/app/parts.py, server/app/pipeline/pdf.py, server/app/pipeline/generation.py, server/app/api/documents.py, server/app/api/generation.py, server/app/documents.py, server/app/reading.py, server/app/db/migrations/0024_strict_parts.sql, server/web/static/app.js]
updated: 2026-12-17
---

# Independent parts

A big document is prepared, generated and reviewed **part by part**: a part is prepared (pages read, texts validated,
zones, cuts) while another one is being generated. Where the parts come from: [Extraction](extraction.md#parts).

## Strict parts
`pdf.Rules.strict_parts` (in `documents.prep_rules_json`): no chunk crosses the border of a part, so a change inside a part
never moves a chunk of another one. Set:
- at upload (`documents.NEW_RULES`, with `auto_parts: false` since 0.10.0: the headings start no part until the user
  asks for it; `parts.auto`, `auto_parts` in the document's JSON);
- by migration 0024 on the documents without any card nor generation job (`uploaded`, `chunked`, `error`), the `chunked`
  ones going back to `uploaded` to be chunked again;
- by the user for a document with cards: "Séparer les parties" in the Parties view (`PUT /preparation` with
  `strict_parts: true`; `strict_parts` left out of the body keeps the saved value). The passages across two parts are cut:
  their cards not reviewed are deleted when the part is generated again, the reviewed ones stay.

Without it, nothing changes: one generation at a time, and it locks the whole preparation.

## The lock — `parts.lock_reason`
- `parts.ranges`: each part `{no, name, pages: [first, last]}` from the layout (`pdf.part_ranges`), part 0 starting at
  page 1; the names of the current chunks win over the layout's.
- `parts.busy`: the parts with a current chunk whose generate job is `pending` or `leased`.
- `parts.locked_pages`: page → the name of the busy part, over its pages **plus one page on each side** (a cut, a heading
  or an excluded page next to it moves its border).
- `lock_reason(pages)`: purged → always; nothing generating → None; `pages` None (the whole document: chunk size, the
  `strict_parts` switch) or not strict → "la génération des cartes est en cours"; else the first locked page among
  `pages`, with the part's name (409).

Who asks, with which pages:

| Endpoint | Pages |
|---|---|
| `PUT /preparation` | `Rules.changed_pages(old, new)`: page rules and zones changed; for a cut added, removed or switched, its page and the one before; a rename touches none; a `strict_parts` switch is the whole document |
| page text `PUT`/`DELETE`, `POST /zones` | that page |
| zone `reading`, `text`, `DELETE` | the zone's page |
| `POST /reading/validate?first=&last=` | the pages among those with a text to validate in the range |
| `POST /reading` | never refused for a busy page: the texts of the pages being generated wait, not validated (`keep_validated`), the others are read as usual |
| `POST /reextract` | always the whole document (refused while generating) |

`documents.requeue(during_generation=True)` lets `set_preparation` chunk again while another part is generated; the
pages of that part did not change, so its chunks (same text) and their jobs stay. `reading.save_text` sends a strict
document back to chunking even while `generating`.

## Generating a part — `generation.generate_part`
`POST /api/documents/{id}/parts/{no}/generate {replace, profile_id?, deck?}`: in one transaction, deletes the cards not
reviewed of the chunks gone from the part's pages (`replace`: their number, seen by the user; 409 otherwise), then queues
the part's current chunks without any job (never generated, or a text changed). The first generation of the document
sets its profile and deck (`profiles.deck_path`); later ones use the document's profile unless another is given.
Refused if the part is being generated, if pages of the part are being read, or while another part is generated on a
document without strict parts. The document becomes `generating`; `refresh_document_status` brings it back when no job
is left.

**Parts out of the plan** (`aside`, [Extraction](extraction.md#parts)): `generation.left_out` gives those never
generated (no job on any of their chunks). `start_generation` and `generate_changes` leave their chunks out, and
`progress` (`chunks_total`, `changes`) does not count them; `generate_part` does them on request, after which they are
parts like the others.

`regenerate_part`, `generate_changes` and `retry_failed` accept a strict document being generated (`_generated`): they
only touch chunks without an active job; `regenerate_part` refuses a busy part.

## The state of a part — `parts.overview`
`GET /api/documents/{id}/parts` → every part, empty ones included, with `generation.parts` (chunks, `busy`, `failed`,
`not_started`, cards by status, `replace`) plus `pages`, `to_read`, `to_validate`, `reading` (pages and figures of the
range), `read_failed` (pages of its readings that failed), `aside`, `marked_only`, `to_send`, `in_anki`, `replace_gone` (cards not reviewed of chunks gone from its pages; a page shared by two parts
counts for both) and `state`, the first that holds:

| `state` | When | UI action |
|---|---|---|
| `generating` | a chunk being generated | progress bar |
| `failed` | a chunk failed | Relancer |
| `aside` | out of the plan, nothing generated in it | Générer |
| `prepare` | pages to read, being read, or texts to validate | Préparer / Vérifier le texte |
| `ready` | chunks never generated, and nothing generated before in the part | Générer |
| `changed` | chunks without job or cards of passages gone, in a part generated before | Mettre à jour |
| `review` | cards to review | Relire |
| `send` | kept cards not in Anki | Envoyer / Télécharger |
| `anki` | its kept cards in Anki | — |
| `done` | cards, all reviewed, none kept | — |
| `empty` | no text | Préparer |

The documents list adds `part_count` (parts with text), `parts_in_anki` (parts with cards in Anki and none to review
or to send) and `progress` (`parts.progress`): how many parts are at each step (`PHASES`: `prepare`; `ready` with
`changed`; `running` = `generating` and `failed`; `review`; `reviewed` = `send` and `done`; `anki`; `aside`), the bar of
the home page and of the document's head; the empty parts count nowhere. Sending to Anki and the `.apkg` stay per document.

## UI
See [Web UI](web-ui.md#parts-view-partssection): the Parties view, the preparation of one part
(`#/doc/<id>/prepare/part/<no>`), "Couper toutes les N pages".

## Tests
`tests/test_independent_parts.py` (API), `tests/test_pdf.py` (strict borders, empty parts, ranges),
`tests/test_migrations.py::test_0024_strict_parts_for_documents_without_cards`,
`tests/test_ui.py::test_parts_prepared_and_generated_one_by_one`, `test_cut_every_n_pages`.
