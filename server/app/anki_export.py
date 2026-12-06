"""Reviewed cards → Anki notes (docs/design.md §8).

- guid: "cf-<instance>-<draft id>", deterministic: re-adding never duplicates, and two
  installations writing to one collection never collide;
- sequence: sync → add → sync, under the bridge lock (AnkiBridge.between_syncs);
- before adding, the guid is looked up: add_note() itself accepts a duplicate guid;
- after a full download, notes still `added_local` are re-added; `synced` notes missing
  from the collection were deleted by the user in Anki and are left alone;
- a card with a figure (app/figures.py) gets its image under the answer, in its answer field; the image goes through
  Anki's media sync like those of the figures with hidden labels;
- a figure with hidden labels (app/occlusion.py) becomes one note of the collection's "Image Occlusion" type; its image
  goes through Anki's media sync, right after the sync that sent the note;
- fields become HTML: text escaped, "- " lines as <ul><li>, other line breaks as <br>;
- a note type missing under its name (renamed, or another language: "Basic" / "Basique") is found again
  by its stock kind, recorded in the job context, and the fields are mapped in order (Front → Recto).
"""

import html
import json
import logging
import secrets
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass, field

from anki.collection import Collection

from app import documents, figures, occlusion
from app.anki_bridge.bridge import IMAGE_OCCLUSION_KIND, AnkiBridge, AnkiError, find_note_by_guid, users_types
from app.config import Settings
from app.db.connection import connect
from app.pipeline.render import RenderError

log = logging.getLogger("cardfactory.anki_export")

PURGE_AFTER_DAYS = 30
READY = ("accepted", "edited")


class ExportError(ValueError):
    """A card that cannot become a note (note type or field missing in the collection)."""


@dataclass
class SendResult:
    added: int = 0
    already_present: int = 0
    errors: list[dict] = field(default_factory=list)  # {"draft_id" or "occlusion_id", "reason"}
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


def _generated_for(conn: sqlite3.Connection | None, draft: sqlite3.Row) -> dict | None:
    """The note type the card was generated for, as recorded in its job's context (with its stock kind)."""
    if conn is None or draft["job_id"] is None:
        return None
    row = conn.execute("SELECT context_json FROM jobs WHERE id = ?", (draft["job_id"],)).fetchone()
    if row is None or not row["context_json"]:
        return None
    return next((n for n in json.loads(row["context_json"]).get("note_types", []) if n["name"] == draft["note_type"]),
                None)


def _of_kind(col: Collection, kind: int) -> list[dict]:
    """The collection's note types of this stock kind: the user's, not those added by importing our .apkg files."""
    found = [m for m in (col.models.get(e.id) for e in col.models.all_names_and_ids())
             if int(m.get("originalStockKind") or 0) == kind]
    return users_types(found, lambda m: (m["id"], m["name"]))


def _target_model(col: Collection, conn: sqlite3.Connection | None, draft: sqlite3.Row) -> dict:
    """By name; else the unique note type of the collection with the same stock kind (Basic → Basique)."""
    model = col.models.by_name(draft["note_type"])
    if model is not None:
        return model
    missing = f"type de note « {draft['note_type']} » absent de la collection"
    generated = _generated_for(conn, draft)
    kind = (generated or {}).get("stock_kind") or 0
    if not kind:
        raise ExportError(missing)
    candidates = _of_kind(col, kind)
    if len(candidates) != 1:
        found = ", ".join(f"« {m['name']} »" for m in candidates) or "aucun type du même modèle d'origine"
        raise ExportError(f"{missing} ({found})")
    return candidates[0]


def _map_fields(fields: dict[str, str], targets: list[str], note_type: str) -> dict[str, str]:
    """Same names first; the others in order onto the target's remaining fields (Front, Back → Recto, Verso)."""
    out = {name: value for name, value in fields.items() if name in targets}
    unmatched = [name for name in fields if name not in targets]
    free = [name for name in targets if name not in fields]
    if len(unmatched) > len(free):
        raise ExportError(f"champ « {unmatched[len(free)]} » absent du type de note « {note_type} »")
    out.update({target: fields[name] for name, target in zip(unmatched, free)})
    return out


