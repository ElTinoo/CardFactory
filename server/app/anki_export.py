"""Reviewed cards → Anki notes (docs/design.md §8).

- guid: "cf-<instance>-<draft id>", deterministic: re-adding never duplicates, and two
  installations writing to one collection never collide;
- sequence: sync → add → sync, under the bridge lock (AnkiBridge.between_syncs);
- before adding, the guid is looked up: add_note() itself accepts a duplicate guid;
- after a full download, notes still `added_local` are re-added; `synced` notes missing
  from the collection were deleted by the user in Anki and are left alone;
- fields become HTML: text escaped, "- " lines as <ul><li>, other line breaks as <br>.
"""

import html
import json
import logging
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from anki.collection import Collection

from app import documents
from app.anki_bridge.bridge import AnkiBridge, find_note_by_guid
from app.config import Settings
from app.db.connection import connect

log = logging.getLogger("cardfactory.anki_export")

PURGE_AFTER_DAYS = 30
READY = ("accepted", "edited")


class ExportError(ValueError):
    """A card that cannot become a note (note type or field missing in the collection)."""


@dataclass
class SendResult:
    added: int = 0
    already_present: int = 0
    errors: list[dict] = field(default_factory=list)  # {"draft_id", "reason"}
    second_sync_error: str | None = None


# --- identity ------------------------------------------------------------------------------


def instance_id(conn: sqlite3.Connection) -> str:
    row = conn.execute("SELECT value FROM app_meta WHERE key = 'instance_id'").fetchone()
    if row:
        return row[0]
    value = secrets.token_hex(4)
    conn.execute("INSERT OR IGNORE INTO app_meta (key, value) VALUES ('instance_id', ?)", (value,))
    return conn.execute("SELECT value FROM app_meta WHERE key = 'instance_id'").fetchone()[0]


def guid_for(instance: str, draft_id: int) -> str:
    return f"cf-{instance}-{draft_id}"


# --- fields ----------------------------------------------------------------------------------


def to_html(text: str) -> str:
    """Plain text (as reviewed) → Anki field HTML. Cloze markers {{c1::…}} pass through unchanged."""
    blocks: list[tuple[str, list[str]]] = []
    for line in text.strip("\n").split("\n"):
        kind = "list" if line.lstrip().startswith("- ") else "text"
        value = line.lstrip()[2:] if kind == "list" else line
        if blocks and blocks[-1][0] == kind:
            blocks[-1][1].append(value)
        else:
            blocks.append((kind, [value]))
    out = []
    for kind, lines in blocks:
        escaped = [html.escape(v.strip() if kind == "list" else v, quote=False) for v in lines]
        out.append("<ul>" + "".join(f"<li>{v}</li>" for v in escaped) + "</ul>" if kind == "list"
                   else "<br>".join(escaped))
    return "".join(out)


def build_note(col: Collection, draft: sqlite3.Row, guid: str):
    model = col.models.by_name(draft["note_type"])
    if model is None:
        raise ExportError(f"type de note « {draft['note_type']} » absent de la collection")
    note = col.new_note(model)
    names = set(note.keys())
    for name, value in json.loads(draft["fields_json"]).items():
        if name not in names:
            raise ExportError(f"champ « {name} » absent du type de note « {draft['note_type']} »")
        note[name] = to_html(value)
    note.tags = draft["tags"].split()
    note.guid = guid
    return note


# --- database side ---------------------------------------------------------------------------


