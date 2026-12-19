"""Pages read by the vision model (docs/design.md §7, "Reading pages").

`ocr` jobs transcribe one page each into typed blocks, stored as Markdown in `page_texts`. The user checks the
text next to the page, corrects it and validates it; only validated texts take part in the chunking, where they
replace the page's own text layer (app/pipeline/pdf.py). Changing a validated text chunks the document again.

The user can also draw a zone around a figure: the model describes it, and the validated description is added to
the page's text (`page_zones`).

The job's payload holds a reference ("page:<document>:<number>", "zone:<id>" or
"occlusion:<id>", app/occlusion.py), not the image: it is rendered when the worker leases the job (`attach_images`), so the database never stores pictures.
"""

import base64
import json
import sqlite3
from pathlib import Path
from typing import Any

from app import documents, highlights, queue
from app.config import Settings
from app.llm import ollama
from app.llm.request import LLMRequest, Message
from app.pipeline.extractor import layout_path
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
# For an attempt after a failure (`retried`): a table as rows of cells, in a limited number. Written as Markdown in one
# text, a table with merged cells can make the model add empty cells without end. Not at the first attempt: the rows of a
# table with nested headers may be shifted by a column, where the Markdown is right.
MAX_ROWS, MAX_COLUMNS = 80, 20
_BLOCK = SCHEMA["properties"]["blocks"]["items"]
ROWS_SCHEMA = {
    "type": "object",
    "properties": {"blocks": {"type": "array", "items": {"anyOf": [
        {**_BLOCK, "properties": {**_BLOCK["properties"],
                                  "type": {"type": "string", "enum": [t for t in BLOCK_TYPES if t != "table"]}}},
        {
            "type": "object",
            "properties": {
                "type": {"type": "string", "enum": ["table"]},
                "rows": {"type": "array", "maxItems": MAX_ROWS,
                         "items": {"type": "array", "maxItems": MAX_COLUMNS, "items": {"type": "string"}}},
            },
            "required": ["type", "rows"],
        },
    ]}}},
    "required": ["blocks"],
}


ZONE_SCHEMA = {"type": "object", "properties": {"description": {"type": "string"}}, "required": ["description"]}
ZONE_MAX_TOKENS = 4096
ZONE_CONTEXT_CHARS = 3000
MAX_ZONES = 500
ACTIVE = "kind = 'ocr' AND status IN ('pending', 'leased')"


class ReadingError(ValueError):
    """A reading cannot start or be changed; message fit for the UI."""


def prompt(folder: str = "ocr") -> tuple[str, str]:
    """(version, text) of the latest prompts/<ocr|ocr-rows|zone|occlusion>/<version>.md (by name)."""
    files = sorted((PROMPTS_DIR / folder).glob("*.md"), key=lambda p: p.stem)
    if not files:
        raise ReadingError(f"prompt de lecture introuvable (prompts/{folder})")
    return files[-1].stem, files[-1].read_text(encoding="utf-8").strip()


# --- jobs -------------------------------------------------------------------------------------