def with_image(html_text: str, image: str) -> str:
    """The answer, then the figure under it. The tag is ours: the model never writes HTML."""
    tag = f'<img src="{html.escape(image, quote=True)}">'
    return f"{html_text}<br>{tag}" if html_text else tag


def answer_field(names: list[str]) -> str:
    """Basic: Back; Cloze: Back Extra; whatever their names (another language): the second field."""
    return names[1] if len(names) > 1 else names[0]


def write_figure(col: Collection, conn: sqlite3.Connection, settings: Settings, zone_id: int, instance: str) -> str:
    """The card's figure in the collection's media folder; its name there."""
    row = conn.execute("SELECT z.*, doc.sha256 FROM page_zones z JOIN documents doc ON doc.id = z.document_id"
                       " WHERE z.id = ?", (zone_id,)).fetchone()
    if row is None:
        raise ExportError("schéma de la carte introuvable")
    try:
        return col.media.write_data(figures.image_name(instance, zone_id),  # no copy when already there
                                    figures.image_file(settings, row["sha256"], row).read_bytes())
    except (RenderError, OSError) as exc:
        raise ExportError(f"image du schéma indisponible : {exc} (retirez le schéma pour envoyer la carte sans)") from None


def build_note(col: Collection, draft: sqlite3.Row, guid: str, conn: sqlite3.Connection | None = None,
               image: str | None = None):
    model = _target_model(col, conn, draft)
    note = col.new_note(model)
    fields = json.loads(draft["fields_json"])
    if model["name"] != draft["note_type"]:
        log.info("card %d: note type « %s » found as « %s »", draft["id"], draft["note_type"], model["name"])
        fields = _map_fields(fields, list(note.keys()), model["name"])
    names = set(note.keys())
    for name, value in fields.items():
        if name not in names:
            raise ExportError(f"champ « {name} » absent du type de note « {draft['note_type']} »")
        note[name] = to_html(value)
    if image:
        answer = answer_field(list(note.keys()))
        note[answer] = with_image(note[answer], image)
    note.tags = draft["tags"].split()
    note.guid = guid
    return note


# --- figures with hidden labels ------------------------------------------------------------------

NO_OCCLUSION_TYPE = ("votre collection n'a pas le type de note « Image Occlusion » : dans Anki Desktop, Outils → Gérer les types"
                     " de notes → Ajouter → « Image Occlusion », puis synchronisez")


def _occlusion_model(col: Collection) -> dict:
    """The collection's own Image Occlusion type, whatever its name; the app never creates it."""
    found = _of_kind(col, IMAGE_OCCLUSION_KIND)
    if not found:
        raise ExportError(NO_OCCLUSION_TYPE)
    return next((m for m in found if m["name"] == "Image Occlusion"), found[0])


def build_occlusion_note(col: Collection, row: sqlite3.Row, guid: str, model: dict, image: str):
    """`image`: its name in the media folder. The fields are found by their tag: their names depend on the language."""
    note = col.new_note(model)
    by_tag = {f.get("tag"): f["ord"] for f in model["flds"] if f.get("tag") is not None}
    values = (occlusion.occlusion_text(json.loads(row["masks_json"]), bool(row["hide_all"])),
              f'<img src="{image}">', to_html(row["title"]), to_html(occlusion.source(row)))
    for tag, value in enumerate(values):  # 0 occlusion, 1 image, 2 header, 3 back extra
        position = by_tag.get(tag, tag)
        if position >= len(note.fields):
            raise ExportError(f"type de note « {model['name']} » modifié : champ manquant")
        note.fields[position] = value
    note.tags = occlusion.tags(row)
    note.guid = guid
    return note


