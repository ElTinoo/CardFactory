---
title: Anki export
tags: [server, anki]
sources: [server/app/anki_export.py, server/app/api/anki.py]
updated: 2026-12-06
---

# Anki export

`server/app/anki_export.py` turns kept drafts (`accepted`, `edited`) into notes of the [collection copy](anki-bridge.md).

## Identity
- `instance_id(conn)`: 8 hex chars created once in `app_meta` (`INSERT OR IGNORE`, so concurrent first calls agree).
  A restored database keeps it.
- `guid_for(instance, draft_id)` = **`cf-<instance>-<draft_id>`**: deterministic, so re-adding never duplicates, and
  two installations (development, production) writing to one collection never collide.
- card ids only go up (`documents.next_draft_id`, high-water mark `app_meta.last_draft_id`): SQLite would reuse the
  ids of a deleted document, whose notes may still be in Anki under the same guid.
- Figures with hidden labels: `cf-<instance>-f<occlusion_id>` ([Figures with hidden labels](occlusion.md)).

## Sending a document — `send_document(conn, bridge, doc_id, now)`
`POST /api/documents/{id}/send-to-anki`. Inside `bridge.between_syncs` (sync → action → sync, one lock):
for each draft with status `accepted`/`edited` and `anki_state` `none` **or `added_local`** (added to the copy but never
pushed: it may be missing from it, e.g. after a refused sync; the GUID check makes it safe):
1. `_add_or_find`: `find_note_by_guid` first; if absent, `build_note` and `col.add_note(note, col.decks.id(deck))`
   (the deck is the document's, or its part's sub-deck `deck::part` when `documents.subdecks` is on: `documents.CARD_DECK`;
   created if missing; a deck is not a note type; a filtered deck is refused, because Anki would put the
   cards in "Default"). Cards already in Anki are never moved when the document's deck changes;
2. **immediately** write `anki_state = 'added_local'`, `anki_guid`, `anki_note_id`, so a stop before the second sync
   is harmless (the GUID check makes the next attempt safe).

`ExportError` (note type or field missing from the collection) sets that card aside in `errors[]`; others go on.
Returns `SendResult(added, already_present, errors, second_sync_error)`; then `refresh_status`.

## Fields — `build_note`, `to_html`
`_target_model`: the note type **by name**; if it is missing (renamed, or another language: "Basic" / "Basique"),
the **unique** note type of the collection with the same stock kind as the one recorded in the job context
(`_generated_for`); no context or several candidates → `ExportError`. When the name differs, `_map_fields` keeps the
fields of the same name and maps the others **in order** onto the remaining ones (Front, Back → Recto, Verso).
Every resulting field must exist in the note type. Values go
through `to_html(text)`: consecutive `- ` lines → `<ul><li>…</li></ul>`, other lines joined with `<br>`, everything
HTML-escaped (`quote=False`), Cloze markers `{{c1::…}}` left intact. Tags = `draft.tags.split()`.

**A card's figure** (`card_drafts.zone_id`, [Generation](generation.md#figures-on-cards-appfigurespy)): `write_figure`
puts the image in the collection's media folder (`cf-<instance>-z<zone>.jpg`, one file per figure, whatever the number
of cards; the name Anki returns is used), then `with_image` adds `<br><img src="…">` to the **answer field**
(`answer_field`: the second field of the note type, Back or Back Extra, whatever their names). The tag is built by the
server; the model never writes HTML. An image that cannot be drawn (PDF gone) → `ExportError` for that card, which
says to remove the figure to send it without.

## Sync hooks — `install_hooks(bridge, settings, clock)`
Each hook opens its own database connection:
- **`after_sync` → `mark_synced`**: every `added_local` draft whose note is **pushed** becomes `synced`, then the
  document status is refreshed. `pushed(col, guid)` = the note exists and its `usn >= 0` (Anki keeps `-1` until it
  has sent it). Presence alone is not enough: see the same-second pitfall in [Anki bridge](anki-bridge.md).
- **`after_sync` → `push_images`**: the images of the [figures](occlusion.md) and of the cards' figures added and not
  sent yet (`card_drafts.figure_media_synced`), in one media sync.
- **`after_full_download` → `readd_missing`**: the downloaded collection replaced the copy; drafts still
  `added_local` (never pushed) are re-added with their GUID (`_add_or_find`), `anki_note_id` updated. Returns the
  number added; the bridge then syncs again. `synced` drafts missing from the collection are **not** re-added: the
  user deleted them in Anki.

## Removing a document's notes — `remove_document_notes(conn, bridge, doc_id)`
Only on the user's explicit choice when deleting a document (`DELETE /documents/{id}?anki=true`). The notes are found
by the GUIDs of the document's drafts (so only notes this app added for this document), removed with
`col.remove_notes` inside `between_syncs`, and the removal reaches every device with the next syncs. This is the only
place where the app deletes anything from the collection.

## Document status — `refresh_status(conn, doc_id, now)`
`validated` → `in_anki` when the document has at least one kept card (or validated figure) and all of them are `synced`,
images included (the cards' figures too: until then the PDF, hence the image, is kept);
`purge_after = now + 30 days` (`PURGE_AFTER_DAYS`). See [Operations](operations.md) for the purge.