def start(conn: sqlite3.Connection, doc_id: int, pages: list[int] | None, settings: Settings, now: int, *,
          keep_validated: bool = False) -> int:
    """Queue the reading of these pages (None: every page without text, not read yet). `keep_validated`: leave out the
    pages whose text is validated (during a generation: their text is in the chunks being generated)."""
    version, system = prompt()
    with queue.immediate(conn):
        if pages is None:
            pages = [r["page_no"] for r in conn.execute(
                "SELECT page_no FROM document_pages p WHERE document_id = ? AND needs_ocr = 1 AND NOT EXISTS"
                " (SELECT 1 FROM page_texts t WHERE t.document_id = p.document_id AND t.page_no = p.page_no)"
                " ORDER BY page_no", (doc_id,))]
        busy = {r["page_no"] for r in conn.execute(
            "SELECT page_no FROM jobs WHERE document_id = ? AND zone_id IS NULL AND " + ACTIVE, (doc_id,))}
        if keep_validated:
            busy |= {r["page_no"] for r in conn.execute(
                "SELECT page_no FROM page_texts WHERE document_id = ? AND validated = 1", (doc_id,))}
        todo = [n for n in dict.fromkeys(pages) if n not in busy]
        batch = None
        for n in todo:
            request = LLMRequest(
                messages=[Message(role="system", content=system),
                          Message(role="user", content="Transcribe this page.", images=[f"page:{doc_id}:{n}"])],
                output_schema=SCHEMA, num_ctx=min(NUM_CTX, settings.generation_max_ctx),
                temperature=0, think=False, max_tokens=MAX_TOKENS)
            job_id = queue.enqueue(conn, "ocr", settings.generation_model, request, now,
                                   context={"prompt_version": version}, batch=batch)
            batch = batch or job_id
            conn.execute("UPDATE jobs SET document_id = ?, page_no = ? WHERE id = ?", (doc_id, n, job_id))
    return len(todo)


def _page_context(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row, page: int) -> str:
    """The page's text, to help with the figure's vocabulary and language."""
    row = conn.execute("SELECT text FROM page_texts WHERE document_id = ? AND page_no = ?", (doc["id"], page)).fetchone()
    if row is not None:
        return row["text"][:ZONE_CONTEXT_CHARS]
    path = layout_path(settings, doc["sha256"])
    pages = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    lines = pages[page - 1]["lines"] if page <= len(pages) else []
    return "\n".join(x["text"] for x in lines if x["decision"] not in ("repeated", "page_number"))[:ZONE_CONTEXT_CHARS]


ZONE_KINDS = ("figure", "keep", "important")
PURPOSES = ("learn", "illustrate")  # a figure: its description gives cards of its own; or it only illustrates the text


def add_zone(conn: sqlite3.Connection, doc_id: int, page: int, box: tuple[float, float, float, float],
             settings: Settings, now: int, kind: str = "figure", *, purpose: str = "learn", text: str | None = None) -> int:
    """Create a zone and queue its reading: a figure is described; a passage to keep alone ("keep") or an important one
    is transcribed, like a page. A figure given a `text` (the user's caption) is validated at once, without the model."""
    text = " ".join((text or "").split()) or None
    if text is None:
        prompt("zone" if kind == "figure" else "ocr")  # fails before anything is written
    with queue.immediate(conn):
        if conn.execute("SELECT COUNT(*) FROM page_zones WHERE document_id = ?", (doc_id,)).fetchone()[0] >= MAX_ZONES:
            raise ReadingError(f"trop de zones (au plus {MAX_ZONES})")
        zone_id = conn.execute(
            "INSERT INTO page_zones (document_id, page_no, x0, y0, x1, y1, kind, purpose, text, validated, edited, updated_at)"
            " VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (doc_id, page, *box, kind, purpose if kind == "figure" else "learn", text, int(text is not None),
             int(text is not None), now)).lastrowid
        if text is not None:
            _rechunk(conn, doc_id)
    if text is None:
        describe_zone(conn, doc_id, zone_id, settings, now)
    return zone_id


def set_purpose(conn: sqlite3.Connection, doc_id: int, zone_id: int, purpose: str, now: int) -> bool:
    """What a figure is for; True when the document's text changes (a validated figure: cut again)."""
    with queue.immediate(conn):
        old = conn.execute("SELECT kind, purpose, validated FROM page_zones WHERE document_id = ? AND id = ?",
                           (doc_id, zone_id)).fetchone()
        if old is None or old["kind"] != "figure":
            raise LookupError(zone_id)
        if old["purpose"] == purpose:
            return False
        conn.execute("UPDATE page_zones SET purpose = ?, updated_at = ? WHERE id = ?", (purpose, now, zone_id))
        if old["validated"]:
            _rechunk(conn, doc_id)
        return bool(old["validated"])