def _write_image(col: Collection, settings: Settings, row: sqlite3.Row, name: str) -> None:
    try:
        col.media.write_data(name, occlusion.image_file(settings, row).read_bytes())  # no copy when already there
    except (RenderError, OSError) as exc:
        raise ExportError(f"image du schéma indisponible : {exc}") from None


def _add_or_find_occlusion(col: Collection, settings: Settings, row: sqlite3.Row, instance: str) -> tuple[int, bool]:
    guid = occlusion.guid_for(instance, row["id"])
    existing = find_note_by_guid(col, guid)
    if existing:
        return existing, False
    name = occlusion.image_name(instance, row["id"])
    note = build_occlusion_note(col, row, guid, _occlusion_model(col), name)
    _write_image(col, settings, row, name)
    deck = _deck(col, row["deck"])
    col.add_note(note, deck)
    return note.id, True


_OCCLUSION_ROWS = ("SELECT o.*, d.deck, d.sha256, COALESCE(d.title, d.filename) AS doc_title"
                   " FROM occlusions o JOIN documents d ON d.id = o.document_id WHERE ")


_CARD_FIGURES = ("SELECT d.id, d.zone_id, c.document_id FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                 " WHERE d.anki_state != 'none' AND d.zone_id IS NOT NULL AND d.figure_media_synced = 0")


def push_images(conn: sqlite3.Connection, bridge: AnkiBridge, col: Collection, now: int) -> None:
    """After a sync: send the images of the notes already added. A failure does not undo the sync: tried again at the next one."""
    rows = conn.execute(_OCCLUSION_ROWS + "o.anki_state != 'none' AND o.media_synced = 0").fetchall()
    cards = conn.execute(_CARD_FIGURES).fetchall()
    if not rows and not cards:
        bridge.status.media_error = None
        return
    instance = instance_id(conn)
    ready, ready_cards = [], []
    for card in cards:
        try:  # again, as for the figures below
            write_figure(col, conn, bridge.settings, card["zone_id"], instance)
            ready_cards.append(card)
        except ExportError as exc:
            log.warning("card %d: %s", card["id"], exc)
    for row in rows:
        try:  # again: the copy may have been dropped (anki-reset) since the note was added
            _write_image(col, bridge.settings, row, occlusion.image_name(instance, row["id"]))
            ready.append(row)
        except ExportError as exc:
            log.warning("figure %d: %s", row["id"], exc)
    try:
        bridge.sync_media(col)
    except AnkiError as exc:
        bridge.status.media_error = str(exc)
        log.warning("%s", exc)
        return
    bridge.status.media_error = None
    for row in ready:
        conn.execute("UPDATE occlusions SET media_synced = 1 WHERE id = ?", (row["id"],))
    for card in ready_cards:
        conn.execute("UPDATE card_drafts SET figure_media_synced = 1 WHERE id = ? AND zone_id = ?", (card["id"], card["zone_id"]))
    for doc_id in {r["document_id"] for r in [*ready, *ready_cards]}:
        refresh_status(conn, doc_id, now, bridge.settings.purge_after_days)


# --- database side ---------------------------------------------------------------------------


def _drafts_to_send(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    """Kept cards not in Anki yet, and those added locally but never pushed (they may be missing from the copy)."""
    return conn.execute(
        f"SELECT d.*, {documents.CARD_DECK} FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " JOIN documents doc ON doc.id = c.document_id"
        " WHERE c.document_id = ? AND d.status IN ('accepted', 'edited') AND d.anki_state IN ('none', 'added_local')"
        " ORDER BY d.id",
        (doc_id,),
    ).fetchall()


def refresh_status(conn: sqlite3.Connection, doc_id: int, now: int, purge_days: int = PURGE_AFTER_DAYS) -> None:
    """validated → in_anki once every kept card is synced; the original PDF may then be purged later."""
    doc = documents.get(conn, doc_id)
    if doc is None or doc["status"] != documents.VALIDATED:
        return
    kept, waiting = conn.execute(
        "SELECT COUNT(*), COUNT(*) FILTER (WHERE d.anki_state != 'synced' OR (d.zone_id IS NOT NULL AND d.figure_media_synced = 0))"
        " FROM card_drafts d JOIN chunks c"
        " ON c.id = d.chunk_id WHERE c.document_id = ? AND d.status IN ('accepted', 'edited')", (doc_id,)).fetchone()
    figures, figures_waiting = conn.execute(
        f"SELECT COUNT(*), COUNT(*) FILTER (WHERE {occlusion.WAITING}) FROM occlusions"
        " WHERE document_id = ? AND validated = 1", (doc_id,)).fetchone()
    kept, waiting = kept + figures, waiting + figures_waiting
    if kept and not waiting:
        conn.execute(
            "UPDATE documents SET status = ?, purge_after = ? WHERE id = ?",
            (documents.IN_ANKI, now + purge_days * 86400, doc_id),
        )


def _deck(col: Collection, name: str | None) -> int:
    deck = col.decks.id(name or "Default")  # created if missing
    if col.decks.is_filtered(deck):  # Anki would silently put the cards in "Default"
        raise ExportError(f"« {name} » est un paquet filtré : choisissez un autre paquet")
    return deck


def _add_or_find(col: Collection, draft: sqlite3.Row, guid: str, conn: sqlite3.Connection, settings: Settings,
                 instance: str) -> tuple[int, bool]:
    """(note id, added?) — a note already carrying the guid is not added again."""
    existing = find_note_by_guid(col, guid)
    if existing:
        return existing, False
    image = write_figure(col, conn, settings, draft["zone_id"], instance) if draft["zone_id"] else None
    note = build_note(col, draft, guid, conn, image)
    col.add_note(note, _deck(col, draft["deck"]))
    return note.id, True


def send_document(conn: sqlite3.Connection, bridge: AnkiBridge, doc_id: int, now: int, *, wait: bool = False) -> SendResult:
    instance = instance_id(conn)
    result = SendResult()

    def action(col: Collection) -> None:
        for draft in _drafts_to_send(conn, doc_id):
            guid = draft["anki_guid"] or guid_for(instance, draft["id"])
            try:
                note_id, added = _add_or_find(col, draft, guid, conn, bridge.settings, instance)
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
        for row in conn.execute(_OCCLUSION_ROWS + "o.document_id = ? AND o.validated = 1"
                                " AND o.anki_state IN ('none', 'added_local') ORDER BY o.id", (doc_id,)).fetchall():
            cards = len(json.loads(row["masks_json"]))
            try:
                note_id, added = _add_or_find_occlusion(col, bridge.settings, row, instance)
            except ExportError as exc:
                result.errors.append({"occlusion_id": row["id"], "reason": str(exc)})
                continue
            conn.execute("UPDATE occlusions SET anki_state = 'added_local', anki_guid = ?, anki_note_id = ? WHERE id = ?",
                         (occlusion.guid_for(instance, row["id"]), note_id, row["id"]))
            if added:
                result.added += cards
            else:
                result.already_present += cards

    _, result.second_sync_error = bridge.between_syncs(action, wait=wait)
    if not result.second_sync_error and (
            conn.execute("SELECT 1 FROM occlusions WHERE document_id = ? AND anki_state != 'none' AND media_synced = 0",
                         (doc_id,)).fetchone()
            or conn.execute(_CARD_FIGURES + " AND c.document_id = ?", (doc_id,)).fetchone()):
        result.second_sync_error = bridge.status.media_error or "images des schémas pas encore envoyées"
    refresh_status(conn, doc_id, now, bridge.settings.purge_after_days)
    log.info("document %d sent to Anki: %d added, %d already there, %d errors",
             doc_id, result.added, result.already_present, len(result.errors))
    return result


def remove_document_notes(conn: sqlite3.Connection, bridge: AnkiBridge, doc_id: int, *, wait: bool = False) -> int:
    """Delete from Anki the notes this app added for a document (only on the user's explicit request,
    when deleting the document). Found by their guid; sync → remove → sync. Returns how many were removed."""
    guids = [r[0] for r in conn.execute(
        "SELECT d.anki_guid FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " WHERE c.document_id = ? AND d.anki_guid IS NOT NULL"
        " UNION ALL SELECT anki_guid FROM occlusions WHERE document_id = ? AND anki_guid IS NOT NULL", (doc_id, doc_id))]
    if not guids:
        return 0

    def action(col: Collection) -> int:
        ids = [nid for nid in (find_note_by_guid(col, g) for g in guids) if nid]
        if ids:
            col.remove_notes(ids)
        return len(ids)

    removed, second_sync_error = bridge.between_syncs(action, wait=wait)
    if second_sync_error:
        log.warning("document %d: %d note(s) removed locally, pushed at the next sync (%s)", doc_id, removed, second_sync_error)
    log.info("document %d: %d note(s) removed from Anki", doc_id, removed)
    return removed


def pushed(col: Collection, guid: str) -> bool:
    """The note is in the collection and was sent to the server (Anki keeps usn = -1 until then)."""
    usn = col.db.scalar("SELECT usn FROM notes WHERE guid = ?", guid)
    return usn is not None and usn >= 0


def mark_synced(conn: sqlite3.Connection, col: Collection, now: int, purge_days: int = PURGE_AFTER_DAYS) -> int:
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
    figures = [r for r in conn.execute("SELECT id, anki_guid, document_id FROM occlusions WHERE anki_state = 'added_local'")
               .fetchall() if pushed(col, r["anki_guid"])]
    for r in figures:
        conn.execute("UPDATE occlusions SET anki_state = 'synced' WHERE id = ?", (r["id"],))
    for doc_id in {r["document_id"] for r in [*done, *figures]}:
        refresh_status(conn, doc_id, now, purge_days)
    return len(done) + len(figures)


def readd_missing(conn: sqlite3.Connection, col: Collection, settings: Settings) -> int:
    """After a full download: re-add the notes that existed only in the discarded local copy."""
    rows = conn.execute(
        f"SELECT d.*, {documents.CARD_DECK} FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
        " JOIN documents doc ON doc.id = c.document_id WHERE d.anki_state = 'added_local'"
    ).fetchall()
    added = 0
    for draft in rows:
        try:
            note_id, was_added = _add_or_find(col, draft, draft["anki_guid"], conn, settings, instance_id(conn))
        except ExportError as exc:
            log.warning("card %d could not be re-added: %s", draft["id"], exc)
            continue
        conn.execute("UPDATE card_drafts SET anki_note_id = ? WHERE id = ?", (note_id, draft["id"]))
        added += was_added
    for row in conn.execute(_OCCLUSION_ROWS + "o.anki_state = 'added_local'").fetchall():
        try:
            note_id, was_added = _add_or_find_occlusion(col, settings, row, instance_id(conn))
        except ExportError as exc:
            log.warning("figure %d could not be re-added: %s", row["id"], exc)
            continue
        conn.execute("UPDATE occlusions SET anki_note_id = ? WHERE id = ?", (note_id, row["id"]))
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

    bridge.after_full_download.append(with_conn(lambda conn, col: readd_missing(conn, col, bridge.settings)))
    # bridge.settings is the configuration in force (main.apply_settings keeps it current)
    bridge.after_sync.append(with_conn(lambda conn, col: mark_synced(conn, col, clock(),
                                                                     bridge.settings.purge_after_days)))
    bridge.after_sync.append(with_conn(lambda conn, col: push_images(conn, bridge, col, clock())))
