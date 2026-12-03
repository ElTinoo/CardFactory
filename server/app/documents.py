"""Documents and their extraction results in the app database."""

import sqlite3
from typing import Any

from app.queue import immediate

# documents.status (docs/design.md §3).
UPLOADED, EXTRACTING, CHUNKED, ERROR = "uploaded", "extracting", "chunked", "error"
GENERATING, IN_REVIEW, VALIDATED, IN_ANKI = "generating", "in_review", "validated", "in_anki"
MAX_ERROR_LENGTH = 1000


def create(conn: sqlite3.Connection, *, filename: str, sha256: str, size_bytes: int, now: int) -> int:
    cur = conn.execute(
        "INSERT INTO documents (filename, sha256, size_bytes, status, created_at) VALUES (?, ?, ?, ?, ?)",
        (filename, sha256, size_bytes, UPLOADED, now),
    )
    return cur.lastrowid


def get(conn: sqlite3.Connection, doc_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()


def by_sha256(conn: sqlite3.Connection, sha256: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM documents WHERE sha256 = ?", (sha256,)).fetchone()


def list_all(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """With the counts shown on the home page; the cards of the validated figures (app/occlusion.py) are kept cards."""
    return conn.execute(
        "SELECT d.*,"
        " (SELECT COUNT(*) FROM chunks c WHERE c.document_id = d.id) AS chunk_count,"
        " (SELECT COUNT(*) FROM document_pages p WHERE p.document_id = d.id AND p.needs_ocr = 1) AS ocr_pages,"
        " (SELECT COUNT(*) FROM page_texts t WHERE t.document_id = d.id AND t.validated = 0)"
        " + (SELECT COUNT(*) FROM page_zones z WHERE z.document_id = d.id AND z.validated = 0 AND z.text IS NOT NULL)"
        " AS texts_to_validate,"
        " (SELECT COUNT(*) FROM card_drafts k JOIN chunks c ON c.id = k.chunk_id WHERE c.document_id = d.id)"
        " AS drafts_total,"
        " (SELECT COUNT(*) FROM card_drafts k JOIN chunks c ON c.id = k.chunk_id"
        "  WHERE c.document_id = d.id AND k.status = 'to_review') AS drafts_to_review,"
        " (SELECT COUNT(*) FROM card_drafts k JOIN chunks c ON c.id = k.chunk_id"
        "  WHERE c.document_id = d.id AND k.status IN ('accepted', 'edited'))"
        "  + (SELECT COALESCE(SUM(json_array_length(o.masks_json)), 0) FROM occlusions o"
        "  WHERE o.document_id = d.id AND o.validated = 1)"
        " AS drafts_kept,"
        " (SELECT COUNT(*) FROM card_drafts k JOIN chunks c ON c.id = k.chunk_id"
        "  WHERE c.document_id = d.id AND k.status IN ('accepted', 'edited') AND k.anki_state != 'synced')"
        "  + (SELECT COALESCE(SUM(json_array_length(o.masks_json)), 0) FROM occlusions o"
        "  WHERE o.document_id = d.id AND o.validated = 1 AND (o.anki_state != 'synced' OR o.media_synced = 0))"
        " AS drafts_to_send,"
        " (SELECT COUNT(*) FROM card_drafts k JOIN chunks c ON c.id = k.chunk_id"
        "  WHERE c.document_id = d.id AND k.status IN ('accepted', 'edited') AND k.exported_at IS NULL)"
        "  + (SELECT COALESCE(SUM(json_array_length(o.masks_json)), 0) FROM occlusions o"
        "  WHERE o.document_id = d.id AND o.validated = 1 AND o.exported_at IS NULL)"
        " AS drafts_to_export"
        " FROM documents d ORDER BY d.id DESC"
    ).fetchall()


def pages(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM document_pages WHERE document_id = ? ORDER BY page_no", (doc_id,)).fetchall()


def chunks(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM chunks WHERE document_id = ? ORDER BY idx", (doc_id,)).fetchall()


def claim_next(conn: sqlite3.Connection) -> sqlite3.Row | None:
    """Take the oldest uploaded document for extraction (uploaded → extracting)."""
    with immediate(conn):
        return conn.execute(
            "UPDATE documents SET status = ?, error = NULL"
            " WHERE id = (SELECT id FROM documents WHERE status = ? ORDER BY id LIMIT 1)"
            " RETURNING *",
            (EXTRACTING, UPLOADED),
        ).fetchone()


def store_extraction(conn: sqlite3.Connection, doc_id: int, result: dict[str, Any]) -> None:
    """Replace pages and chunks with a new extraction result, then mark the document chunked."""
    with immediate(conn):
        conn.execute("DELETE FROM chunks WHERE document_id = ?", (doc_id,))
        conn.execute("DELETE FROM document_pages WHERE document_id = ?", (doc_id,))
        conn.executemany(
            "INSERT INTO document_pages (document_id, page_no, char_count, image_count, needs_ocr, excluded)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (doc_id, p["page_no"], p["char_count"], p["image_count"], int(p["needs_ocr"]), p["excluded"])
                for p in result["pages"]
            ],
        )
        conn.executemany(
            "INSERT INTO chunks (document_id, idx, page_start, page_end, heading_path, text)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (doc_id, c["idx"], c["page_start"], c["page_end"], c["heading_path"], c["text"])
                for c in result["chunks"]
            ],
        )
        conn.execute(
            "UPDATE documents SET status = ?, pages = ?, title = CASE WHEN title_custom = 1 THEN title ELSE ? END,"
            " error = NULL WHERE id = ?",
            (CHUNKED, result["page_count"], result["title"], doc_id),
        )


def mark_error(conn: sqlite3.Connection, doc_id: int, error: str) -> None:
    conn.execute(
        "UPDATE documents SET status = ?, error = ? WHERE id = ?", (ERROR, error[:MAX_ERROR_LENGTH], doc_id)
    )


def reset_stale(conn: sqlite3.Connection) -> int:
    """At startup: an extraction interrupted by a crash goes back to the queue."""
    return conn.execute("UPDATE documents SET status = ? WHERE status = ?", (UPLOADED, EXTRACTING)).rowcount


def requeue(conn: sqlite3.Connection, doc_id: int, target_tokens: int | None) -> None:
    conn.execute(
        "UPDATE documents SET status = ?, error = NULL, chunk_target_tokens = COALESCE(?, chunk_target_tokens)"
        " WHERE id = ?",
        (UPLOADED, target_tokens, doc_id),
    )


def has_drafts(conn: sqlite3.Connection, doc_id: int) -> bool:
    row = conn.execute(
        "SELECT 1 FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ? LIMIT 1", (doc_id,)
    ).fetchone()
    return row is not None


def next_draft_id(conn: sqlite3.Connection) -> int:
    """SQLite gives the ids of deleted rows again, and a card's id makes its Anki guid (anki_export.guid_for): a new card
    would then pass for the old one, still in Anki. So ids only go up, past the deleted cards (`delete`), and past the
    notes seen in Anki (for what was deleted before this rule)."""
    return 1 + conn.execute(
        "SELECT MAX(COALESCE((SELECT MAX(id) FROM card_drafts), 0),"
        " COALESCE((SELECT CAST(value AS INTEGER) FROM app_meta WHERE key = 'last_draft_id'), 0),"
        " COALESCE((SELECT MAX(CAST(substr(n.guid, length(m.value) + 5) AS INTEGER)) FROM anki_notes n"
        "  JOIN app_meta m ON m.key = 'instance_id' AND n.guid LIKE 'cf-' || m.value || '-%'), 0))").fetchone()[0]


def delete(conn: sqlite3.Connection, doc_id: int) -> None:
    """The document, its pages and chunks, its card drafts and its jobs (pending ones included: a late
    worker answer then gets a 404). Notes already in Anki stay there: the app never deletes notes."""
    with immediate(conn):
        conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('last_draft_id', ?)",
                     (str(next_draft_id(conn) - 1),))
        chunks = "SELECT id FROM chunks WHERE document_id = ?"
        conn.execute(f"DELETE FROM card_drafts WHERE chunk_id IN ({chunks})", (doc_id,))
        conn.execute(f"DELETE FROM jobs WHERE chunk_id IN ({chunks})", (doc_id,))
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
