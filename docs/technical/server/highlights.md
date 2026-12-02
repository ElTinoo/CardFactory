---
title: Highlighted passages
tags: [server, generation, pdf]
sources: [server/app/highlights.py, server/app/pipeline/pdf.py, server/app/pipeline/generation.py, prompts/highlight/, prompts/highlight-cards/, prompts/ocr/]
updated: 2026-12-03
---

# Highlighted passages

What the learner highlighted is never dropped by the selection, and gets a high importance. The rest of the page
follows the usual rules. Reasons and measures: [`design.md` §7](../../design.md#7-generation-pipeline).

## In the text
A chunk's text holds the passages between `<mark>` and `</mark>`: no column, no table. They come from
- **the PDF**: `highlighted_areas` reads the Highlight, Underline and Squiggly annotations; a word is marked when at least
  half of its characters are under one. The positions live in `Line.marks`, so that no rule on the text (headings,
  repeated lines, lists) sees them, then as one private-use character each until the chunk is written;
- **a page read by the vision model** ([Reading pages](reading.md)): the prompt asks for the tags, and the user can
  add or remove them in the text to validate.

A highlighted heading is not marked. A page with highlights is never taken for a table of contents. A document chunked
before this version must be chunked again. **Not seen**: coloured boxes drawn in the page (a highlight made in Word,
then exported) and freehand strokes; reading the page with the model is the way around.

## In the generation — `app/highlights.py`
`passages(text)` gives each passage, its sentence and its position in words; `Highlights.touched(excerpt, statement)`
says which ones a fact comes from: its quote shares three words with them, or the fact states 80 % of their words.

| Step | Highlighted passage |
|---|---|
| Prompt of the first pass | `prompts/highlight/` (last file by name), only when the chunk has one: the other requests are unchanged |
| `validate_facts` | importance at least 4; a passage without any fact becomes one (its sentence) |
| `select_facts` | kept whatever the profile's threshold |
| Prompt of the second pass | the exact words under each fact, and `prompts/highlight-cards/`: each must be what a card asks for |
| `validate_cards` | its cards come first, and the limit per chunk never cuts them |

With the `single` strategy, importance, threshold and limit work the same, but a passage the model forgot is not added.
