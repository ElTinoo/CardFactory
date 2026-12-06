---
title: Anki package
tags: [server, anki]
sources: [server/app/anki_package.py, server/app/api/anki.py, server/app/db/migrations/0015_apkg.sql]
updated: 2026-12-06
---

# Anki package

`server/app/anki_package.py` writes the kept cards of a document into an `.apkg` file, for people without the
self-hosted sync server. The other way is the [Anki export](anki-export.md) through the sync.

## Generating without a collection
`available_note_types` (`api/generation.py`) answers the note types of the [collection copy](anki-bridge.md). When
there is none **and** the sync is not configured, it answers `profiles.DEFAULT_NOTE_TYPES` (Basic, Cloze). With a
configured sync and no copy yet, generation is still refused: the user's real note types are needed.

## The file
`build` creates a collection in a temporary directory, adds the notes, exports the deck, and deletes everything. The
user's copy is never opened, so neither the bridge nor its lock is involved.

| What | Why |
|---|---|
| guid `cf-<instance>-<draft id>`, as with the sync | importing again finds the note |
| fixed ids for the note types, **their fields and their templates** | with random field ids, Anki sees another schema and adds "CardFactory Basic+" |
| note types dated `TYPES_MTIME` (old) | a style changed by the user in Anki is kept |
| note dated `reviewed_at` | with "update if newer" (Anki's default), the latest edit wins |
| type "CardFactory Image Occlusion" (`originalStockKind` 6), media included | [figures with hidden labels](occlusion.md); Anki offers its own mask editor; left out once the PDF is purged |
| a card's figure under its answer (`with_image`), media included | as with the sync ([Anki export](anki-export.md)); a card changing figure is to export again (`exported_at` cleared); left out once the PDF is purged |

**Never change the ids, the fields or the templates** of these types: already imported files would no longer match.
A card generated for another note type goes to one of the two by its kind; `two_sides` puts its first field in front
and the others behind, with their name from the third field on.

The file is named after the document's title, without accents (`Les_marees.apkg`).

The format is the current one (`legacy=False`): Anki 2.1.50 or later.

## Tracking
`card_drafts.exported_at` is set by the export and cleared when the card changes (`review.apply`). The UI derives
"Exporté" from it: the document stays `validated`, since nothing proves the import, and its PDF is not purged.
With one sub-deck per part (`documents.subdecks`), each card goes to `deck::part`; the exported deck takes its
sub-decks along. Changing the document's deck does not move the cards already imported: Anki keeps existing cards where they are.
A card rejected after an export is missing from the next file, but stays in Anki if it was imported.
