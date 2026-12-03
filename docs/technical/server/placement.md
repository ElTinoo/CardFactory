---
title: Cards on the page
tags: [server, review, ui]
sources: [server/app/placement.py, server/web/static/cardpop.js]
updated: 2026-12-03
---

# Cards on the page

"Cartes" has two views: the list, and the document (`#/doc/<id>/document`, also linked from the card-by-card review). The
latter colours each passage that gave cards; hovering it (or a tap) shows them, to keep, edit or reject. A passage without colour gave nothing: that is as useful to see as the cards.

## Finding the passage — `placement.locate`
Nothing is stored. For each card, its `source_excerpt` is searched in the pages of its chunk:
- the kept lines of the page's layout (positions known), or the validated text of a page read by the model (no position: the
  range in that text), then the descriptions of the page's figures (the zone);
- on letters and digits only (`_letters`): spaces, punctuation, hyphens at the end of a line, accents, case and `<mark>` tags
  do not count;
- each piece of a cut quote ("A […] B"); a piece not found gives its longest common part, if it is most of it (`MIN_SHARE`).

`GET /api/documents/{id}/placement` → `{cards: {id: [{page, lines} | {page, ranges} | {page, zone}]}, unplaced: [id]}`.
Measured on a real document: 47 cards out of 47 placed, on 2 to 10 lines each.

Known limit: a sentence repeated in the pages of the chunk is shown at its first place.

## Showing it
`documentSection` (`app.js`). The preparation is for the text before the generation: it only links here. A passage takes the colour of the first state
of `CARD_STATES` that one of its cards is in; chips show one state only. `cardPop` (`cardpop.js`) is the panel: open while
hovering, kept by a click, at the bottom on a phone, reachable with the keyboard. The decisions go through
`PATCH /api/drafts/{id}`, with the same form as the [review](review.md) (`cardForm`, `ui.js`).
