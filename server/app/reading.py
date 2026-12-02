"""Pages read by the vision model (docs/design.md §7, "Reading pages").

`ocr` jobs transcribe one page each into typed blocks, stored as Markdown in `page_texts`. The user checks the
text next to the page, corrects it and validates it; only validated texts take part in the chunking, where they
replace the page's own text layer (app/pipeline/pdf.py). Changing a validated text chunks the document again.

The job's payload holds a reference to the page ("page:<document>:<number>"), not its image: the image is
rendered when the worker leases the job (`attach_images`), so the database never stores pictures.
"""

import base64
import sqlite3
from pathlib import Path
from typing import Any

from app import documents, queue
from app.config import Settings
from app.llm.request import LLMRequest, Message
from app.pipeline.generation import PROMPTS_DIR, parse_content
from app.pipeline.render import RenderError, render_page
from app.queue import InvalidResult

IMAGE_WIDTH = 1600  # pixels; on real scans 1100 already reads well, 1600 gets the punctuation right
NUM_CTX = 16384
MAX_TOKENS = 8192
MAX_TEXT_CHARS = 40_000
RENDER_TIMEOUT = 20  # the worker waits 30 s for a lease
BLOCK_TYPES = ("heading", "paragraph", "list", "table", "figure")
SCHEMA = {
    "type": "object",
    "properties": {
        "blocks": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "type": {"type": "string", "enum": list(BLOCK_TYPES)},
                    "level": {"type": "integer", "minimum": 0, "maximum": 3},
                    "text": {"type": "string"},
                },
                "required": ["type", "level", "text"],
            },
        }
    },
    "required": ["blocks"],
}


class ReadingError(ValueError):
    """A reading cannot start or be changed; message fit for the UI."""


def prompt() -> tuple[str, str]:
    """(version, text) of the latest prompts/ocr/<version>.md (by name)."""
    files = sorted((PROMPTS_DIR / "ocr").glob("*.md"), key=lambda p: p.stem)
    if not files:
        raise ReadingError("prompt de lecture introuvable (prompts/ocr)")
    return files[-1].stem, files[-1].read_text(encoding="utf-8").strip()


# --- jobs -------------------------------------------------------------------------------------


def active_jobs(conn: sqlite3.Connection, doc_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM jobs WHERE document_id = ? AND kind = 'ocr'"
                        " AND status IN ('pending', 'leased')", (doc_id,)).fetchone()[0]


def start(conn: sqlite3.Connection, doc_id: int, pages: list[int] | None, settings: Settings, now: int) -> int:
    """Queue the reading of these pages (None: every page without text, not read yet)."""
    version, system = prompt()
    with queue.immediate(conn):
        if pages is None:
            pages = [r["page_no"] for r in conn.execute(
                "SELECT page_no FROM document_pages p WHERE document_id = ? AND needs_ocr = 1 AND NOT EXISTS"
                " (SELECT 1 FROM page_texts t WHERE t.document_id = p.document_id AND t.page_no = p.page_no)"
                " ORDER BY page_no", (doc_id,))]
        busy = {r["page_no"] for r in conn.execute(
            "SELECT page_no FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')",
            (doc_id,))}
        todo = [n for n in dict.fromkeys(pages) if n not in busy]
        for n in todo:
            request = LLMRequest(
                messages=[Message(role="system", content=system),
                          Message(role="user", content="Transcribe this page.", images=[f"page:{doc_id}:{n}"])],
                output_schema=SCHEMA, num_ctx=min(NUM_CTX, settings.generation_max_ctx),
                temperature=0, think=False, max_tokens=MAX_TOKENS)
            job_id = queue.enqueue(conn, "ocr", settings.generation_model, request, now,
                                   context={"prompt_version": version})
            conn.execute("UPDATE jobs SET document_id = ?, page_no = ? WHERE id = ?", (doc_id, n, job_id))
    return len(todo)


def cancel(conn: sqlite3.Connection, doc_id: int) -> int:
    """Drop the readings not finished (a late answer then gets a 404)."""
    return conn.execute("DELETE FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')",
                        (doc_id,)).rowcount


def attach_images(conn: sqlite3.Connection, settings: Settings, request: LLMRequest) -> LLMRequest:
    """Replace the page references by the rendered pages (base64 JPEG). RenderError when impossible."""
    if not any(i.startswith("page:") for m in request.messages for i in m.images):
        return request

    def load(ref: str) -> str:
        if not ref.startswith("page:"):
            return ref
        _, doc_id, page = ref.split(":")
        doc = documents.get(conn, int(doc_id))
        if doc is None or doc["purged_at"]:
            raise RenderError("le PDF d'origine n'est plus disponible")
        path = render_page(settings, doc["sha256"], int(page), IMAGE_WIDTH, fmt="jpg", timeout=RENDER_TIMEOUT)
        return base64.b64encode(Path(path).read_bytes()).decode()

    return request.model_copy(update={"messages": [
        m.model_copy(update={"images": [load(i) for i in m.images]}) for m in request.messages]})


# --- result ------------------------------------------------------------------------------------


def to_markdown(data: dict) -> str:
    """The blocks as Markdown: what the user corrects, and what the chunking parses back."""
    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        raise InvalidResult('clé "blocks" absente ou invalide')
    out = []
    for b in blocks:
        if not isinstance(b, dict) or b.get("type") not in BLOCK_TYPES or not isinstance(b.get("text"), str):
            continue
        lines = [line.rstrip() for line in b["text"].strip().splitlines() if line.strip()]
        if not lines:
            continue
        if b["type"] == "heading":
            level = b.get("level")
            level = min(3, max(1, level)) if isinstance(level, int) else 1
            out.append("#" * level + " " + " ".join(lines).lstrip("# "))
        elif b["type"] == "figure":
            out.append("[Figure] " + " ".join(lines))
        else:
            out.append("\n".join(lines))
    return "\n\n".join(out)


