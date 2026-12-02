"""Reviewed cards → .apkg file, to import into Anki without a sync server (docs/design.md §8).

The file is built in a temporary collection, thrown away afterwards: the user's collection copy is never opened.
Two note types of our own, "CardFactory Basic" and "CardFactory Cloze", are created there. Importing files again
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

from app.anki_export import _generated_for, guid_for, instance_id, to_html
from app.pipeline.generation import CLOZE_DELETION

log = logging.getLogger("cardfactory.anki_package")

DEFAULT_DECK = "CardFactory"
TYPES_MTIME = 1764600000  # seconds
# kind → (id, name, stock note type it is copied from)
NOTE_TYPES = {
    "standard": (1764600000001, "CardFactory Basic", "Basic"),
    "cloze": (1764600000002, "CardFactory Cloze", "Cloze"),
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


def build(conn: sqlite3.Connection, doc_id: int, now: int) -> tuple[bytes, int]:
    """(file, number of cards): every kept card of the document; they are then marked as exported."""
    rows = conn.execute(
        "SELECT d.*, doc.deck FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " JOIN documents doc ON doc.id = c.document_id"
        " WHERE c.document_id = ? AND d.status IN ('accepted', 'edited') ORDER BY c.idx, d.id", (doc_id,)).fetchall()
    if not rows:
        raise NothingToExport("aucune carte gardée à exporter")
    instance = instance_id(conn)
    with tempfile.TemporaryDirectory(prefix="apkg-") as tmp:
        path, out = Path(tmp) / "export.anki2", Path(tmp) / "export.apkg"
        _create_note_types(path)
        col = Collection(str(path))
        try:
            deck = col.decks.id(rows[0]["deck"] or DEFAULT_DECK)
            for draft in rows:
                fields = json.loads(draft["fields_json"])
                note = col.new_note(col.models.get(NotetypeId(NOTE_TYPES[_kind(conn, draft, fields)][0])))
                note.fields[0], note.fields[1] = two_sides(fields)
                note.tags = draft["tags"].split()
                note.guid = draft["anki_guid"] or guid_for(instance, draft["id"])
                col.add_note(note, deck)
                col.db.execute("UPDATE notes SET mod = ? WHERE id = ?", draft["reviewed_at"] or now, note.id)
            col.export_anki_package(
                out_path=str(out), limit=DeckIdLimit(deck),
                options=ExportAnkiPackageOptions(with_scheduling=False, with_deck_configs=False, with_media=False,
                                                 legacy=False))
        finally:
            col.close()
        data = out.read_bytes()
    conn.executemany(  # unless the card changed meanwhile
        "UPDATE card_drafts SET exported_at = ? WHERE id = ? AND fields_json = ? AND tags = ?"
        " AND status IN ('accepted', 'edited')",
        [(now, d["id"], d["fields_json"], d["tags"]) for d in rows])
    log.info("document %d: %d card(s) exported to a file", doc_id, len(rows))
    return data, len(rows)
