---
title: Figures with hidden labels
tags: [server, anki, ui]
sources: [server/app/occlusion.py, server/app/db/migrations/0017_occlusions.sql, server/web/static/masks.js, prompts/occlusion/]
updated: 2026-12-03
---

# Figures with hidden labels (Image Occlusion)

The user draws a zone around a figure ("Cacher les étiquettes" in the preparation); the vision model proposes one mask per
label; the user corrects and validates them. **One figure = one note, one mask = one card.** Validating the masks is the
review: these cards do not go through the [review](review.md) screen.

## A table of its own
`occlusions` refers to a document and a page, not to chunks or `card_drafts`. A photo without any text can therefore have
cards, a document already generated too, and chunking again changes nothing. Only the purge of the PDF locks it: the image
is rendered from it. The primary key is `AUTOINCREMENT`, since it is part of the note's guid.

## Locating the labels
1. `create` keeps the zone inside the page and `locate` queues an `ocr` job with `jobs.occlusion_id`. Its `document_id`
   stays NULL, so that the page readings (counts, generation refused while reading) ignore it. Any worker that reads pages
   can do it. The image is attached at lease time, like the others ([Reading pages](reading.md)).
2. `masks_from` converts the answer (`bbox_2d`, 0 to 1000). Labels not `worth` a card (title, graduations) are left out,
   unless there is nothing else.
3. `_snap`: where the PDF has text, its exact box replaces the model's (the boxes are in the job's context, from
   `text_boxes`); a line much larger than the label is ignored. Else the model's box gets a margin (`MODEL_MARGIN`).

The model, the editor and Anki use the same rendered image: masks are fractions of it. `save` drops a running search, checks
the masks, and gives the document the default profile's deck if it has none.

Known limit: in a dense block of text, a mask can leave a character visible. The user checks.

## Sending
- `occlusion_text` writes Anki's notation, e.g. `{{c1::image-occlusion:rect:left=0.1000:…:oi=1}}`. `oi=1` (`hide_all`) also
  hides the other labels on the question.
- [Anki export](anki-export.md): `build_occlusion_note` uses the collection's own type of stock kind 6, whatever its name,
  with its fields found by tag. The app **never creates it**: without one, the figure is set aside and the message says how
  to add it in Anki Desktop.
- **Image**: `cf-<instance>-f<id>.jpg` in the media folder. `push_images` (`after_sync` hook) sends it once the note is
  added, through `AnkiBridge.sync_media`. Anki cannot send a single file: the first time, all the media of the collection
  are downloaded to the app's copy. It only runs when a figure waits for it. A failure leaves `media_synced = 0`, retried
  at the next sync; the document becomes `in_anki` (hence purgeable) only once the images are sent.
- [Anki package](anki-package.md): type "CardFactory Image Occlusion", image included.

A figure added to Anki can no longer change here. Figures count as kept cards, one per mask, on the home page and the
document card.

## The editor — `static/masks.js`
`maskEditor({src, alt, masks, disabled, onchange})` edits `masks` in place: move, resize by the corner, "Ajouter des caches"
to draw, Delete. Keyboard: arrows move, Shift+arrows resize, Alt for small steps. On a touch screen the page still scrolls
over the image, except on a mask or while adding. Unsaved changes are kept in `maskDrafts` (`app.js`) from one section to
another.
