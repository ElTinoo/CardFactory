"""Reviewed cards → .apkg file, to import into Anki without a sync server (docs/design.md §8).

The file is built in a temporary collection, thrown away afterwards: the user's collection copy is never opened.
Note types of our own, "CardFactory Basic", "CardFactory Cloze" and "CardFactory Image Occlusion", are created there. Importing files again
and again must neither duplicate nor overwrite, which relies on:
- the notes' guid, the same as with the sync ("cf-<instance>-<draft id>");
- FIXED ids for the note types AND their fields and templates: with random field ids, Anki sees another schema
  and creates "CardFactory Basic+" at the second import. Never change these ids nor the fields;
- a fixed, old modification time for the note types: a style changed by the user in Anki is kept;
- each note's modification time = its last review: a card edited later in Anki is not overwritten.
"""

import json
import logging
import sqlite3
import tempfile
from pathlib import Path

from anki.collection import Collection, DeckIdLimit, ExportAnkiPackageOptions
from anki.models import NotetypeId

from app import documents, occlusion
from app.anki_export import (ExportError, _generated_for, _write_image, build_occlusion_note, guid_for, instance_id, to_html,
                              with_image, write_figure)
from app.config import Settings
from app.pipeline.generation import CLOZE_DELETION

log = logging.getLogger("cardfactory.anki_package")

DEFAULT_DECK = "CardFactory"
TYPES_MTIME = 1764600000  # seconds
# kind → (id, name, stock note type it is copied from)
NOTE_TYPES = {
    "standard": (1764600000001, "CardFactory Basic", "Basic"),
    "cloze": (1764600000002, "CardFactory Cloze", "Cloze"),
    "occlusion": (1764600000003, "CardFactory Image Occlusion", "Image Occlusion"),
}


class NothingToExport(ValueError):
    pass


def _create_note_types(path: Path) -> None:
    col = Collection(str(path))
    try:
        for type_id, name, stock in NOTE_TYPES.values():
            model = col.models.copy(col.models.by_name(stock), add=False)
            model["name"] = name
            for i, f in enumerate(model["flds"]):
                f["id"] = type_id * 10 + i
            for i, t in enumerate(model["tmpls"]):
                t["id"] = type_id * 10 + 50 + i
            col.models.add_dict(model)
            given = col.models.by_name(name)["id"]  # Anki picks the id: replaced by ours
            col.db.execute("UPDATE notetypes SET id = ?, mtime_secs = ? WHERE id = ?", type_id, TYPES_MTIME, given)
            for table in ("fields", "templates"):
                col.db.execute(f"UPDATE {table} SET ntid = ? WHERE ntid = ?", type_id, given)
    finally:
        col.close()  # reopened by the caller, so that Anki reads the new ids


def _kind(conn: sqlite3.Connection, draft: sqlite3.Row, fields: dict[str, str]) -> str:
    generated = _generated_for(conn, draft)
    if generated:
        return generated["kind"]
    return "cloze" if CLOZE_DELETION.search(next(iter(fields.values()), "")) else "standard"


def two_sides(fields: dict[str, str]) -> tuple[str, str]:
    """Any note type onto two fields (HTML): the first one, then the others; from the third on, with their name."""
    items = list(fields.items())
    rest = [to_html(value) if i == 0 else f"{to_html(name)} : {to_html(value)}"
            for i, (name, value) in enumerate(items[1:]) if value.strip()]
    return to_html(items[0][1]), "<br><br>".join(rest)


def build(conn: sqlite3.Connection, doc_id: int, settings: Settings, now: int) -> tuple[bytes, int]:
    """(file, number of cards): every kept card and validated figure of the document; they are then marked as exported."""
    rows = conn.execute(
        f"SELECT d.*, {documents.CARD_DECK} FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " JOIN documents doc ON doc.id = c.document_id"
        " WHERE c.document_id = ? AND d.status IN ('accepted', 'edited') ORDER BY c.idx, d.id", (doc_id,)).fetchall()
    # Once the PDF is purged there is no image any more; the figures are in Anki (that is why it was purged).
    purged = bool(documents.get(conn, doc_id)["purged_at"])
    figures = [] if purged else occlusion.to_send(conn, doc_id)
    with_images = bool(figures)
    if not rows and not figures:
        raise NothingToExport("aucune carte gardée à exporter")
    instance = instance_id(conn)
    with tempfile.TemporaryDirectory(prefix="apkg-") as tmp:
        path, out = Path(tmp) / "export.anki2", Path(tmp) / "export.apkg"
        _create_note_types(path)
        col = Collection(str(path))
        try:
            deck = col.decks.id(documents.get(conn, doc_id)["deck"] or DEFAULT_DECK)
            for draft in rows:
                fields = json.loads(draft["fields_json"])
                note = col.new_note(col.models.get(NotetypeId(NOTE_TYPES[_kind(conn, draft, fields)][0])))
                note.fields[0], note.fields[1] = two_sides(fields)
                if draft["zone_id"] and not purged:  # once purged, the cards are in Anki with their image
                    try:
                        image = write_figure(col, conn, settings, draft["zone_id"], instance)
                    except ExportError as exc:
                        raise NothingToExport(f"carte « {next(iter(fields.values()), '')[:60]} » : {exc}") from None
                    note.fields[1] = with_image(note.fields[1], image)
                    with_images = True
                note.tags = draft["tags"].split()
                note.guid = draft["anki_guid"] or guid_for(instance, draft["id"])
                col.add_note(note, col.decks.id(draft["deck"] or DEFAULT_DECK))  # its part's sub-deck, maybe
                col.db.execute("UPDATE notes SET mod = ? WHERE id = ?", draft["reviewed_at"] or now, note.id)
            for row in figures:
                name = occlusion.image_name(instance, row["id"])
                try:
                    _write_image(col, settings, row, name)
                except ExportError as exc:
                    raise NothingToExport(f"schéma p. {row['page_no']} : {exc}") from None
                note = build_occlusion_note(col, row, occlusion.guid_for(instance, row["id"]),
                                            col.models.get(NotetypeId(NOTE_TYPES["occlusion"][0])), name)
                col.add_note(note, deck)
                col.db.execute("UPDATE notes SET mod = ? WHERE id = ?", row["updated_at"], note.id)
            col.export_anki_package(
                out_path=str(out), limit=DeckIdLimit(deck),  # with its sub-decks
                options=ExportAnkiPackageOptions(with_scheduling=False, with_deck_configs=False, with_media=with_images,
                                                 legacy=False))
        finally:
            col.close()
        data = out.read_bytes()
    conn.executemany(  # unless the card changed meanwhile
        "UPDATE card_drafts SET exported_at = ? WHERE id = ? AND fields_json = ? AND tags = ? AND zone_id IS ?"
        " AND status IN ('accepted', 'edited')",
        [(now, d["id"], d["fields_json"], d["tags"], d["zone_id"]) for d in rows])
    conn.executemany("UPDATE occlusions SET exported_at = ? WHERE id = ? AND updated_at = ? AND validated = 1",
                     [(now, f["id"], f["updated_at"]) for f in figures])
    count = len(rows) + sum(len(json.loads(f["masks_json"])) for f in figures)
    log.info("document %d: %d card(s) exported to a file", doc_id, count)
    return data, count
