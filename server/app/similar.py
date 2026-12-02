"""Similar cards: flag, during the review, a card close to another one (docs/design.md §7).

A card is compared with every other card of the app (rejected ones included) and with the notes of the user's Anki
collection, by the similarity of their embeddings. It only informs: two different cards can be nearly identical
("hot side" / "cold side"), so nothing is ever dropped automatically.

- The embeddings are computed by the worker (`embed` jobs). A batch is made only when the worker asks for work, has the
  model and there is nothing else to do (next_batch): it never delays a generation, and nothing piles up without the model.
- A vector belongs to a text (its hash), not to a card: editing a card asks for a new one, the same text never twice.
- Without vectors, everything works as before: no card is flagged.
"""

import hashlib
import html
import json
import logging
import re
import sqlite3
from typing import Any

from anki.collection import Collection

from app import queue
from app.anki_bridge import AnkiBridge
from app.anki_export import guid_for, instance_id
from app.config import Settings
from app.db.connection import connect
from app.llm.request import EmbedRequest

log = logging.getLogger("cardfactory.similar")

DIMENSIONS = 512  # of 2560: same results on real cards, five times smaller
MAX_TEXT_CHARS = 2000
BATCH = 64
NUM_CTX = 2048
RETRY_AFTER = 3600  # seconds without a new batch after a failed one
MAX_MATCHES = 3
SCAN_ROWS = 4000
IMAGE_OCCLUSION = 6  # stock kind: no useful text

CLOZE = re.compile(r"\{\{c\d+::(.*?)(?:::.*?)?\}\}", re.DOTALL)
BREAKS = re.compile(r"<\s*(?:br|/?div|/?p|/?li|/?ul|/?ol|/?tr)\b[^>]*>", re.IGNORECASE)
HIDDEN = re.compile(r"<(style|script)\b.*?</\1\s*>|<!--.*?-->|\[sound:[^\]]*\]", re.IGNORECASE | re.DOTALL)
TAGS = re.compile(r"<[^>]+>")


def card_text(fields: list[str]) -> str:
    """What is compared: the first two fields (question and answer), cloze deletions filled in."""
    parts = (" ".join(CLOZE.sub(r"\1", f).split()) for f in fields[:2])
    return "\n".join(p for p in parts if p)[:MAX_TEXT_CHARS]


def strip_html(field: str) -> str:
    return html.unescape(TAGS.sub("", BREAKS.sub(" ", HIDDEN.sub(" ", field))))


