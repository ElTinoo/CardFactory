"""Documents and their extraction results in the app database."""

import sqlite3
from typing import Any

from app.queue import immediate

# documents.status (docs/design.md §3).
UPLOADED, EXTRACTING, CHUNKED, ERROR = "uploaded", "extracting", "chunked", "error"
GENERATING, IN_REVIEW, VALIDATED, IN_ANKI = "generating", "in_review", "validated", "in_anki"
MAX_ERROR_LENGTH = 1000
# The deck of a card (`doc`: documents, `c`: chunks): its part's sub-deck if the user wants one per part.
CARD_DECK = ("CASE WHEN doc.subdecks = 1 AND c.part != '' AND doc.deck IS NOT NULL THEN doc.deck || '::' || c.part"
             " ELSE doc.deck END AS deck")


# A new document's preparation: its parts are strict borders of the chunks (app/parts.py); the headings start no part
# until the user asks for it (auto_parts), or writes the plan, or cuts the parts.
NEW_RULES = '{"pages": {}, "zones": [], "strict_parts": true, "auto_parts": false}'


def create(conn: sqlite3.Connection, *, filename: str, sha256: str, size_bytes: int, now: int) -> int:
    cur = conn.execute(
        "INSERT INTO documents (filename, sha256, size_bytes, status, created_at, prep_rules_json, position)"
        " VALUES (?, ?, ?, ?, ?, ?, (SELECT COALESCE(MIN(position), 0) - 1 FROM documents))",  # first on the home page
        (filename, sha256, size_bytes, UPLOADED, now, NEW_RULES),
    )
    return cur.lastrowid


def reorder(conn: sqlite3.Connection, ids: list[int]) -> None:
    """The home page's order: `ids` first, in this order; the documents not in the list (uploaded meanwhile) keep their
    place before them."""
    with immediate(conn):
        for i, doc_id in enumerate(ids):
            conn.execute("UPDATE documents SET position = ? WHERE id = ?", (i, doc_id))


def get(conn: sqlite3.Connection, doc_id: int) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM documents WHERE id = ?", (doc_id,)).fetchone()


def by_sha256(conn: sqlite3.Connection, sha256: str) -> sqlite3.Row | None:
    return conn.execute("SELECT * FROM documents WHERE sha256 = ?", (sha256,)).fetchone()


