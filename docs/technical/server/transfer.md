---
title: Export and import
tags: [server, documents, profiles]
sources: [server/app/transfer.py, server/app/api/documents.py, server/app/api/generation.py, server/web/static/app.js, server/web/static/api.js]
updated: 2026-12-09
---

# Export and import

A profile or a document leaves the instance as a file, with everything done on it, to share it or keep a backup;
the file is imported here or on another installation. `server/app/transfer.py`.

## A profile — a YAML file
`export_profile` → `{cardfactory: profile, format, profile: <ProfileSpec>, lessons: [{kind, note_type, before, after?,
reason, active, created_at}]}`, a comment line on top. `import_profile` takes that, or a plain profile file like
`profiles/*.yaml`; a name already taken gets a number (`one` → `one-2`); the lessons come without their card
(`draft_id` null). UI: "Exporter" on each profile, "Importer un profil" on the Profiles page.

## A document — a `.cardfactory` file
A zip: `manifest.json` (`cardfactory: document`, `format`, `app_version`, `schema_version`, `instance`, `with_anki`,
`sha256`, `pdf`, `layout`), `data.json` (the `documents` row, the profile's spec, and the rows of `document_pages`,
`page_texts`, `page_zones`, `occlusions`, `chunks`, the `generate` jobs of its chunks and `card_drafts`), `document.pdf`
(stored as is) and `layout.json` (the preparation viewer's). Not exported: page images and embeddings (computed again),
the readings' jobs (their texts are there), the queue, the Anki collection's copy, Laboratory trials.

Refused (409) while the document is being chunked, read or generated. **`with_anki`** ("Garder le lien avec Anki", a
backup): the cards and hidden-label figures keep their Anki state, and their guid is written out (`anki_guid`, else the
one this instance gives them). Without it (to share), they are as if never sent.

## Import
`import_document` reads the zip with limits on every part (no path from the file is used), checks the manifest, the
format (a newer one is refused), the PDF's hash, then writes in one transaction: a column unknown here, a broken
reference or a value refused by the schema's checks rolls everything back (422), the files written included.

**Memory.** The route reads the upload where it was received (spooled to `TMPDIR` past 1 MB, no copy); the file may
be at most `MAX_UPLOAD_MB` + `MAX_EXTRA_BYTES` (data and layout, 32 MB each uncompressed, plus 1 MB). `data.json` and
`layout.json` are read into memory; **the PDF never is**: `_extract_pdf` copies it by blocks, hashed on the way, into
`FILES_DIR/.incoming/`, last, and `import_document` moves it into place (`os.replace`) or deletes it. Measured with a
356-page manual (95 MB file): the app process grows by ~25 MB, and the import passes in a 160 MB container (0.5.2
needed more than 200 MB). An export whose `data.json` would exceed the limit is refused (413), so an export is always
importable.

- **Ids** are new; chunks, figures, jobs and cards are linked again; card ids follow `documents.next_draft_id`.
- **The profile**: the same one if a profile of that name is here unchanged, else a new one (numbered name).
- **The same PDF already here**: a copy, "(copie)" after its title, its files under a random key (`documents.sha256`
  is unique; a copy never shares the files of the original).
- **Anki**: the link is kept only if none of its notes is already a card here (the original still on this instance);
  else it is dropped (`anki: dropped`), so the two documents never send to the same notes.
- No `layout.json`: the document is chunked again (the chunks stay, recognized by their text). No PDF: imported as purged.

`POST /api/documents/import` (multipart `file`) → `{id, title, profile, anki: none|kept|dropped, copy, pdf}`. In the UI,
a `.cardfactory` file is dropped or chosen like a PDF on the documents page; the export is in "Avancé".

Measured on a scanned manual of 356 pages (a 100 MB PDF): export 0.2 s, import 0.1 s, the same pages, texts, chunks,
cards and jobs, and nothing to generate after the import.
