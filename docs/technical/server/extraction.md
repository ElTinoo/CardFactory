---
title: Upload, extraction and chunking
tags: [server, pipeline, pdf]
sources: [server/app/api/documents.py, server/app/documents.py, server/app/parts.py, server/app/pipeline/extractor.py, server/app/pipeline/extract_child.py, server/app/pipeline/pdf.py]
updated: 2026-12-17
---

# Upload, extraction and chunking

## Upload — `api/documents.py`
`POST /api/documents` streams the file by 1 MiB blocks to `FILES_DIR/.incoming/<random>.part`, counting bytes
(413 beyond `MAX_UPLOAD_MB`, also checked early on `Content-Length`), hashing (SHA-256) and checking the `%PDF-`
magic (415). A known hash → 409 with the existing `id`. Otherwise the file is renamed to `FILES_DIR/<sha256>.pdf`
(`extractor.file_path`), the row created as `uploaded` (`documents.create`), and the extractor woken.
The original file name is kept in the database only (`_safe_name`: base name, ≤ 200 chars).

Starlette buffers uploads in `TMPDIR`: in the container it points to `/data/tmp` (disk), not the in-memory `/tmp`.

## Background extractor — `pipeline/extractor.py`
`Extractor` is one daemon thread (`extractor`), started by the lifespan:
- at start, `documents.reset_stale` puts `extracting` documents back to `uploaded` (crash recovery);
- loop: `process_next()` until nothing is left, then wait on an event (`wake()`) or 5 s;
- `process_next()` takes the oldest `uploaded` document (`claim_next`, an atomic `UPDATE … RETURNING`), runs the child,
  then `store_extraction` (replaces pages and chunks, sets `chunked`, `pages`, `title`) or `mark_error`.
A lock makes direct calls (tests, CLI) and the thread exclusive.

## Child process — `pipeline/extract_child.py`
`run_extraction` launches `python -m app.pipeline.extract_child FILE --target-tokens N --max-pages M
--max-memory-mb MB --title T` with `EXTRACT_TIMEOUT`. The child sets `RLIMIT_AS` (address space) if a limit is
given, calls `pdf.extract_file`, and prints one JSON object: `{"ok": true, "result": …}` or
`{"ok": false, "error": "…"}`. Timeout, non-zero exit (or signal), unreadable output → `ExtractionError` with a
UI-ready message. A malformed PDF that crashes MuPDF only kills the child.

## Chunking rules — `pipeline/pdf.py`
Entry points: `extract_file(path, target_tokens, max_pages, fallback_title)` opens the file (unreadable, empty, more
than `max_pages` pages → `ExtractionError`), then `extract(doc, …)` (password-protected → error) returns
`Extraction(title, page_count, pages[PageInfo], chunks[Chunk], headings[Heading], removed_lines, body_style)`
(`to_dict()` for JSON).

Pipeline, page by page then document-wide:
1. `read_lines` — pymupdf text dictionary → `Line(page, block, text, size, family, bold, x0, y0, y1, top, margin)`
   (`top`: in the top band, for slide titles; `margin`: top or bottom margin); `merge_fragments` joins a lone "1."
   or bullet to the next line. `_normalize` (lower case, digits → `#`, spaces) is the comparison key for repeats.
2. `body_style` — the (size, font family) carrying the most characters is the body text.
3. `repeated_lines` — short lines (≤ `MAX_REPEATED_CHARS`) on ≥ `REPEAT_RATIO` (40 %) of the pages (and ≥ 3 pages)
   are removed: identical anywhere, or differing only by digits within the top/bottom `MARGIN_BAND` and not larger
   than the body. Lines matching `PAGE_NUMBER` ("12", "Page 3 of 10", "3 / 10") are always removed.
4. `is_toc_page` — the keyword (`TOC_KEYWORD`) with ≥ 3 TOC-like lines, or ≥ 8 lines of which ≥ 40 % end with a
   page number (`TOC_LINE`) or are bare numbers → excluded `toc`. A page with < `NEEDS_OCR_MAX_CHARS` characters
   is `needs_ocr` if it has images, else `blank`; excluded and OCR pages give no text.
5. `is_heading_candidate` — short (≤ `MAX_HEADING_CHARS`), larger than the body ×1.15, or numbered and bold; never
   table rows or links. `assign_levels`: numbering depth (`4.2.1` → 3), else a slide title repeated at the top of
   pages (`page_title_style`, level 1), else size rank; at most `MAX_LEVEL` (3).
6. `build_sections` — paragraphs rebuilt from vertical gaps (`_starts_paragraph`), table cells joined with " | ",
   sections carrying their heading path.
7. `build_chunks` — groups sections to about `target_tokens` (`CHARS_PER_TOKEN` = 4): never splits a paragraph,
   never mixes two level-1 sections, splits a too-long section between sentences (`_split_long`), merges tiny
   groups into a neighbour (`_merge_small`); `heading_path` = common path of the group (`_chunk_path`).
8. `guess_title` — the PDF metadata title (unless "Untitled", "Microsoft…"), else the largest line of page 1, else
   the file name.

Images and diagrams are ignored, except on pages [read by the vision model](reading.md): `extract(…, texts={page:
Markdown})` (validated texts, sent to the child on stdin) replaces these pages' lines by `read_blocks`, whose headings
and paragraphs enter `build_sections` as they are. `figures={page: [Markdown]}` adds `[Figure] …` paragraphs at the end
of their page. A page excluded by the user stays excluded.