def _drafts_to_send(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute(
        "SELECT d.*, doc.deck FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " JOIN documents doc ON doc.id = c.document_id"
        " WHERE c.document_id = ? AND d.status IN ('accepted', 'edited') AND d.anki_state = 'none' ORDER BY d.id",
        (doc_id,),
    ).fetchall()


def refresh_status(conn: sqlite3.Connection, doc_id: int, now: int) -> None:
    """validated → in_anki once every kept card is synced; the original PDF may then be purged later."""
    doc = documents.get(conn, doc_id)
    if doc is None or doc["status"] != documents.VALIDATED:
        return
    waiting = conn.execute(
        "SELECT COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND d.status IN ('accepted', 'edited') AND d.anki_state != 'synced'",
        (doc_id,),
    ).fetchone()[0]
    kept = conn.execute(
        "SELECT COUNT(*) FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND d.status IN ('accepted', 'edited')",
        (doc_id,),
    ).fetchone()[0]
    if kept and not waiting:
        conn.execute(
            "UPDATE documents SET status = ?, purge_after = ? WHERE id = ?",
            (documents.IN_ANKI, now + PURGE_AFTER_DAYS * 86400, doc_id),
        )


def _add_or_find(col: Collection, draft: sqlite3.Row, guid: str) -> tuple[int, bool]:
    """(note id, added?) — a note already carrying the guid is not added again."""
    existing = find_note_by_guid(col, guid)
    if existing:
        return existing, False
    note = build_note(col, draft, guid)
    col.add_note(note, col.decks.id(draft["deck"] or "Default"))  # creates the deck if missing
    return note.id, True


def send_document(conn: sqlite3.Connection, bridge: AnkiBridge, doc_id: int, now: int, *, wait: bool = False) -> SendResult:
    instance = instance_id(conn)
    result = SendResult()

    def action(col: Collection) -> None:
        for draft in _drafts_to_send(conn, doc_id):
            guid = guid_for(instance, draft["id"])
            try:
                note_id, added = _add_or_find(col, draft, guid)
            except ExportError as exc:
                result.errors.append({"draft_id": draft["id"], "reason": str(exc)})
                continue
            # Written right away: if the app stops before the second sync, the guid check
            # above makes the next attempt safe.
            conn.execute(
                "UPDATE card_drafts SET anki_state = 'added_local', anki_guid = ?, anki_note_id = ? WHERE id = ?",
                (guid, note_id, draft["id"]),
            )
            if added:
                result.added += 1
            else:
                result.already_present += 1

    _, result.second_sync_error = bridge.between_syncs(action, wait=wait)
    refresh_status(conn, doc_id, now)
    log.info("document %d sent to Anki: %d added, %d already there, %d errors",
             doc_id, result.added, result.already_present, len(result.errors))
    return result


def pushed(col: Collection, guid: str) -> bool:
    """The note is in the collection and was sent to the server (Anki keeps usn = -1 until then)."""
    usn = col.db.scalar("SELECT usn FROM notes WHERE guid = ?", guid)
    return usn is not None and usn >= 0


def mark_synced(conn: sqlite3.Connection, col: Collection, now: int) -> int:
    """After a sync, the local additions that really reached the server become `synced`.

    A sync can report no changes while a local note is still pending: Anki skips the sync
    when both sides have the same modification time (to the second), schema included. So
    the note's own usn is checked, not just its presence.
    """
    rows = conn.execute("SELECT d.id, d.anki_guid, c.document_id FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                        " WHERE d.anki_state = 'added_local'").fetchall()
    done = [r for r in rows if pushed(col, r["anki_guid"])]
    for r in done:
        conn.execute("UPDATE card_drafts SET anki_state = 'synced' WHERE id = ?", (r["id"],))
    for doc_id in {r["document_id"] for r in done}:
        refresh_status(conn, doc_id, now)
    return len(done)


def readd_missing(conn: sqlite3.Connection, col: Collection) -> int:
    """After a full download: re-add the notes that existed only in the discarded local copy."""
    rows = conn.execute(
        "SELECT d.*, doc.deck FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " JOIN documents doc ON doc.id = c.document_id WHERE d.anki_state = 'added_local'"
    ).fetchall()
    added = 0
    for draft in rows:
        try:
            note_id, was_added = _add_or_find(col, draft, draft["anki_guid"])
        except ExportError as exc:
            log.warning("card %d could not be re-added: %s", draft["id"], exc)
            continue
        conn.execute("UPDATE card_drafts SET anki_note_id = ? WHERE id = ?", (note_id, draft["id"]))
        added += was_added
    return added


def install_hooks(bridge: AnkiBridge, settings: Settings, clock: Callable[[], int]) -> None:
    """Wire the database into the bridge's sync hooks (each hook uses its own connection)."""

    def with_conn(fn):
        def hook(col):
            conn = connect(settings.app_db_path, settings.app_db_journal_mode)
            try:
                return fn(conn, col)
            finally:
                conn.close()
        return hook

    bridge.after_full_download.append(with_conn(readd_missing))
    bridge.after_sync.append(with_conn(lambda conn, col: mark_synced(conn, col, clock())))
