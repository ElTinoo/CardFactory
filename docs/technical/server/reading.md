---
title: Reading pages
tags: [server, extraction, llm, ui]
sources: [server/app/reading.py, server/app/pipeline/render.py, server/app/pipeline/render_child.py, server/app/pipeline/images_child.py, server/app/db/migrations/0013_reading.sql, prompts/ocr/]
updated: 2026-12-02
---

# Reading pages

Scanned pages and photos have no text: the vision model transcribes them, the user checks, then the text joins the
document. Nothing is read without a request (about 25 s of GPU per page on an RX 7900 XTX).

## Images
`POST /api/documents/images` turns JPEG and PNG files into one PDF (`images_child`, a child process with the
extraction's memory limit): a 595-point wide page per image, camera orientation applied. The document's `sha256` is
that of the images, since the PDF differs at each run. The rest of the app only sees a PDF.

## Jobs — `app/reading.py`
`start` queues an `ocr` job per page (`jobs.document_id`, `page_no`), skipping pages already queued. The payload's
image is a **reference**, `page:<document>:<number>`: `attach_images` renders the page (JPEG, `IMAGE_WIDTH` 1600) when
the worker leases the job, so the database holds no picture. If the render fails, the job fails with its reason.
Prompt: the last file by name in `prompts/ocr/`; its name is recorded as `prompt_version`. No thinking, temperature 0.

`handle_result` turns the typed blocks into Markdown (`to_markdown`; figures become `[Figure] …`) and stores it in
`page_texts`, not validated. A truncated or invalid answer is retried by the queue.

## Validation and chunking
Only **validated** texts are used: `pdf.extract(texts=…)` replaces the page's own lines (see
[Extraction](extraction.md)). Validating, correcting or removing a validated text sends the document back to `uploaded`.
If that happens during an extraction, the extractor compares the texts it used with the current ones afterwards
(`rechunk_if_changed`) and starts again. Reading a page again replaces its text, to be validated again.

Generation is refused while readings run; once it has started, texts are locked. `zones` do not apply to a read page.

## Trying another prompt
Add `prompts/ocr/<later name>.md`: it is used at the next reading. Never edit a file already used.