def list_all(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    """With the counts shown on the home page; the cards of the validated figures (app/occlusion.py) are kept cards."""
    return conn.execute(
        "SELECT d.*,"
        " (SELECT COUNT(*) FROM chunks c WHERE c.document_id = d.id AND c.state = 'current') AS chunk_count,"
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
        " AS drafts_to_export,"
        " (SELECT COUNT(DISTINCT c.part_no) FROM chunks c WHERE c.document_id = d.id AND c.state = 'current') AS part_count,"
        # the parts whose kept cards are all in Anki, with none left to review
        " (SELECT COUNT(*) FROM (SELECT c.part_no FROM chunks c JOIN card_drafts k ON k.chunk_id = c.id"
        "  WHERE c.document_id = d.id AND c.state = 'current' GROUP BY c.part_no"
        "  HAVING SUM(k.anki_state = 'synced') > 0"
        "  AND SUM(k.status = 'to_review' OR (k.status IN ('accepted', 'edited') AND k.anki_state != 'synced')) = 0))"
        " AS parts_in_anki,"
        # pages, figures and labels whose last reading by the model failed (app/reading.py)
        " (SELECT COUNT(*) FROM jobs j WHERE j.status = 'failed' AND j.id IN (SELECT MAX(id) FROM jobs"
        "  WHERE document_id = d.id AND kind = 'ocr' GROUP BY page_no, zone_id))"
        "  + (SELECT COUNT(*) FROM occlusions o JOIN jobs j ON j.id = (SELECT MAX(id) FROM jobs WHERE occlusion_id = o.id)"
        "  WHERE o.document_id = d.id AND j.status = 'failed')"
        " AS readings_failed"
        " FROM documents d ORDER BY d.position, d.id DESC"
    ).fetchall()


def pages(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT * FROM document_pages WHERE document_id = ? ORDER BY page_no", (doc_id,)).fetchall()


def chunks(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    """The document's text; chunks gone since the cards were generated are not part of it."""
    return conn.execute("SELECT * FROM chunks WHERE document_id = ? AND state = 'current' ORDER BY idx", (doc_id,)).fetchall()


def was_generated(conn: sqlite3.Connection, doc_id: int) -> bool:
    """A generation was started, whatever it gave."""
    return conn.execute("SELECT 1 FROM jobs j JOIN chunks c ON c.id = j.chunk_id WHERE c.document_id = ? LIMIT 1",
                        (doc_id,)).fetchone() is not None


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
    """Replace the pages, and bring the chunks to the new text. The document is then chunked or, if cards were already
    generated, in review (the caller refreshes it: app/review.py)."""
    with immediate(conn):
        status = IN_REVIEW if was_generated(conn, doc_id) else CHUNKED
        conn.execute("DELETE FROM document_pages WHERE document_id = ?", (doc_id,))
        conn.executemany(
            "INSERT INTO document_pages (document_id, page_no, char_count, image_count, needs_ocr, excluded)"
            " VALUES (?, ?, ?, ?, ?, ?)",
            [
                (doc_id, p["page_no"], p["char_count"], p["image_count"], int(p["needs_ocr"]), p["excluded"])
                for p in result["pages"]
            ],
        )
        _replace_chunks(conn, doc_id, result["chunks"])
        if conn.execute("SELECT 1 FROM jobs j JOIN chunks c ON c.id = j.chunk_id WHERE c.document_id = ?"
                        " AND j.status IN ('pending', 'leased') LIMIT 1", (doc_id,)).fetchone():
            status = GENERATING  # another part is being generated (strict parts: app/parts.py)
        conn.execute(
            "UPDATE documents SET status = ?, pages = ?, title = CASE WHEN title_custom = 1 THEN title ELSE ? END,"
            " error = NULL WHERE id = ?",
            (status, result["page_count"], result["title"], doc_id),
        )


def _replace_chunks(conn: sqlite3.Connection, doc_id: int, new: list[dict[str, Any]]) -> None:
    """A chunk whose text is unchanged stays the same row, with its cards. Those gone are retired, or deleted when nothing
    was ever made from them. No card is deleted here."""
    old: dict[str, list[sqlite3.Row]] = {}
    for r in conn.execute("SELECT * FROM chunks WHERE document_id = ? AND state != 'replaced' ORDER BY state, idx", (doc_id,)):
        old.setdefault(r["text"], []).append(r)
    conn.execute("UPDATE chunks SET idx = -id, state = CASE state WHEN 'current' THEN 'retired' ELSE state END"
                 " WHERE document_id = ?", (doc_id,))
    for c in new:
        place = (c["idx"], c["page_start"], c["page_end"], c["heading_path"], c.get("part_no", 0), c.get("part", ""))
        if same := old.get(c["text"]):
            row = next((r for r in same if r["page_start"] == c["page_start"]), same[0])
            same.remove(row)
            conn.execute("UPDATE chunks SET idx = ?, page_start = ?, page_end = ?, heading_path = ?, part_no = ?, part = ?,"
                         " state = 'current'"
                         " WHERE id = ?", (*place, row["id"]))
        else:
            conn.execute("INSERT INTO chunks (idx, page_start, page_end, heading_path, part_no, part, document_id, text)"
                         " VALUES (?, ?, ?, ?, ?, ?, ?, ?)", (*place, doc_id, c["text"]))
    # Never expected (the pages of a part being generated are locked): a chunk gone while being generated has its jobs
    # closed, not deleted (their ids could be given again), so that a late answer is ignored.
    conn.execute("UPDATE jobs SET status = 'done', lease_until = NULL, error = 'texte modifié pendant la génération'"
                 " WHERE status IN ('pending', 'leased') AND chunk_id IN"
                 " (SELECT id FROM chunks WHERE document_id = ? AND state != 'current')", (doc_id,))
    conn.execute("DELETE FROM chunks WHERE document_id = ? AND state != 'current'"
                 " AND NOT EXISTS (SELECT 1 FROM jobs j WHERE j.chunk_id = chunks.id)"
                 " AND NOT EXISTS (SELECT 1 FROM card_drafts d WHERE d.chunk_id = chunks.id)", (doc_id,))


def delete_replaced_drafts(conn: sqlite3.Connection, doc_id: int, pages: tuple[int, int] | None = None) -> int:
    """The cards not reviewed whose chunk is gone (`pages`: a chunk on these pages, a part's); those kept, edited or
    rejected stay. Inside a transaction."""
    a, b = pages or (0, 1 << 30)
    gone = ("SELECT d.id FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
            " WHERE c.document_id = ? AND c.state != 'current' AND d.status = 'to_review' AND d.anki_state = 'none'"
            " AND COALESCE(c.page_start, 0) <= ? AND COALESCE(c.page_end, 0) >= ?")
    args = (doc_id, b, a)
    remember_draft_ids(conn)
    conn.execute(f"UPDATE chunks SET state = 'replaced' WHERE id IN (SELECT chunk_id FROM card_drafts WHERE id IN ({gone}))",
                 args)
    return conn.execute(f"DELETE FROM card_drafts WHERE id IN ({gone})", args).rowcount


def mark_error(conn: sqlite3.Connection, doc_id: int, error: str) -> None:
    conn.execute(
        "UPDATE documents SET status = ?, error = ? WHERE id = ?", (ERROR, error[:MAX_ERROR_LENGTH], doc_id)
    )


def reset_stale(conn: sqlite3.Connection) -> int:
    """At startup: an extraction interrupted by a crash goes back to the queue."""
    return conn.execute("UPDATE documents SET status = ? WHERE status = ?", (UPLOADED, EXTRACTING)).rowcount


def requeue(conn: sqlite3.Connection, doc_id: int, target_tokens: int | None, *, during_generation: bool = False) -> bool:
    """Chunk again; refused (False) while cards are being generated from the chunks, unless the caller checked that the
    change does not touch them (`during_generation`: strict parts, app/parts.py)."""
    return conn.execute(
        "UPDATE documents SET status = ?, error = NULL, chunk_target_tokens = COALESCE(?, chunk_target_tokens)"
        " WHERE id = ? AND (status != ? OR ?)",
        (UPLOADED, target_tokens, doc_id, GENERATING, during_generation),
    ).rowcount == 1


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


def remember_draft_ids(conn: sqlite3.Connection) -> None:
    """Before deleting cards (`next_draft_id`)."""
    conn.execute("INSERT OR REPLACE INTO app_meta (key, value) VALUES ('last_draft_id', ?)", (str(next_draft_id(conn) - 1),))


def delete(conn: sqlite3.Connection, doc_id: int) -> None:
    """The document, its pages and chunks, its card drafts and its jobs (pending ones included: a late
    worker answer then gets a 404). Notes already in Anki stay there: the app never deletes notes."""
    with immediate(conn):
        remember_draft_ids(conn)
        chunks = "SELECT id FROM chunks WHERE document_id = ?"
        conn.execute(f"DELETE FROM card_drafts WHERE chunk_id IN ({chunks})", (doc_id,))
        conn.execute(f"DELETE FROM jobs WHERE chunk_id IN ({chunks})", (doc_id,))
        conn.execute("DELETE FROM documents WHERE id = ?", (doc_id,))