def describe_zone(conn: sqlite3.Connection, doc_id: int, zone_id: int, settings: Settings, now: int) -> int:
    """Queue the reading of a zone (0: already queued)."""
    doc = documents.get(conn, doc_id)
    with queue.immediate(conn):
        zone = conn.execute("SELECT * FROM page_zones WHERE document_id = ? AND id = ?", (doc_id, zone_id)).fetchone()
        if zone is None:
            raise LookupError(zone_id)
        if conn.execute("SELECT 1 FROM jobs WHERE zone_id = ? AND " + ACTIVE, (zone_id,)).fetchone():
            return 0
        if zone["kind"] == "figure":
            version, system = prompt("zone")
            context = _page_context(conn, settings, doc, zone["page_no"])
            user = (f"<page_text>\n{context}\n</page_text>\n\n" if context else "") + "Describe the figure in the image."
            schema, max_tokens = ZONE_SCHEMA, ZONE_MAX_TOKENS
        else:  # a passage: transcribed like a page (a piece of it)
            version, system = prompt("ocr")
            user, schema, max_tokens = "Transcribe this page.", SCHEMA, MAX_TOKENS
        request = LLMRequest(
            messages=[Message(role="system", content=system), Message(role="user", content=user, images=[f"zone:{zone_id}"])],
            output_schema=schema, num_ctx=min(NUM_CTX, settings.generation_max_ctx),
            temperature=0, think=False, max_tokens=max_tokens)
        job_id = queue.enqueue(conn, "ocr", settings.generation_model, request, now, context={"prompt_version": version})
        conn.execute("UPDATE jobs SET document_id = ?, page_no = ?, zone_id = ? WHERE id = ?",
                     (doc_id, zone["page_no"], zone_id, job_id))
    return 1


def cancel(conn: sqlite3.Connection, doc_id: int) -> int:
    """Drop the readings not finished (a late answer then gets a 404)."""
    return conn.execute("DELETE FROM jobs WHERE document_id = ? AND kind = 'ocr' AND status IN ('pending', 'leased')",
                        (doc_id,)).rowcount


RETRY_TEMPERATURE = 0.3


def retried(request: LLMRequest, attempt: int) -> LLMRequest:
    """The request of an `ocr` job at this attempt. At temperature 0 the model would give the same unusable answer again.
    A page or a passage: its tables asked as rows of cells (ROWS_SCHEMA), then warmer too; the others: warmer."""
    if attempt < 2:
        return request
    update: dict[str, Any] = {"temperature": RETRY_TEMPERATURE}
    if request.output_schema == SCHEMA:
        try:
            system = prompt("ocr-rows")[1]
        except ReadingError:  # a prompts folder of the user's, without it
            return request.model_copy(update=update)
        update = {"output_schema": ROWS_SCHEMA, "temperature": 0 if attempt == 2 else RETRY_TEMPERATURE,
                  "messages": [m.model_copy(update={"content": system}) if m.role == "system" else m for m in request.messages]}
    return request.model_copy(update=update)


def attach_images(conn: sqlite3.Connection, settings: Settings, request: LLMRequest) -> LLMRequest:
    """Replace the page references by the rendered pages (base64 JPEG). RenderError when impossible."""
    if not any(i.startswith(("page:", "zone:", "occlusion:")) for m in request.messages for i in m.images):
        return request

    def load(ref: str) -> str:
        clip = None
        if ref.startswith(("zone:", "occlusion:")):
            table = "page_zones" if ref.startswith("zone:") else "occlusions"
            zone = conn.execute(f"SELECT * FROM {table} WHERE id = ?", (int(ref.split(":")[1]),)).fetchone()
            if zone is None:
                raise RenderError("cette zone n'existe plus")
            doc_id, page, clip = zone["document_id"], zone["page_no"], tuple(zone[k] for k in ("x0", "y0", "x1", "y1"))
        elif ref.startswith("page:"):
            _, doc_id, page = ref.split(":")
        else:
            return ref
        doc = documents.get(conn, int(doc_id))
        if doc is None or doc["purged_at"]:
            raise RenderError("le PDF d'origine n'est plus disponible")
        path = render_page(settings, doc["sha256"], int(page), IMAGE_WIDTH, fmt="jpg", timeout=RENDER_TIMEOUT,
                           clip=clip)
        return base64.b64encode(Path(path).read_bytes()).decode()

    return request.model_copy(update={"messages": [
        m.model_copy(update={"images": [load(i) for i in m.images]}) for m in request.messages]})