def text_hash(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


# --- the user's notes ----------------------------------------------------------------------------


def refresh_notes(conn: sqlite3.Connection, col: Collection) -> int:
    """Mirror the text of the collection's notes (read only); returns how many changed."""
    skipped = {int(e.id) for e in col.models.all_names_and_ids()
               if int(col.models.get(e.id).get("originalStockKind") or 0) == IMAGE_OCCLUSION}
    names = {int(d.id): d.name for d in col.decks.all_names_and_ids()}
    # odid: the card's own deck while it sits in a filtered one
    decks = {nid: names.get(did, "") for nid, did in
             col.db.all("SELECT nid, MIN(CASE WHEN odid != 0 THEN odid ELSE did END) FROM cards GROUP BY nid")}
    known = {r["note_id"]: (r["mod"], r["deck"]) for r in conn.execute("SELECT note_id, mod, deck FROM anki_notes")}
    changed, seen = [], set()
    for nid, guid, mid, mod, flds in col.db.all("SELECT id, guid, mid, mod, flds FROM notes"):
        if mid in skipped:
            continue
        seen.add(nid)
        deck = decks.get(nid, "")
        if known.get(nid) != (mod, deck):
            text = card_text([strip_html(f) for f in flds.split("\x1f")])
            changed.append((nid, guid, mod, deck, text, text_hash(text)))
    gone = [(nid,) for nid in known if nid not in seen]
    if changed or gone:
        with queue.immediate(conn):
            conn.executemany("INSERT OR REPLACE INTO anki_notes (note_id, guid, mod, deck, text, text_hash)"
                             " VALUES (?, ?, ?, ?, ?, ?)", changed)
            conn.executemany("DELETE FROM anki_notes WHERE note_id = ?", gone)
    return len(changed) + len(gone)


def install_hooks(bridge: AnkiBridge, settings: Settings) -> None:
    def hook(col: Collection) -> None:
        if bridge.settings.similar_cards != "on":
            return
        try:  # a comfort feature: never the reason why a sync fails
            conn = connect(settings.app_db_path, settings.app_db_journal_mode)
            try:
                refresh_notes(conn, col)
            finally:
                conn.close()
        except Exception:
            log.exception("the text of the Anki notes could not be read")

    bridge.after_sync.append(hook)


# --- computing the vectors -------------------------------------------------------------------------


def _hash_new_drafts(conn: sqlite3.Connection) -> None:
    rows = conn.execute("SELECT id, fields_json FROM card_drafts WHERE text_hash IS NULL").fetchall()
    conn.executemany("UPDATE card_drafts SET text_hash = ? WHERE id = ?",
                     [(text_hash(_draft_text(r["fields_json"])), r["id"]) for r in rows])


def _draft_text(fields_json: str) -> str:
    return card_text(list(json.loads(fields_json).values()))


def next_batch(conn: sqlite3.Connection, settings: Settings, models: list[str] | None, now: int) -> bool:
    """Queue the next texts without a vector, the app's cards first. True when a job was created."""
    model = settings.embedding_model
    if settings.similar_cards != "on" or model not in (models or []):
        return False
    with queue.immediate(conn):
        if conn.execute("SELECT 1 FROM jobs WHERE kind = 'embed' AND (status IN ('pending', 'leased')"
                        " OR (status = 'failed' AND finished_at > ?)) LIMIT 1", (now - RETRY_AFTER,)).fetchone():
            return False
        _hash_new_drafts(conn)
        texts: dict[str, str] = {}
        missing = " WHERE NOT EXISTS (SELECT 1 FROM embeddings e WHERE e.text_hash = t.text_hash AND e.model = ?)"
        for r in conn.execute(f"SELECT t.text_hash, t.fields_json FROM card_drafts t{missing}"
                              " GROUP BY t.text_hash ORDER BY MAX(t.id) DESC LIMIT ?", (model, BATCH)):
            texts[r["text_hash"]] = _draft_text(r["fields_json"])
        if len(texts) < BATCH:
            for r in conn.execute(f"SELECT t.text_hash, t.text FROM anki_notes t{missing} AND t.text != ''"
                                  " GROUP BY t.text_hash ORDER BY MAX(t.note_id) DESC LIMIT ?", (model, BATCH)):
                if len(texts) < BATCH:
                    texts.setdefault(r["text_hash"], r["text"])
        if not texts:
            return False
        request = EmbedRequest(inputs=list(texts.values()), num_ctx=NUM_CTX, dimensions=DIMENSIONS)
        queue.enqueue(conn, "embed", model, request, now, context={"hashes": list(texts)})
    return True


def handle_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of `embed` jobs (inside queue.complete()'s transaction)."""
    import numpy as np

    hashes = json.loads(job["context_json"] or "{}").get("hashes")
    if not hashes:
        return  # a job created by hand
    try:
        vectors = np.array(raw["embeddings"], dtype=np.float32)
    except (KeyError, TypeError, ValueError):
        raise queue.InvalidResult("empreintes absentes ou illisibles") from None
    if vectors.ndim != 2 or len(vectors) != len(hashes) or vectors.shape[1] < DIMENSIONS:
        raise queue.InvalidResult("nombre ou taille des empreintes inattendus")
    vectors = vectors[:, :DIMENSIONS]  # an engine ignoring `dimensions` sends them whole
    norms = np.linalg.norm(vectors, axis=1, keepdims=True)
    if not np.isfinite(vectors).all() or not (norms > 0).all():
        raise queue.InvalidResult("empreinte nulle ou non numérique")
    packed = (vectors / norms).astype(np.float16)
    conn.executemany("INSERT OR REPLACE INTO embeddings (text_hash, model, vector) VALUES (?, ?, ?)",
                     [(h, job["model"], v.tobytes()) for h, v in zip(hashes, packed)])
    # The job's texts and raw numbers are of no more use, and heavy.
    conn.execute("UPDATE jobs SET payload_json = '{}', result_json = '{}' WHERE id = ?", (job["id"],))


def prune(conn: sqlite3.Connection, settings: Settings) -> int:
    """Vectors of texts that no longer exist, or of another model."""
    with queue.immediate(conn):
        _hash_new_drafts(conn)
        return conn.execute(
            "DELETE FROM embeddings WHERE model != ? OR (text_hash NOT IN (SELECT text_hash FROM card_drafts)"
            " AND text_hash NOT IN (SELECT text_hash FROM anki_notes))", (settings.embedding_model,)).rowcount


# --- comparing ---------------------------------------------------------------------------------------


def _state(row: sqlite3.Row) -> str:
    if row["anki_state"] != "none":
        return "anki"
    return {"accepted": "kept", "edited": "kept"}.get(row["status"], row["status"])


def find(conn: sqlite3.Connection, settings: Settings, draft_ids: list[int]) -> dict[int, list[dict[str, Any]]]:
    """{card: its closest cards and notes, best first}, above the threshold; cards without any are absent."""
    if settings.similar_cards != "on" or not draft_ids:
        return {}
    import numpy as np

    model, size = settings.embedding_model, DIMENSIONS * 2
    wanted = json.dumps(draft_ids)
    mine = conn.execute(
        "SELECT d.id, e.vector FROM card_drafts d JOIN embeddings e ON e.text_hash = d.text_hash AND e.model = ?"
        " WHERE d.id IN (SELECT value FROM json_each(?)) AND length(e.vector) = ?", (model, wanted, size)).fetchall()
    if not mine:
        return {}

    def matrix(rows):
        m = np.frombuffer(b"".join(r["vector"] for r in rows), dtype=np.float16).reshape(len(rows), -1).astype(np.float32)
        return m / np.linalg.norm(m, axis=1, keepdims=True)  # float16 rounds: the same text is exactly 1

    queries, ids = matrix(mine), [r["id"] for r in mine]
    found: dict[int, list[tuple[float, str, int]]] = {}

    def scan(kind: str, sql: str, skip=lambda row: False) -> None:
        cursor = conn.execute(sql, (model, size))
        while rows := cursor.fetchmany(SCAN_ROWS):
            scores = queries @ matrix(rows).T
            for q, r in zip(*np.nonzero(scores >= settings.similar_threshold / 100)):
                row = rows[r]
                if not (kind == "draft" and row["id"] == ids[q]) and not skip(row):
                    found.setdefault(ids[q], []).append((float(scores[q, r]), kind, row["id"]))

    scan("draft", "SELECT d.id, e.vector FROM card_drafts d JOIN embeddings e ON e.text_hash = d.text_hash"
                  " AND e.model = ? WHERE length(e.vector) = ?")
    # The app's own cards, once in Anki, are already compared as cards.
    instance = instance_id(conn)
    ours = {g for r in conn.execute("SELECT id, anki_guid FROM card_drafts")
            for g in (r["anki_guid"], guid_for(instance, r["id"])) if g}
    scan("note", "SELECT n.note_id AS id, n.guid, e.vector FROM anki_notes n JOIN embeddings e"
                 " ON e.text_hash = n.text_hash AND e.model = ? WHERE length(e.vector) = ?", lambda row: row["guid"] in ours)

    out = {}
    for draft_id, matches in found.items():
        matches.sort(key=lambda m: -m[0])
        out[draft_id] = [{"score": round(min(score, 1.0), 3), **_describe(conn, kind, key)}
                         for score, kind, key in matches[:MAX_MATCHES]]
    return out


def _describe(conn: sqlite3.Connection, kind: str, key: int) -> dict[str, Any]:
    if kind == "note":
        row = conn.execute("SELECT * FROM anki_notes WHERE note_id = ?", (key,)).fetchone()
        return {"kind": "note", "id": key, "text": row["text"], "state": "anki", "deck": row["deck"],
                "document_id": None, "document": None}
    row = conn.execute(
        "SELECT d.*, doc.id AS doc_id, doc.title, doc.filename, doc.deck FROM card_drafts d"
        " JOIN chunks c ON c.id = d.chunk_id JOIN documents doc ON doc.id = c.document_id WHERE d.id = ?", (key,)).fetchone()
    return {"kind": "draft", "id": key, "text": _draft_text(row["fields_json"]), "state": _state(row), "deck": row["deck"],
            "document_id": row["doc_id"], "document": row["title"] or row["filename"]}


def find_for_document(conn: sqlite3.Connection, settings: Settings, doc_id: int) -> dict[int, list[dict[str, Any]]]:
    ids = [r[0] for r in conn.execute("SELECT d.id FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                                      " WHERE c.document_id = ?", (doc_id,))]
    return find(conn, settings, ids)
