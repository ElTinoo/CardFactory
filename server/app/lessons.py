"""Lessons: corrections and rejections the user chose to show to the model (docs/design.md §7).

A lesson belongs to the profile that generated the card. The next generations with that profile show its active lessons
to the model, as before/after pairs (pipeline/generation.py). Nothing is learned without the user's choice.
"""

import json
import sqlite3
from typing import Any

MAX_REASON = 300
MAX_SHOWN = 10  # active lessons shown to the model, the most recent
REASONS = ("trop évidente", "hors sujet", "fausse", "mal formulée", "trop longue")  # offered in the UI


class LessonError(Exception):
    def __init__(self, message: str, status: int = 409):
        super().__init__(message)
        self.status = status


def _profile_of(conn: sqlite3.Connection, draft: sqlite3.Row) -> int | None:
    """The profile of the job that wrote the card (a part may be generated with another one), else the document's."""
    if draft["job_id"] is not None:
        job = conn.execute("SELECT context_json FROM jobs WHERE id = ?", (draft["job_id"],)).fetchone()
        if job and job["context_json"]:
            profile = json.loads(job["context_json"]).get("profile_id")
            if profile is not None and conn.execute("SELECT 1 FROM profiles WHERE id = ?", (profile,)).fetchone():
                return profile
    return draft["doc_profile"]


def from_draft(conn: sqlite3.Connection, draft_id: int, reason: str, now: int) -> dict[str, Any]:
    """Make (or update) the lesson of an edited or rejected card, from its state now."""
    draft = conn.execute("SELECT d.*, doc.profile_id AS doc_profile FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                         " JOIN documents doc ON doc.id = c.document_id WHERE d.id = ?", (draft_id,)).fetchone()
    if draft is None:
        raise LessonError("carte introuvable", 404)
    reason = " ".join(reason.split())
    if len(reason) > MAX_REASON:
        raise LessonError("raison trop longue", 422)
    current = json.loads(draft["fields_json"])
    before = json.loads(draft["original_fields_json"]) if draft["original_fields_json"] else current
    if draft["status"] == "edited" and before != current:
        kind, after = "edit", current
    elif draft["status"] == "rejected":
        kind, after = "reject", None
    else:
        raise LessonError("seule une carte modifiée ou rejetée peut devenir une leçon", 422)
    profile = _profile_of(conn, draft)
    if profile is None:
        raise LessonError("cette carte n'a pas de profil : elle n'a pas été générée", 422)
    conn.execute(
        "INSERT INTO lessons (profile_id, draft_id, kind, note_type, before_json, after_json, reason, created_at)"
        " VALUES (?, ?, ?, ?, ?, ?, ?, ?) ON CONFLICT (draft_id) WHERE draft_id IS NOT NULL DO UPDATE SET"
        " profile_id = excluded.profile_id, kind = excluded.kind, note_type = excluded.note_type,"
        " before_json = excluded.before_json, after_json = excluded.after_json, reason = excluded.reason, active = 1",
        (profile, draft_id, kind, draft["note_type"], json.dumps(before, ensure_ascii=False),
         None if after is None else json.dumps(after, ensure_ascii=False), reason, now))
    return to_dict(conn.execute("SELECT * FROM lessons WHERE draft_id = ?", (draft_id,)).fetchone())


def forget_draft(conn: sqlite3.Connection, draft_id: int) -> None:
    conn.execute("DELETE FROM lessons WHERE draft_id = ?", (draft_id,))


def follow_draft(conn: sqlite3.Connection, draft_id: int, now: int) -> None:
    """After a new decision on a card that has a lesson: the lesson follows it (same reason), or goes if the card is
    no longer edited nor rejected."""
    row = conn.execute("SELECT reason FROM lessons WHERE draft_id = ?", (draft_id,)).fetchone()
    if row is None:
        return
    try:
        from_draft(conn, draft_id, row["reason"], now)
    except LessonError:
        forget_draft(conn, draft_id)


def to_dict(row: sqlite3.Row) -> dict[str, Any]:
    return {"id": row["id"], "profile_id": row["profile_id"], "draft_id": row["draft_id"], "kind": row["kind"],
            "note_type": row["note_type"], "before": json.loads(row["before_json"]),
            "after": json.loads(row["after_json"]) if row["after_json"] else None, "reason": row["reason"],
            "active": bool(row["active"]), "created_at": row["created_at"]}


def for_profile(conn: sqlite3.Connection, profile_id: int, active_only: bool = False, limit: int | None = None) -> list[dict]:
    """Most recent first."""
    sql = "SELECT * FROM lessons WHERE profile_id = ?" + (" AND active = 1" if active_only else "") + " ORDER BY created_at DESC, id DESC"
    params: list[Any] = [profile_id]
    if limit is not None:
        sql += " LIMIT ?"
        params.append(limit)
    return [to_dict(r) for r in conn.execute(sql, params)]


LESSON_FIELD_CHARS = 300  # each field, in the prompt


def for_prompt(conn: sqlite3.Connection, profile_id: int) -> list[dict[str, Any]]:
    """The profile's active lessons the model sees: the most recent MAX_SHOWN, oldest first (the last ones weigh most)."""
    def cut(fields: dict[str, str] | None) -> dict[str, str] | None:
        if fields is None:
            return None
        return {k: (v if len(v) <= LESSON_FIELD_CHARS else v[:LESSON_FIELD_CHARS] + "…") for k, v in fields.items() if v.strip()}
    shown = for_profile(conn, profile_id, active_only=True, limit=MAX_SHOWN)
    return [{"id": x["id"], "kind": x["kind"], "note_type": x["note_type"], "before": cut(x["before"]), "after": cut(x["after"]),
             "reason": x["reason"]} for x in reversed(shown)]


def update(conn: sqlite3.Connection, lesson_id: int, *, active: bool | None = None, reason: str | None = None) -> dict:
    if conn.execute("SELECT 1 FROM lessons WHERE id = ?", (lesson_id,)).fetchone() is None:
        raise LessonError("leçon introuvable", 404)
    if reason is not None:
        reason = " ".join(reason.split())
        if len(reason) > MAX_REASON:
            raise LessonError("raison trop longue", 422)
        conn.execute("UPDATE lessons SET reason = ? WHERE id = ?", (reason, lesson_id))
    if active is not None:
        conn.execute("UPDATE lessons SET active = ? WHERE id = ?", (int(active), lesson_id))
    return to_dict(conn.execute("SELECT * FROM lessons WHERE id = ?", (lesson_id,)).fetchone())


def delete(conn: sqlite3.Connection, lesson_id: int) -> None:
    if conn.execute("DELETE FROM lessons WHERE id = ?", (lesson_id,)).rowcount == 0:
        raise LessonError("leçon introuvable", 404)


def copy_to(conn: sqlite3.Connection, source_id: int, target_id: int) -> int:
    """A duplicated profile gets the lessons of the original, as they are (on or off), without their card: a card
    makes one lesson only, the original's."""
    return conn.execute(
        "INSERT INTO lessons (profile_id, draft_id, kind, note_type, before_json, after_json, reason, active, created_at)"
        " SELECT ?, NULL, kind, note_type, before_json, after_json, reason, active, created_at FROM lessons"
        " WHERE profile_id = ? ORDER BY created_at, id", (target_id, source_id)).rowcount