# --- result ------------------------------------------------------------------------------------


def table_markdown(rows: Any) -> str:
    """The rows of a table as Markdown, the first one its header: as many cells in each, without the empty rows nor the
    empty columns at the end."""
    table = [[" ".join(c.split()).replace("|", "\\|") if isinstance(c, str) else "" for c in row]
             for row in (rows if isinstance(rows, list) else []) if isinstance(row, list)]
    table = [row for row in table if any(row)]
    width = max((i + 1 for row in table for i, c in enumerate(row) if c), default=0)
    if not width:
        return ""
    lines = ["| " + " | ".join((row + [""] * width)[:width]) + " |" for row in table]
    return "\n".join([lines[0], "|" + "---|" * width, *lines[1:]])


def to_markdown(data: dict) -> str:
    """The blocks as Markdown: what the user corrects, and what the chunking parses back."""
    blocks = data.get("blocks")
    if not isinstance(blocks, list):
        raise InvalidResult('clé "blocks" absente ou invalide')
    out = []
    for b in blocks:
        if isinstance(b, dict) and b.get("type") == "table" and "rows" in b:  # ROWS_SCHEMA
            out += filter(None, [table_markdown(b["rows"])])
            continue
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
    data = parse_content(raw)
    zone = None if job["zone_id"] is None else conn.execute(
        "SELECT kind, validated FROM page_zones WHERE id = ?", (job["zone_id"],)).fetchone()
    if zone is None or zone["kind"] != "figure":  # a page, or a passage of it
        text = to_markdown(data)
        if zone is not None and not text.strip():
            raise InvalidResult("aucun texte lu dans la zone")
    else:
        text = data.get("description")
        if not isinstance(text, str) or not text.strip():
            raise InvalidResult("description absente")
        text = text.strip()
    if len(text) > MAX_TEXT_CHARS:
        raise InvalidResult("texte lu anormalement long")
    version = conn.execute("SELECT json_extract(?, '$.prompt_version')", (job["context_json"],)).fetchone()[0]
    if any(isinstance(b, dict) and "rows" in b for b in data.get("blocks") or []):
        version = prompt("ocr-rows")[0]  # read by a later attempt (`retried`)
    if job["zone_id"] is not None:
        if zone is None:
            return  # removed meanwhile
        # an important passage only finds its place in the page's text: used at once, nothing to validate
        important = zone["kind"] == "important"
        conn.execute("UPDATE page_zones SET text = ?, validated = ?, edited = 0, model = ?, prompt_version = ?,"
                     " updated_at = ? WHERE id = ?", (text, int(important), job["model"], version or "?", now, job["zone_id"]))
        conn.execute("UPDATE card_drafts SET suggested_zone_id = NULL WHERE suggested_zone_id = ?", (job["zone_id"],))
        if zone["validated"] or important:
            _rechunk(conn, job["document_id"])
        return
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
    # during a generation, only with strict parts: the API checked that the page is not in a part being generated
    conn.execute("UPDATE documents SET status = ?, error = NULL WHERE id = ? AND (status IN (?, ?, ?, ?, ?)"
                 " OR (status = ? AND json_extract(prep_rules_json, '$.strict_parts') = 1))",
                 (documents.UPLOADED, doc_id, documents.CHUNKED, documents.ERROR,
                  documents.IN_REVIEW, documents.VALIDATED, documents.IN_ANKI, documents.GENERATING))