def handle_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of `ocr` jobs (runs inside queue.complete()'s transaction)."""
    if job["document_id"] is None:
        return  # an ocr job created by hand (tests, CLI)
    text = to_markdown(parse_content(raw))
    if len(text) > MAX_TEXT_CHARS:
        raise InvalidResult("texte lu anormalement long")
    version = conn.execute("SELECT json_extract(?, '$.prompt_version')", (job["context_json"],)).fetchone()[0]
    old = conn.execute("SELECT validated FROM page_texts WHERE document_id = ? AND page_no = ?",
                       (job["document_id"], job["page_no"])).fetchone()
    conn.execute(
        "INSERT INTO page_texts (document_id, page_no, text, model, prompt_version, updated_at)"
        " VALUES (?, ?, ?, ?, ?, ?) ON CONFLICT (document_id, page_no) DO UPDATE SET text = excluded.text,"
        " validated = 0, edited = 0, model = excluded.model, prompt_version = excluded.prompt_version,"
        " updated_at = excluded.updated_at",
        (job["document_id"], job["page_no"], text, job["model"], version or "?", now))
    if old is not None and old["validated"]:
        _rechunk(conn, job["document_id"])


# --- texts -------------------------------------------------------------------------------------


def _rechunk(conn: sqlite3.Connection, doc_id: int) -> None:
    """Chunk again; during an extraction, the extractor sees by itself that the texts changed."""
    conn.execute("UPDATE documents SET status = ?, error = NULL WHERE id = ? AND status IN (?, ?)",
                 (documents.UPLOADED, doc_id, documents.CHUNKED, documents.ERROR))


def validated_texts(conn: sqlite3.Connection, doc_id: int) -> dict[int, str]:
    return {r["page_no"]: r["text"] for r in conn.execute(
        "SELECT page_no, text FROM page_texts WHERE document_id = ? AND validated = 1 ORDER BY page_no", (doc_id,))}


def rechunk_if_changed(conn: sqlite3.Connection, doc_id: int, used: dict[int, str]) -> bool:
    """After an extraction that used these texts: chunk again when they changed meanwhile."""
    with queue.immediate(conn):
        if validated_texts(conn, doc_id) == used:
            return False
        _rechunk(conn, doc_id)
        return True


def save_text(conn: sqlite3.Connection, doc_id: int, page: int, text: str, validated: bool, now: int) -> None:
    text = text.replace("\r\n", "\n").strip()
    with queue.immediate(conn):
        old = conn.execute("SELECT * FROM page_texts WHERE document_id = ? AND page_no = ?", (doc_id, page)).fetchone()
        if old is None:
            raise LookupError(page)
        conn.execute(
            "UPDATE page_texts SET text = ?, validated = ?, edited = ?, updated_at = ? WHERE document_id = ? AND page_no = ?",
            (text, int(validated), int(old["edited"] or text != old["text"]), now, doc_id, page))
        if validated != bool(old["validated"]) or (validated and text != old["text"]):
            _rechunk(conn, doc_id)


def validate_all(conn: sqlite3.Connection, doc_id: int, now: int) -> int:
    with queue.immediate(conn):
        n = conn.execute("UPDATE page_texts SET validated = 1, updated_at = ? WHERE document_id = ? AND validated = 0",
                         (now, doc_id)).rowcount
        if n:
            _rechunk(conn, doc_id)
    return n


def delete_text(conn: sqlite3.Connection, doc_id: int, page: int) -> None:
    """Back to the page's own text layer (or to a page without text)."""
    with queue.immediate(conn):
        old = conn.execute("DELETE FROM page_texts WHERE document_id = ? AND page_no = ? RETURNING validated",
                           (doc_id, page)).fetchone()
        if old is not None and old["validated"]:
            _rechunk(conn, doc_id)


def state(conn: sqlite3.Connection, doc_id: int) -> dict[str, Any]:
    """Per page: its text, and where its last reading stands (waiting, running, failed)."""
    pages: dict[int, dict] = {}
    for r in conn.execute("SELECT * FROM page_texts WHERE document_id = ?", (doc_id,)):
        pages[r["page_no"]] = {"job": None, "error": None, "text": r["text"], "validated": bool(r["validated"]),
                               "edited": bool(r["edited"]), "prompt_version": r["prompt_version"]}
    names = {"pending": "waiting", "leased": "running", "failed": "failed"}
    for r in conn.execute("SELECT page_no, status, error FROM jobs WHERE id IN"
                          " (SELECT MAX(id) FROM jobs WHERE document_id = ? AND kind = 'ocr' GROUP BY page_no)", (doc_id,)):
        if r["status"] in names:
            page = pages.setdefault(r["page_no"], {"job": None, "error": None, "text": None, "validated": False,
                                                   "edited": False, "prompt_version": None})
            page["job"] = names[r["status"]]
            page["error"] = r["error"] if r["status"] == "failed" else None
    return {
        "pages": {str(n): pages[n] for n in sorted(pages)},
        "active": sum(p["job"] in ("waiting", "running") for p in pages.values()),
        "to_validate": sum(p["text"] is not None and not p["validated"] for p in pages.values()),
    }
