---
title: Reading pages
tags: [server, extraction, llm, ui]
sources: [server/app/reading.py, server/app/pipeline/render.py, server/app/pipeline/render_child.py, server/app/pipeline/images_child.py, server/app/db/migrations/0013_reading.sql, server/app/db/migrations/0014_zones.sql, prompts/ocr/, prompts/ocr-rows/, prompts/zone/, server/app/db/migrations/0027_figure_purpose.sql]
updated: 2026-12-19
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
Prompt: the last file by name in `prompts/ocr/`; its name is recorded as `prompt_version`. No thinking, temperature 0
at the first attempt; the next ones differ ([A retry](#a-retry)), as the same request would fail the same way.

`handle_result` turns the typed blocks into Markdown (`to_markdown`; figures become `[Figure] …`) and stores it in
`page_texts`, not validated. A truncated or invalid answer is retried by the queue.

### A retry
`retried` changes the request when the job is leased again (the payload stays the first one's). A page or a passage: the
prompt of `prompts/ocr-rows/` and `ROWS_SCHEMA`, where a table is `rows` of cells whose number the schema limits
(`MAX_ROWS`, `MAX_COLUMNS`), written as Markdown by the server (`table_markdown`); temperature 0, then 0.3. A figure or
labels: temperature 0.3. `prompt_version` says when a table was read that way.

Why: a table with merged cells, as one Markdown text, could make the model write empty cells without end (Ollama then
cuts the answer, or it reaches `MAX_TOKENS`). Two pages of a 356-page manual (of 161 read) failed so, the same way at every
attempt. A better wording of the prompt was not enough: one of them still failed with one wording out of two. Not at the
first attempt: of 10 pages already read well, one got two rows shifted by a column (a header column split in two lower
down), where the Markdown was right. So a table read by a retry deserves a closer check.

A reading that failed (its last job `failed`: page, figure or labels) carries `failure` in `state`: the attempts and
the last answer the model gave (`result_json` of the job, kept by the queue even when the hook refused it; at most
`MAX_ANSWER_CHARS`), with its `done_reason` and `output_tokens`; `answer` is null when the engine failed or the lease
expired. The interface shows it, as text, next to the page, and lists the failures (see [Web UI](web-ui.md)). The
documents list counts them (`readings_failed`), and each part lists the pages of its own (`read_failed`).

## Figures
`add_zone` stores a rectangle drawn by the user (`page_zones`) and queues an `ocr` job with `jobs.zone_id`; its image
reference is `zone:<id>`, rendered with `render_child --clip` (longest side 1600 pixels, zoom at most 6). The prompt
(`prompts/zone/`, last file by name) comes with the page's text as context, without the repeated lines. The answer is
one Markdown description. Labels and values are reliable; links between elements must be checked.

A validated description is added at the end of its page (`[Figure] …`), also on a page read by the model, and makes a
page without text count as readable. Text printed inside the figure stays in the page's own text: exclude it with a
zone rule if it disturbs.

**What a figure is for** (`page_zones.purpose`, 0.10.0; `set_purpose`, `PUT …/zones/{zone}/purpose`): `learn` (the
default, as before) or `illustrate`. An illustration is added as `[Illustration] …` (one paragraph, its blank lines
dropped: `pdf.figure_lines`), from `validated()["illustrations"]` (the key only when there are some, so that the other
documents do not change): its description says the model which cards it shows, and gives no card of its own
([Generation](generation.md#figures-on-cards-appfigurespy)). A change of purpose of a validated figure cuts the document
again. **A caption** (`add_zone(…, text=)`, `POST /zones {text}`): the user's own description, validated at once,
without any job (`model` NULL, `edited` 1); without it, the model describes the figure.

## Zones of interest (the reader)
`page_zones.kind` (v26): `figure` (above), `keep` or `important`, circled in the reader on a page read by the model (or to
be read: its zones do not need the whole page). Those two are **transcribed** like a page: the `ocr` prompt and schema on
the clipped image. `handle_result` stores the Markdown in `page_zones.text`:
- `keep`: to validate, like a page; once validated, the passages kept of a page **replace its text** at the chunking
  (`validated()["kept"]`, `pdf.extract(kept_passages=…)`, in their vertical order), and the page no longer needs to be
  read. Placed like the text of a page (`placement`).
- `important`: validated at once (it is not the document's text, only a way to find a passage in it) and the document is
  chunked again. At the chunking, `highlights.mark_passage` finds it in the page's validated text, letter by letter
  (case, accents, spaces and punctuation aside; else the longest common run, if it is 80 % of the passage), and puts it
  between `<mark>` tags: it is then a highlighted passage (`app/highlights.py`). The page's text itself is not changed;
  removing the zone removes the highlight. `state()` says for each one whether it is `found` (None: the page is not read).

Not a figure: no proposal to cards (`figures.suggest`), not offered under a card's answer (`figures.for_document`).

## Validation and chunking
Only **validated** texts are used: `pdf.extract(texts=…)` replaces the page's own lines (see
[Extraction](extraction.md)). Validating, correcting or removing a validated text sends the document back to `uploaded`.
If that happens during an extraction, the extractor compares the texts it used with the current ones afterwards
(`rechunk_if_changed`) and starts again. Reading a page again replaces its text, to be validated again.

Generation is refused while readings run. While it runs, texts are locked, but `POST /reading` still queues the pages
without a validated text (`start(…, keep_validated=True)`): their answers are stored not validated, so nothing is chunked
again before the end; the preparation offers the reading buttons, not the validation. Afterwards texts can change
([Changing the text after the generation](changes.md)). `zones` do not apply to a read page.

## Trying another prompt
Add `prompts/ocr/<later name>.md` (or `prompts/zone/…`): it is used at the next reading. Never edit a file already used.
Since `2026-12-03.1`, text highlighted with a marker comes between `<mark>` and `</mark>` ([Highlighted passages](highlights.md)).