def validated(conn: sqlite3.Connection, doc_id: int) -> dict[str, dict]:
    """What the extraction uses: {"texts": {page: markdown}, "figures"|"illustrations"|"kept"|"marked": {page: [markdown,
    …]}} (the zones by kind: figures described to learn from, figures only illustrating the text, passages kept alone,
    important passages). "illustrations" only when there are some, so that the documents without any do not change."""
    texts = {r["page_no"]: r["text"] for r in conn.execute(
        "SELECT page_no, text FROM page_texts WHERE document_id = ? AND validated = 1 ORDER BY page_no", (doc_id,))}
    out: dict[str, dict] = {"texts": texts, "figures": {}, "kept": {}, "marked": {}}
    key = {"figure": "figures", "keep": "kept", "important": "marked"}
    for r in conn.execute("SELECT page_no, text, kind, purpose FROM page_zones WHERE document_id = ? AND validated = 1"
                          " ORDER BY page_no, y0, x0, id", (doc_id,)):
        name = "illustrations" if r["kind"] == "figure" and r["purpose"] == "illustrate" else key[r["kind"]]
        out.setdefault(name, {}).setdefault(r["page_no"], []).append(r["text"])
    return out


def rechunk_if_changed(conn: sqlite3.Connection, doc_id: int, used: dict[str, dict]) -> bool:
    """After an extraction that used these texts: chunk again when they changed meanwhile."""
    with queue.immediate(conn):
        if validated(conn, doc_id) == used:
            return False
        _rechunk(conn, doc_id)
        return True


def _target(doc_id: int, page: int | None, zone: int | None) -> tuple[str, tuple[int, int]]:
    """The row holding a text: a page's, or a zone's."""
    if zone is not None:
        return "page_zones WHERE document_id = ? AND id = ?", (doc_id, zone)
    return "page_texts WHERE document_id = ? AND page_no = ?", (doc_id, page)


def save_text(conn: sqlite3.Connection, doc_id: int, text: str, validated: bool, now: int, *,
              page: int | None = None, zone: int | None = None) -> bool:
    """True when what the document uses changed (validated or not, or a validated text)."""
    text = text.replace("\r\n", "\n").strip()
    where, key = _target(doc_id, page, zone)
    table, cond = where.split(" ", 1)
    with queue.immediate(conn):
        old = conn.execute(f"SELECT * FROM {where}", key).fetchone()
        if old is None or old["text"] is None:
            raise LookupError(key)
        conn.execute(f"UPDATE {table} SET text = ?, validated = ?, edited = ?, updated_at = ? {cond}",
                     (text, int(validated), int(old["edited"] or text != old["text"]), now, *key))
        changed = validated != bool(old["validated"]) or (validated and text != old["text"])
        if changed:
            _rechunk(conn, doc_id)
        if zone is not None and not validated:  # its proposals to cards no longer stand
            conn.execute("UPDATE card_drafts SET suggested_zone_id = NULL WHERE suggested_zone_id = ?", (zone,))
    return changed


def validate_all(conn: sqlite3.Connection, doc_id: int, now: int,
                 pages: tuple[int, int] | None = None) -> tuple[int, list[int]]:
    """(texts validated, the zones among them). `pages`: only those of this range (a part)."""
    a, b = pages or (0, 1 << 30)
    with queue.immediate(conn):
        zones = [r[0] for r in conn.execute("SELECT id FROM page_zones WHERE document_id = ? AND validated = 0 AND kind = 'figure'"
                                            " AND text IS NOT NULL AND page_no BETWEEN ? AND ? ORDER BY id", (doc_id, a, b))]
        n = sum(conn.execute(f"UPDATE {table} SET validated = 1, updated_at = ? WHERE document_id = ? AND validated = 0"
                             " AND text IS NOT NULL AND page_no BETWEEN ? AND ?", (now, doc_id, a, b)).rowcount
                for table in ("page_texts", "page_zones"))
        if n:
            _rechunk(conn, doc_id)
    return n, zones


