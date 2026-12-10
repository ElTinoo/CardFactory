"""Review of card drafts (docs/design.md §7): keep, edit, reject, or reconsider.

An edited card goes through the same field rules as generated ones, and its fields
as generated are kept (original_fields_json). A card already added to Anki can no
longer change here (step 7). A document is `validated` once no card awaits review.
"""

import json
import sqlite3
from typing import Any, Literal

from app import anki_export, documents, lessons
from app.anki_bridge.bridge import NoteType
from app.pipeline import generation

Action = Literal["accept", "reject", "edit", "reset"]
STATUS_OF = {"accept": "accepted", "reject": "rejected", "edit": "edited", "reset": "to_review"}
MAX_TAGS_CHARS = 1000


class ReviewError(ValueError):
    """A review action is refused; message fit for the UI."""

    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def get(conn: sqlite3.Connection, draft_id: int) -> sqlite3.Row | None:
    return conn.execute(
        "SELECT d.*, c.document_id, c.idx AS chunk_idx, c.page_start, c.page_end, c.heading_path, c.text AS chunk_text,"
        " c.state AS chunk_state, c.part_no, c.part, l.id AS lesson_id, l.reason AS lesson_reason"
        " FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id LEFT JOIN lessons l ON l.draft_id = d.id WHERE d.id = ?",
        (draft_id,),
    ).fetchone()


def to_dict(row: sqlite3.Row, *, with_chunk: bool = False) -> dict[str, Any]:
    out = {
        "id": row["id"],
        "document_id": row["document_id"],
        "chunk_id": row["chunk_id"],
        "chunk_idx": row["chunk_idx"],
        "pages": [row["page_start"], row["page_end"]],
        "heading_path": row["heading_path"],
        "passage_gone": row["chunk_state"] != "current",  # the preparation changed since
        "part_no": row["part_no"] if row["chunk_state"] == "current" else None,
        "part": row["part"],
        "note_type": row["note_type"],
        "fields": json.loads(row["fields_json"]),
        "original_fields": json.loads(row["original_fields_json"]) if row["original_fields_json"] else None,
        "tags": row["tags"],
        "importance": row["importance"],
        "source_excerpt": row["source_excerpt"],
        "excerpt_found": None if row["excerpt_found"] is None else bool(row["excerpt_found"]),
        "zone_id": row["zone_id"],  # the figure under its answer
        "suggested_zone_id": row["suggested_zone_id"] if row["zone_id"] is None else None,  # proposed by the model
        # the lesson made of it, shown to the model by its profile (app/lessons.py)
        "lesson": None if row["lesson_id"] is None else {"id": row["lesson_id"], "reason": row["lesson_reason"]},
        "status": row["status"],
        "anki_state": row["anki_state"],
        "reviewed_at": row["reviewed_at"],
        "exported_at": row["exported_at"],
    }
    if with_chunk:
        out["chunk_text"] = row["chunk_text"]
    return out


def list_for_document(conn: sqlite3.Connection, doc_id: int, status: str | None = None,
                      part: int | None = None) -> list[dict[str, Any]]:
    sql = (
        "SELECT d.*, c.document_id, c.idx AS chunk_idx, c.page_start, c.page_end, c.heading_path, c.text AS chunk_text,"
        " c.state AS chunk_state, c.part_no, c.part, l.id AS lesson_id, l.reason AS lesson_reason"
        " FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id LEFT JOIN lessons l ON l.draft_id = d.id WHERE c.document_id = ?"
    )
    params: list[Any] = [doc_id]
    if status:
        sql += " AND d.status = ?"
        params.append(status)
    if part is not None:
        sql += " AND c.state = 'current' AND c.part_no = ?"
        params.append(part)
    rows = conn.execute(sql + " ORDER BY c.idx < 0, ABS(c.idx), d.id", params).fetchall()
    return [to_dict(r) for r in rows]