Words under a highlight annotation are marked: [Highlighted passages](highlights.md).

## Preparation (the user's rules)
`pdf.Rules` (from `documents.prep_rules_json`, migration 0010) is passed to the child (`--rules`) and **wins over the
automatic rules**: `pages` forces a page out (`excluded = "user"`) or in (no TOC or blank detection); `zones` (PDF
points, a line belongs to a zone when its center is inside): `exclude` drops the lines, `keep` keeps only the lines in
the page's keep zones, `restore` keeps lines the automatic rules would remove (repeated, page numbers).

The extraction also returns a **layout** per page (`layout_page`: size, exclusion reason, chunks, and each line's box,
decision — `kept`, `repeated`, `page_number`, `user`, or `page` when the whole page is out — and heading level). The
extractor writes it to `FILES_DIR/layout/<sha256>.json`; page images are rendered on demand by
`app.pipeline.render_child` (same isolation as the extraction) and cached in `FILES_DIR/pages/<sha256>/`. Both are
deleted with the PDF (purge, deletion: `extractor.remove_derived`). The rules can change even once cards exist:
[Changing the text after the generation](changes.md).

## Parts
A document is divided into **parts** (`pdf.Part`): one per level-1 heading, and where the user cuts. Each chunk belongs to
one part (`Chunk.part_no`, `Chunk.part`: its name); later, each can be reviewed and generated again on its own, and be a
sub-deck in Anki.

- `Rules.cuts` (`pdf.Cut`: `page`, `y`, `cut`, `name`): a cut belongs to the first kept line of its page whose middle is at
  or below `y` (`Rules.mark_cuts`); on a page read by the model, the blocks have `y` = 10, 20, … in their order. `cut` true
  starts a part there, false removes the part of a level-1 heading (a merge), None only names it; page 0 names the first
  part, before any cut.
- `build_sections` gives each section its part (`Section.part`) and the number of the user's cuts before it
  (`Section.hard`). Without `Rules.strict_parts`, **only the user's cuts are strict borders** of the chunks: without any, the
  chunks are exactly those of earlier versions (a slide deck has a level-1 heading per slide; its tiny chunks are still
  merged). A chunk belongs to the part holding most of its text, so a tiny part merged into its neighbour disappears from
  the list.
- **Strict parts** (`Rules.strict_parts`, saved in `prep_rules_json`; new documents since 0.7.0): the chunks are built as
  above to know which parts are kept, then again with `Section.hard = (hard, rank of its kept part)` (`_strict_chunks`):
  no chunk crosses the border of a kept part, and the tiny parts merged away stay merged. `_merge_small` merges a tiny last
  group back into the previous chunk of the same part instead of into the next part. See [Parts](parts.md).
- **A cut on a page without a line** (a scan not read yet, or below the last line) belongs to the first line after it, on a
  later page; the part still starts on the cut's page (`Line.cut_at`). A part of the user's that gets no text is kept,
  empty (`_with_empty_parts`): it is in `parts` and the layout, and `part_no` stays its index in that list. So is the first
  part before a cut on unread pages (named after the title).
- **Pages of a part** (`pdf.part_ranges`): from its page to the next part's page, shared when the next part starts in the
  middle of it (`Part.top` false), the page before otherwise.
- Default names: the heading's text, the line's text for a cut in the middle of a section, and for the first part its first
  heading or the document's title. A section split by a cut keeps its heading, for the model.
- The layout lists, per page, the parts starting there (`parts`: `no`, `name`, `page`, `y`, `auto`, `top`, `aside`,
  `marked_only`). A part of the user's cut starts at the cut's `y` (`Line.cut_at`), where the preparation finds its rule.
- **Zones of interest** (0.9.0): a rule zone `important` puts the lines inside it between `<mark>` tags, like a highlight
  of the PDF; on a page read by the model, the passages circled come from `page_zones` ([Reading pages](reading.md#zones-of-interest-the-reader)):
  `kept_passages` replace the page's text, `marked` passages are highlighted in it (`highlights.mark_passage`).
  `Cut.marked_only` (`Part.marked_only`): in the part starting there, only what is circled counts. `build_sections` leaves
  out the lines that are not (`Line.circled`: in a `keep` rule zone, or a passage kept), keeps the headings for the path
  of what stays, and drops a section left with its heading alone; the lines left out are `unmarked` in the layout. Such a
  part is kept even without text (an empty part), and its pages are not "to read" (`parts.overview`).
- **The plan of the parts** (0.9.0): `Rules.auto_parts` false stops level-1 headings from starting parts; only the
  user's cuts do. Left out of the saved rules it is true (the documents of before 0.10.0); since 0.10.0 a new document
  starts with it false (`documents.NEW_RULES`): one part until the user cuts it, at its headings ("Depuis les grands
  titres", `auto_parts: true`), by a plan, or by hand. `Cut.aside` puts the part starting at that cut (page 0: the first part) **out of the plan**:
  it is chunked like the others, but "generate all" and the updates leave it alone until it is generated on request
  (`Part.aside`, `generation.left_out`). The UI writes a plan of ranges of pages as cuts at the top of their first pages,
  and cuts `aside` at the top of the pages between them.

## Calibrating
`python -m app.cli extract file.pdf --target-tokens N` prints removed lines, excluded pages, headings and chunks
([CLI](cli.md)). Unit tests build PDFs with `tests/pdf_factory.py`.