def delete_text(conn: sqlite3.Connection, doc_id: int, *, page: int | None = None, zone: int | None = None) -> None:
    """A page goes back to its own text layer; a zone disappears, with its jobs."""
    where, key = _target(doc_id, page, zone)
    with queue.immediate(conn):
        old = conn.execute(f"DELETE FROM {where} RETURNING validated", key).fetchone()
        if old is not None and old["validated"]:
            _rechunk(conn, doc_id)


_JOB_STATES = {"pending": "waiting", "leased": "running", "failed": "failed"}


MAX_ANSWER_CHARS = 4000


def failure(job: sqlite3.Row | dict) -> dict[str, Any]:
    """Why a reading failed, to show the user: the attempts, and the last answer the model gave (when it gave one)."""
    out: dict[str, Any] = {"attempts": job["attempts"], "answer": None, "done_reason": None, "output_tokens": None}
    try:
        r = ollama.parse_response(json.loads(job["result_json"]))
    except (TypeError, ValueError, ollama.InvalidLLMResponse):
        return out  # no answer: the engine failed, or the lease expired
    out.update(answer=r.content[:MAX_ANSWER_CHARS], done_reason=r.done_reason, output_tokens=r.output_tokens)
    return out


def with_job(entry: dict, job: sqlite3.Row | dict | None) -> dict:
    entry["job"] = _JOB_STATES.get(job["status"]) if job is not None else None
    entry["error"] = job["error"] if entry["job"] == "failed" else None
    entry["failure"] = failure(job) if entry["job"] == "failed" else None
    return entry


def state(conn: sqlite3.Connection, doc_id: int) -> dict[str, Any]:
    """Per page and per zone: the text, and where the last reading stands (waiting, running, failed)."""
    jobs = {(r["page_no"], r["zone_id"]): r for r in conn.execute(
        "SELECT page_no, zone_id, status, error, attempts, result_json FROM jobs WHERE id IN"
        " (SELECT MAX(id) FROM jobs WHERE document_id = ? AND kind = 'ocr' GROUP BY page_no, zone_id)", (doc_id,))}

    def entry(r: sqlite3.Row | None) -> dict:
        return {"text": r["text"] if r else None, "validated": bool(r and r["validated"]), "edited": bool(r and r["edited"]),
                "prompt_version": r["prompt_version"] if r else None}

    rows = {r["page_no"]: r for r in conn.execute("SELECT * FROM page_texts WHERE document_id = ?", (doc_id,))}
    read = set(rows) | {p for (p, z), j in jobs.items() if z is None and j["status"] in _JOB_STATES}
    pages = {str(n): with_job(entry(rows.get(n)), jobs.get((n, None))) for n in sorted(read)}
    def found(r: sqlite3.Row) -> bool | None:
        """An important passage: found in the text read of its page (None: nothing to look in yet)."""
        page = rows.get(r["page_no"])
        if r["kind"] != "important" or not r["text"] or page is None:
            return None
        return highlights.mark_passage(page["text"], r["text"]) is not None

    zones = [with_job({**entry(r), **{k: r[k] for k in ("id", "x0", "y0", "x1", "y1", "kind", "purpose")}, "page": r["page_no"],
                       "found": found(r)}, jobs.get((r["page_no"], r["id"])))
             for r in conn.execute("SELECT * FROM page_zones WHERE document_id = ? ORDER BY page_no, y0, x0, id", (doc_id,))]
    everything = [*pages.values(), *zones]
    return {
        "pages": pages, "zones": zones,
        "active": sum(e["job"] in ("waiting", "running") for e in everything),
        "to_validate": sum(e["text"] is not None and not e["validated"] for e in everything),
    }