def _note_type(conn: sqlite3.Connection, draft: sqlite3.Row, available: list[NoteType]) -> NoteType:
    """The note type the card was generated for (job context), else the collection's."""
    if draft["job_id"] is not None:
        job = conn.execute("SELECT context_json FROM jobs WHERE id = ?", (draft["job_id"],)).fetchone()
        if job and job["context_json"]:
            for n in json.loads(job["context_json"]).get("note_types", []):
                if n["name"] == draft["note_type"]:
                    return NoteType(n["id"], n["name"], n["kind"], list(n["fields"]), n["sort_field"],
                                    n.get("stock_kind", 0))
    for nt in available:
        if nt.name == draft["note_type"]:
            return nt
    raise ReviewError(f"type de note « {draft['note_type']} » inconnu", 422)


def refresh_status(conn: sqlite3.Connection, doc_id: int, now: int, purge_days: int = anki_export.PURGE_AFTER_DAYS) -> None:
    """in_review ⇄ validated, depending on whether cards still await review."""
    doc = documents.get(conn, doc_id)
    if doc is None or doc["status"] not in (documents.IN_REVIEW, documents.VALIDATED, documents.IN_ANKI):
        return
    new = generation.review_state(conn, doc_id)
    if new != doc["status"]:
        conn.execute("UPDATE documents SET status = ? WHERE id = ?", (new, doc_id))
    # Back to in_anki when every kept card is already there (e.g. a rejected card rejected again).
    anki_export.refresh_status(conn, doc_id, now, purge_days)


def apply(
    conn: sqlite3.Connection,
    draft_id: int,
    action: Action,
    now: int,
    *,
    fields: dict[str, str] | None = None,
    tags: str | None = None,
    available: list[NoteType] | None = None,
    purge_days: int = anki_export.PURGE_AFTER_DAYS,
) -> dict[str, Any]:
    draft = get(conn, draft_id)
    if draft is None:
        raise ReviewError("carte introuvable", 404)
    if draft["anki_state"] != "none":
        raise ReviewError("carte déjà ajoutée à Anki : elle ne se modifie plus ici")
    if action not in STATUS_OF:
        raise ReviewError(f"action inconnue : {action}", 422)

    current = json.loads(draft["fields_json"])
    new_fields, original = current, draft["original_fields_json"]
    if action == "edit":
        if not fields:
            raise ReviewError("aucun champ à modifier", 422)
        unknown = set(fields) - set(current)
        if unknown:
            raise ReviewError(f"champ(s) inconnu(s) : {', '.join(sorted(unknown))}", 422)
        merged = {**current, **{k: v for k, v in fields.items()}}
        nt = _note_type(conn, draft, available or [])
        checked, reason = generation.check_fields(nt, merged)
        if reason:
            raise ReviewError(f"carte invalide : {reason}", 422)
        new_fields = {**merged, **checked}
        if original is None:
            original = draft["fields_json"]
    new_tags = draft["tags"]
    if tags is not None:
        if len(tags) > MAX_TAGS_CHARS:
            raise ReviewError("tags trop longs", 422)
        new_tags = " ".join(tags.split())
    status = STATUS_OF[action]
    # A card changed since its last .apkg export is to be exported again.
    unchanged = (status, new_fields, new_tags) == (draft["status"], current, draft["tags"])
    conn.execute(
        "UPDATE card_drafts SET status = ?, fields_json = ?, original_fields_json = ?, tags = ?, reviewed_at = ?,"
        " exported_at = CASE WHEN ? THEN exported_at END, text_hash = CASE WHEN ? THEN text_hash END"
        " WHERE id = ?",
        (
            status,
            json.dumps(new_fields, ensure_ascii=False),
            original,
            new_tags,
            None if status == "to_review" else now,
            unchanged,
            new_fields == current,
            draft_id,
        ),
    )
    lessons.follow_draft(conn, draft_id, now)
    refresh_status(conn, draft["document_id"], now, purge_days)
    return to_dict(get(conn, draft_id))


def bulk(conn: sqlite3.Connection, ids: list[int], action: Action, now: int,
         purge_days: int = anki_export.PURGE_AFTER_DAYS) -> int:
    """Accept or reject several cards at once (no edit in bulk)."""
    if action not in ("accept", "reject", "reset"):
        raise ReviewError("action non permise en lot", 422)
    done = 0
    for draft_id in dict.fromkeys(ids):
        try:
            apply(conn, draft_id, action, now, purge_days=purge_days)
            done += 1
        except ReviewError as exc:
            if exc.status == 404:
                continue
            raise
    return done
