"""Documents API: upload, extraction state, chunks (session required)."""

import hashlib
import json
import logging
import os
import subprocess
import sys
import secrets
import sqlite3
from pathlib import Path
from typing import Annotated, Literal

from fastapi import Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse
from starlette.background import BackgroundTask
from pydantic import BaseModel, Field

from starlette.concurrency import run_in_threadpool

from app import anki_export, documents, figures, occlusion, parts, placement, profiles, queue, reading, review, transfer
from app.anki_bridge import AnkiError
from app.anki_bridge import Busy as AnkiBusy
from app.api import protected
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock
from app.pipeline import generation, pdf
from app.pipeline.extractor import SERVER_DIR, file_path, layout_path, remove_derived
from app.pipeline.render import RenderError, render_page

log = logging.getLogger("cardfactory.documents")

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Now = Annotated[Clock, Depends(get_clock)]

COPY_CHUNK = 1024 * 1024
PDF_MAGIC = b"%PDF-"
IMAGE_MAGIC = (b"\xff\xd8\xff", b"\x89PNG\r\n\x1a\n")
MAX_IMAGES = 200


class PageOut(BaseModel):
    page_no: int
    char_count: int
    image_count: int
    needs_ocr: bool
    excluded: str | None


class DocumentOut(BaseModel):
    id: int
    filename: str
    title: str | None
    deck: str | None = None  # where its cards go in Anki; set when the generation starts
    subdecks: bool = False  # in a sub-deck per part
    profile_id: int | None = None  # the profile of its generation; set by the first one
    status: str
    error: str | None
    pages: int | None
    size_bytes: int | None
    chunk_target_tokens: int | None
    created_at: int
    chunk_count: int | None = None
    ocr_pages: int | None = None
    texts_to_validate: int | None = None  # pages and figures read by the model, not validated yet
    readings_failed: int | None = None  # pages, figures and labels whose last reading by the model failed
    drafts_total: int | None = None
    drafts_to_review: int | None = None
    drafts_kept: int | None = None  # accepted or edited
    drafts_to_send: int | None = None  # kept, not in Anki yet
    drafts_to_export: int | None = None  # kept, new or changed since the last .apkg file
    part_count: int | None = None  # parts with text (app/parts.py)
    parts_in_anki: int | None = None  # parts whose kept cards are all in Anki, none left to review
    strict_parts: bool = False  # parts prepared and generated one by one (app/parts.py)
    auto_parts: bool = True  # the level-1 headings start parts (a new document: not until the user asks for it)
    purge_after: int | None = None
    purged_at: int | None = None
    reader_page: int | None = None  # where the reading stopped (the reader)
    # parts at each step (parts.progress): prepare, ready, running, review, reviewed, anki, aside; the list only
    progress: dict[str, int] | None = None


class DocumentDetail(DocumentOut):
    page_info: list[PageOut]


class ChunkOut(BaseModel):
    id: int
    idx: int
    page_start: int | None
    page_end: int | None
    heading_path: str | None
    tokens: int
    text: str
    read_pages: list[int] = []  # pages with a text or a figure read by the vision model
    part_no: int = 0
    part: str = ""


class Zone(BaseModel):
    page: int = Field(ge=1)
    mode: str = Field(pattern="^(exclude|keep|restore|important)$")
    x0: float
    y0: float
    x1: float
    y1: float


class Cut(BaseModel):
    """A part starts at the first line of the page at or below `y` (PDF points), or not (`cut` false); page 0 names the first part."""
    page: int = Field(ge=0)
    y: float
    cut: bool | None = None
    name: str = Field(default="", max_length=pdf.MAX_PART_NAME)
    aside: bool = False  # the part starting here is out of the plan: not generated unless asked for
    marked_only: bool = False  # only the zones the user circled ("keep") count in the part starting here


class PrepBody(BaseModel):
    """The user's corrections; pages: {"3": "exclude", "4": "include"}; zones in PDF points; cuts: where parts start."""
    pages: dict[str, str] = {}
    zones: list[Zone] = Field(default=[], max_length=pdf.MAX_ZONES)
    cuts: list[Cut] = Field(default=[], max_length=pdf.MAX_CUTS)
    strict_parts: bool | None = None  # every part a strict border of the chunks (app/parts.py); None: unchanged
    auto_parts: bool | None = None  # level-1 headings start parts (false once the user wrote the plan); None: unchanged


RENDER_WIDTHS = (160, 320, 480, 960, 1440, 2400)  # 160, 320: the pages of the parts view; 2400: the page viewer, zoomed in


class DocumentPatch(BaseModel):
    title: str | None = Field(default=None, min_length=1, max_length=200)
    deck: str | None = Field(default=None, max_length=1000)
    subdecks: bool | None = None  # one sub-deck per part, for the cards not in Anki yet


class ReextractBody(BaseModel):
    target_tokens: int | None = Field(default=None, ge=200, le=100_000)


def _doc_out(row: sqlite3.Row, **extra) -> dict:
    fields = DocumentOut.model_fields
    data = {k: row[k] for k in row.keys() if k in fields}
    return {**data, "strict_parts": parts.strict(row), "auto_parts": parts.auto(row), **extra}


def _get_or_404(conn: sqlite3.Connection, doc_id: int) -> sqlite3.Row:
    row = documents.get(conn, doc_id)
    if row is None:
        raise HTTPException(404, "document not found")
    return row


def _safe_name(name: str | None) -> str:
    base = Path(name or "document.pdf").name.strip() or "document.pdf"
    return base[:200]


@protected.post("/documents", status_code=201, tags=["documents"])
async def upload(
    request: Request,
    file: Annotated[UploadFile, File()],
    conn: Conn,
    settings: AppSettings,
    clock: Now,
) -> DocumentOut:
    max_bytes = settings.max_upload_mb * 1024 * 1024
    declared = request.headers.get("content-length")
    if declared and declared.isdigit() and int(declared) > max_bytes + 64 * 1024:
        raise HTTPException(413, f"file too large (max {settings.max_upload_mb} MB)")

    incoming = settings.files_dir / ".incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    tmp = incoming / f"{secrets.token_hex(8)}.part"
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        with open(tmp, "wb") as out:
            while chunk := await file.read(COPY_CHUNK):
                size += len(chunk)
                if size > max_bytes:
                    raise HTTPException(413, f"file too large (max {settings.max_upload_mb} MB)")
                if len(head) < len(PDF_MAGIC):
                    head += chunk[: len(PDF_MAGIC)]
                digest.update(chunk)
                out.write(chunk)
        if not head.startswith(PDF_MAGIC):
            raise HTTPException(415, "not a PDF file")
        sha256 = digest.hexdigest()
        existing = documents.by_sha256(conn, sha256)
        if existing is not None:
            return JSONResponse(
                {"detail": "document already uploaded", "id": existing["id"]}, status_code=409
            )
        os.replace(tmp, file_path(settings, sha256))
    finally:
        tmp.unlink(missing_ok=True)

    try:
        doc_id = documents.create(
            conn, filename=_safe_name(file.filename), sha256=sha256, size_bytes=size, now=clock()
        )
    except sqlite3.IntegrityError:  # the same file uploaded twice at the same moment
        existing = documents.by_sha256(conn, sha256)
        return JSONResponse({"detail": "document already uploaded", "id": existing["id"]}, status_code=409)
    log.info("document %d uploaded (%d bytes)", doc_id, size)
    request.app.state.extractor.wake()
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


@protected.post("/documents/images", status_code=201, tags=["documents"])
async def upload_images(
    request: Request,
    files: Annotated[list[UploadFile], File()],
    conn: Conn,
    settings: AppSettings,
    clock: Now,
) -> DocumentOut:
    """Photos or scans (JPEG, PNG) → one document, a page each, in the order received."""
    if len(files) > min(MAX_IMAGES, settings.max_pages):
        raise HTTPException(422, f"trop d'images (au plus {min(MAX_IMAGES, settings.max_pages)})")
    max_bytes = settings.max_upload_mb * 1024 * 1024
    incoming = settings.files_dir / ".incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    token, digest, total, parts = secrets.token_hex(8), hashlib.sha256(b"images"), 0, []
    pdf_tmp = incoming / f"{token}.part"
    try:
        for i, file in enumerate(files):
            part = incoming / f"{token}-{i}.part"
            parts.append(part)
            one, head = hashlib.sha256(), b""
            with open(part, "wb") as out:
                while data := await file.read(COPY_CHUNK):
                    total += len(data)
                    if total > max_bytes:
                        raise HTTPException(413, f"file too large (max {settings.max_upload_mb} MB)")
                    head = head or data[:8]
                    one.update(data)
                    out.write(data)
            if not head.startswith(IMAGE_MAGIC):
                raise HTTPException(415, f"{_safe_name(file.filename)} : ni JPEG ni PNG")
            digest.update(one.digest())
        sha256 = digest.hexdigest()  # of the images: the PDF made from them differs at each run
        existing = documents.by_sha256(conn, sha256)
        if existing is not None:
            return JSONResponse({"detail": "document already uploaded", "id": existing["id"]}, status_code=409)
        cmd = [sys.executable, "-m", "app.pipeline.images_child", str(pdf_tmp), *map(str, parts),
               "--max-memory-mb", str(settings.extract_max_memory_mb)]
        try:
            proc = await run_in_threadpool(subprocess.run, cmd, cwd=SERVER_DIR, capture_output=True, text=True,
                                           timeout=settings.extract_timeout, check=False)
        except subprocess.TimeoutExpired:
            raise HTTPException(422, "conversion des images trop longue") from None
        if proc.returncode != 0 or not pdf_tmp.exists():
            raise HTTPException(422, (proc.stderr.strip().splitlines() or ["image illisible"])[-1][:200])
        size = pdf_tmp.stat().st_size
        os.replace(pdf_tmp, file_path(settings, sha256))
    finally:
        for tmp in (*parts, pdf_tmp):
            tmp.unlink(missing_ok=True)
    try:
        doc_id = documents.create(conn, filename=_safe_name(files[0].filename), sha256=sha256, size_bytes=size, now=clock())
    except sqlite3.IntegrityError:
        existing = documents.by_sha256(conn, sha256)
        return JSONResponse({"detail": "document already uploaded", "id": existing["id"]}, status_code=409)
    log.info("document %d uploaded (%d images, %d bytes)", doc_id, len(files), size)
    request.app.state.extractor.wake()
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


class OrderBody(BaseModel):
    ids: list[int] = Field(max_length=10000)


class ReaderBody(BaseModel):
    page: int = Field(ge=1)


@protected.put("/documents/{doc_id}/reader", status_code=204, tags=["documents"])
def reader_page(doc_id: int, body: ReaderBody, conn: Conn) -> None:
    """Where the reading of the document stopped, to go on from there (on any device)."""
    row = _get_or_404(conn, doc_id)
    if row["pages"] and body.page > row["pages"]:
        raise HTTPException(422, "page hors du document")
    conn.execute("UPDATE documents SET reader_page = ? WHERE id = ?", (body.page, doc_id))


@protected.put("/documents/order", status_code=204, tags=["documents"])
def order_documents(body: OrderBody, conn: Conn) -> None:
    """The order of the home page (drag and drop): these documents first, in this order."""
    if len(set(body.ids)) != len(body.ids):
        raise HTTPException(422, "document en double")
    known = {r[0] for r in conn.execute("SELECT id FROM documents")}
    if not set(body.ids) <= known:
        raise HTTPException(409, "un document n'existe plus : rechargez la page")
    documents.reorder(conn, body.ids)


@protected.get("/documents", tags=["documents"])
def list_documents(conn: Conn, settings: AppSettings) -> list[DocumentOut]:
    def progress(r: sqlite3.Row) -> dict[str, int] | None:
        if r["status"] in ("uploaded", "extracting", "error"):
            return None
        return parts.progress(parts.overview(conn, settings, r, generation.parts(conn, r["id"])))

    return [
        DocumentOut(
            **_doc_out(
                r,
                chunk_count=r["chunk_count"],
                ocr_pages=r["ocr_pages"],
                texts_to_validate=r["texts_to_validate"],
                readings_failed=r["readings_failed"],
                drafts_total=r["drafts_total"],
                drafts_to_review=r["drafts_to_review"],
                drafts_kept=r["drafts_kept"],
                drafts_to_send=r["drafts_to_send"],
                drafts_to_export=r["drafts_to_export"],
                progress=progress(r),
            )
        )
        for r in documents.list_all(conn)
    ]


@protected.get("/documents/{doc_id}", tags=["documents"])
def get_document(doc_id: int, conn: Conn) -> DocumentDetail:
    row = _get_or_404(conn, doc_id)
    page_rows = documents.pages(conn, doc_id)
    return DocumentDetail(
        **_doc_out(
            row,
            chunk_count=len(documents.chunks(conn, doc_id)),
            ocr_pages=sum(p["needs_ocr"] for p in page_rows),
            texts_to_validate=reading.state(conn, doc_id)["to_validate"],
        ),
        page_info=[PageOut(**{k: p[k] for k in p.keys() if k in PageOut.model_fields}) for p in page_rows],
    )


@protected.get("/documents/{doc_id}/chunks", tags=["documents"])
def get_chunks(doc_id: int, conn: Conn) -> list[ChunkOut]:
    _get_or_404(conn, doc_id)
    used = reading.validated(conn, doc_id)
    read = sorted({*used["texts"], *used["figures"]})
    return [
        ChunkOut(
            id=c["id"],
            idx=c["idx"],
            page_start=c["page_start"],
            page_end=c["page_end"],
            heading_path=c["heading_path"],
            tokens=max(1, len(c["text"]) // 4),
            text=c["text"],
            part_no=c["part_no"],
            part=c["part"],
            read_pages=[n for n in read if (c["page_start"] or 0) <= n <= (c["page_end"] or 0)],
        )
        for c in documents.chunks(conn, doc_id)
    ]


@protected.post("/documents/{doc_id}/reextract", tags=["documents"])
def reextract(doc_id: int, body: ReextractBody, request: Request, conn: Conn) -> DocumentOut:
    row = _get_or_404(conn, doc_id)
    if row["status"] == documents.EXTRACTING:
        raise HTTPException(409, "extraction in progress")
    if row["purged_at"]:
        raise HTTPException(409, "le PDF d'origine a été purgé")
    if not documents.requeue(conn, doc_id, body.target_tokens):
        raise HTTPException(409, GENERATING)
    request.app.state.extractor.wake()
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


@protected.patch("/documents/{doc_id}", tags=["documents"])
def change_document(doc_id: int, body: DocumentPatch, conn: Conn) -> DocumentOut:
    """`title`: the name shown in the UI; cards already generated keep their source field and src:: tag.
    `deck`: for the cards not in Anki yet; those already there are never moved."""
    row = _get_or_404(conn, doc_id)
    title, deck = None, None
    if body.title is not None:
        title = " ".join(body.title.split())
        if not title:
            raise HTTPException(422, "le nom ne peut pas être vide")
    if body.deck is not None:
        if row["deck"] is None:
            raise HTTPException(409, "le paquet se choisit au lancement de la génération")
        try:
            deck = profiles.deck_path(body.deck, title or row["title"] or row["filename"])
        except profiles.ProfileError as exc:
            raise HTTPException(422, str(exc)) from None
    if body.subdecks is not None:
        conn.execute("UPDATE documents SET subdecks = ? WHERE id = ?", (int(body.subdecks), doc_id))
    if title:
        conn.execute("UPDATE documents SET title = ?, title_custom = 1 WHERE id = ?", (title, doc_id))
    if deck:
        conn.execute("UPDATE documents SET deck = ? WHERE id = ?", (deck, doc_id))
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


GENERATING = "la génération des cartes est en cours"


def _prep_lock(conn: sqlite3.Connection, settings: Settings, row: sqlite3.Row, pages: set[int] | None = None) -> str | None:
    """Why the preparation of these pages cannot change now (None: it can). With strict parts, only the pages of the parts
    being generated are locked (app/parts.py); `pages` None: the whole document."""
    return parts.lock_reason(conn, settings, row, pages)


def _doc_lock(conn: sqlite3.Connection, settings: Settings, row: sqlite3.Row) -> str | None:
    """What locks the whole preparation (with strict parts, only a purge: the pages are locked one by one)."""
    return _prep_lock(conn, settings, row, set() if parts.strict(row) else None)


@protected.get("/documents/{doc_id}/layout", tags=["documents"])
def get_layout(doc_id: int, conn: Conn, settings: AppSettings) -> dict:
    """What the extraction did page by page (line boxes and decisions), and the user's rules."""
    row = _get_or_404(conn, doc_id)
    path = layout_path(settings, row["sha256"])
    pages = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    return {"rules": json.loads(row["prep_rules_json"]) if row["prep_rules_json"] else {"pages": {}, "zones": []},
            "pages": pages, "locked": _doc_lock(conn, settings, row), "purged": bool(row["purged_at"]), "status": row["status"],
            "strict_parts": parts.strict(row),
            # page → the part being generated that locks it, and the parts with their pages
            "busy_pages": {str(k): v for k, v in parts.locked_pages(conn, settings, row).items()},
            "parts": parts.ranges(conn, settings, row)}


@protected.get("/documents/{doc_id}/placement", tags=["documents"])
def get_placement(doc_id: int, conn: Conn, settings: AppSettings) -> dict:
    """Where each card comes from on the pages (app/placement.py)."""
    return placement.locate(conn, settings, _get_or_404(conn, doc_id))


@protected.put("/documents/{doc_id}/preparation", tags=["documents"])
def set_preparation(doc_id: int, body: PrepBody, request: Request, conn: Conn, settings: AppSettings) -> DocumentOut:
    """Save the rules and chunk the document again with them. During a generation, only with strict parts and outside
    the pages of the parts being generated."""
    row = _get_or_404(conn, doc_id)
    if row["status"] == documents.EXTRACTING:
        raise HTTPException(409, "extraction in progress")
    try:
        old = pdf.Rules.parse(json.loads(row["prep_rules_json"]) if row["prep_rules_json"] else None)
        data = body.model_dump()
        for key in ("strict_parts", "auto_parts"):
            if data[key] is None:
                data[key] = getattr(old, key)
        rules = pdf.Rules.parse(data)
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from None
    locked = _prep_lock(conn, settings, row, pdf.Rules.changed_pages(old, rules))
    if locked:
        raise HTTPException(409, locked)
    if row["pages"] and (any(n > row["pages"] for n in rules.pages) or any(z.page > row["pages"] for z in rules.zones)):
        raise HTTPException(422, "page hors du document")
    with queue.immediate(conn):  # the extractor must not start between the two
        if not documents.requeue(conn, doc_id, None, during_generation=True):  # checked above, page by page
            raise HTTPException(409, GENERATING)
        conn.execute("UPDATE documents SET prep_rules_json = ? WHERE id = ?", (json.dumps(rules.to_dict()), doc_id))
    request.app.state.extractor.wake()
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


@protected.get("/documents/{doc_id}/pages/{page}/image", tags=["documents"])
def page_image(doc_id: int, page: int, conn: Conn, settings: AppSettings, w: int = 960,
               f: Literal["png", "jpg"] = "png"):
    """A page rendered to PNG in a child process (untrusted PDF), cached on disk. `f=jpg`: lighter, for the page viewer
    (a scanned page is a photo)."""
    row = _get_or_404(conn, doc_id)
    if row["purged_at"] or not file_path(settings, row["sha256"]).exists():
        raise HTTPException(410, "le PDF d'origine n'est plus disponible")
    if row["pages"] and not 1 <= page <= row["pages"]:
        raise HTTPException(404, "page inconnue")
    width = min(RENDER_WIDTHS, key=lambda x: abs(x - w))
    try:
        out = render_page(settings, row["sha256"], page, width, fmt=f)
    except RenderError as exc:
        raise HTTPException(500, str(exc)) from None
    return FileResponse(out, media_type="image/png" if f == "png" else "image/jpeg",
                        headers={"Cache-Control": "private, max-age=86400"})


# --- pages read by the vision model (app/reading.py) ---------------------------------------------


class ReadBody(BaseModel):
    pages: list[int] | None = Field(default=None, max_length=5000)  # None: every page without text


class PageTextBody(BaseModel):
    text: str = Field(max_length=reading.MAX_TEXT_CHARS)
    validated: bool


def _readable(conn: sqlite3.Connection, settings: Settings, doc_id: int, page: int | None = None, *,
              zone: int | None = None, pages: set[int] | None = None) -> sqlite3.Row:
    """The document, if the text of this page (or this zone's, or these pages) can change now."""
    row = _get_or_404(conn, doc_id)
    if page is not None and not 1 <= page <= (row["pages"] or 0):
        raise HTTPException(404, "page inconnue")
    if zone is not None:
        found = conn.execute("SELECT page_no FROM page_zones WHERE id = ? AND document_id = ?", (zone, doc_id)).fetchone()
        if found is None:
            raise HTTPException(404, "zone inconnue")
        page = found[0]
    touched = pages if pages is not None else ({page} if page is not None else None)
    locked = _prep_lock(conn, settings, row, touched)
    if locked:
        raise HTTPException(409, locked)
    return row


@protected.get("/documents/{doc_id}/reading", tags=["documents"])
def get_reading(doc_id: int, conn: Conn) -> dict:
    row = _get_or_404(conn, doc_id)
    state, occlusions = reading.state(conn, doc_id), occlusion.state(conn, doc_id)
    state["active"] += sum(o["job"] in ("waiting", "running") for o in occlusions)
    return {**state, "occlusions": occlusions, "status": row["status"]}


@protected.post("/documents/{doc_id}/reading", tags=["documents"])
def start_reading(doc_id: int, body: ReadBody, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    """Queue the reading of pages by the vision model; a text already there is replaced when the answer comes. During a
    generation, only pages without a validated text are read: the texts wait, not validated, for its end."""
    row = _get_or_404(conn, doc_id)
    if row["purged_at"]:
        raise HTTPException(409, "le PDF d'origine a été purgé")
    if body.pages is not None and any(not 1 <= n <= (row["pages"] or 0) for n in body.pages):
        raise HTTPException(422, "page hors du document")
    generating = row["status"] == documents.GENERATING
    if generating and parts.strict(row):  # only the pages of the parts being generated wait
        wanted = set(body.pages) if body.pages is not None else set(range(1, (row["pages"] or 0) + 1))
        generating = bool(wanted & set(parts.locked_pages(conn, settings, row)))
    try:
        return {"jobs": reading.start(conn, doc_id, body.pages, settings, clock(), keep_validated=generating)}
    except reading.ReadingError as exc:
        raise HTTPException(409, str(exc)) from None


@protected.delete("/documents/{doc_id}/reading", tags=["documents"])
def cancel_reading(doc_id: int, conn: Conn) -> dict:
    _get_or_404(conn, doc_id)
    return {"cancelled": reading.cancel(conn, doc_id) + occlusion.cancel(conn, doc_id)}


@protected.post("/documents/{doc_id}/reading/validate", tags=["documents"])
def validate_reading(doc_id: int, request: Request, conn: Conn, settings: AppSettings, clock: Now,
                     first: int | None = None, last: int | None = None) -> dict:
    """Validate every page read and figure described (`first`, `last`: only those of these pages, a part)."""
    span = (first or 1, last or 1 << 30)
    waiting = {r[0] for t in ("page_texts", "page_zones") for r in conn.execute(
        f"SELECT page_no FROM {t} WHERE document_id = ? AND validated = 0 AND text IS NOT NULL AND page_no BETWEEN ? AND ?",
        (doc_id, *span))}
    _readable(conn, settings, doc_id, pages=waiting)
    n, zones = reading.validate_all(conn, doc_id, clock(), span)
    request.app.state.extractor.wake()
    return {"validated": n, "proposed_to": sum(figures.suggest(conn, settings, z, clock()) for z in zones)}


@protected.put("/documents/{doc_id}/pages/{page}/text", status_code=204, tags=["documents"])
def save_page_text(doc_id: int, page: int, body: PageTextBody, request: Request, conn: Conn, settings: AppSettings,
                   clock: Now) -> None:
    _readable(conn, settings, doc_id, page)
    try:
        reading.save_text(conn, doc_id, body.text, body.validated, clock(), page=page)
    except LookupError:
        raise HTTPException(404, "cette page n'a pas été lue") from None
    request.app.state.extractor.wake()


@protected.delete("/documents/{doc_id}/pages/{page}/text", status_code=204, tags=["documents"])
def delete_page_text(doc_id: int, page: int, request: Request, conn: Conn, settings: AppSettings) -> None:
    _readable(conn, settings, doc_id, page)
    reading.delete_text(conn, doc_id, page=page)
    request.app.state.extractor.wake()


class FigureZone(BaseModel):
    page: int = Field(ge=1)
    x0: float
    y0: float
    x1: float
    y1: float
    kind: Literal["figure", "keep", "important"] = "figure"  # a figure to describe, a passage to keep alone, an important one
    purpose: Literal["learn", "illustrate"] = "learn"  # a figure: cards from its description too, or it only illustrates
    text: str | None = Field(default=None, max_length=2000)  # a figure: the user's caption, instead of the model's description


class FigurePurpose(BaseModel):
    purpose: Literal["learn", "illustrate"]


@protected.post("/documents/{doc_id}/zones", status_code=201, tags=["documents"])
def add_zone(doc_id: int, body: FigureZone, request: Request, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    """A zone drawn by the user (PDF points): the vision model describes the figure, or transcribes the passage; a
    figure given a caption is validated at once (proposed_to: as for a description validated)."""
    _readable(conn, settings, doc_id, body.page)
    if body.x1 - body.x0 < 4 or body.y1 - body.y0 < 4:
        raise HTTPException(422, "zone trop petite")
    caption = body.text if body.kind == "figure" and body.text and body.text.strip() else None
    try:
        zone_id = reading.add_zone(conn, doc_id, body.page, (body.x0, body.y0, body.x1, body.y1), settings, clock(),
                                   body.kind, purpose=body.purpose, text=caption)
    except reading.ReadingError as exc:
        raise HTTPException(409, str(exc)) from None
    if caption is None:
        return {"id": zone_id}
    request.app.state.extractor.wake()
    return {"id": zone_id, "proposed_to": figures.suggest(conn, settings, zone_id, clock())}


@protected.put("/documents/{doc_id}/zones/{zone_id}/purpose", tags=["documents"])
def set_zone_purpose(doc_id: int, zone_id: int, body: FigurePurpose, request: Request, conn: Conn, settings: AppSettings,
                     clock: Now) -> dict:
    """What a figure is for: its description gives cards of its own ("learn"), or it only illustrates the text."""
    _readable(conn, settings, doc_id, zone=zone_id)
    try:
        changed = reading.set_purpose(conn, doc_id, zone_id, body.purpose, clock())
    except LookupError:
        raise HTTPException(404, "ce n'est pas un schéma") from None
    if changed:
        request.app.state.extractor.wake()
    return {"changed": changed}


@protected.post("/documents/{doc_id}/zones/{zone_id}/reading", tags=["documents"])
def describe_zone(doc_id: int, zone_id: int, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    """Describe the zone again; its text is replaced when the answer comes."""
    _readable(conn, settings, doc_id, zone=zone_id)
    try:
        return {"jobs": reading.describe_zone(conn, doc_id, zone_id, settings, clock())}
    except LookupError:
        raise HTTPException(404, "zone inconnue") from None
    except reading.ReadingError as exc:
        raise HTTPException(409, str(exc)) from None


@protected.put("/documents/{doc_id}/zones/{zone_id}/text", tags=["documents"])
def save_zone_text(doc_id: int, zone_id: int, body: PageTextBody, request: Request, conn: Conn, settings: AppSettings,
                   clock: Now) -> dict:
    """proposed_to: the cards of its page the model is asked about (a figure validated once they exist)."""
    _readable(conn, settings, doc_id, zone=zone_id)
    try:
        changed = reading.save_text(conn, doc_id, body.text, body.validated, clock(), zone=zone_id)
    except LookupError:
        raise HTTPException(404, "cette zone n'a pas été décrite") from None
    request.app.state.extractor.wake()
    return {"proposed_to": figures.suggest(conn, settings, zone_id, clock()) if changed and body.validated else 0}


@protected.delete("/documents/{doc_id}/zones/{zone_id}", status_code=204, tags=["documents"])
def delete_zone(doc_id: int, zone_id: int, request: Request, conn: Conn, settings: AppSettings) -> None:
    _readable(conn, settings, doc_id, zone=zone_id)
    reading.delete_text(conn, doc_id, zone=zone_id)
    request.app.state.extractor.wake()


# --- figures whose labels are hidden (app/occlusion.py) --------------------------------------------


class Mask(BaseModel):
    label: str = Field(default="", max_length=occlusion.MAX_LABEL_CHARS)
    x0: float
    y0: float
    x1: float
    y1: float


class OcclusionBody(BaseModel):
    masks: list[Mask] = Field(max_length=occlusion.MAX_MASKS)
    title: str = Field(default="", max_length=occlusion.MAX_TITLE_CHARS)
    hide_all: bool = True
    validated: bool


def _occlusion_doc(conn: sqlite3.Connection, occlusion_id: int) -> sqlite3.Row:
    """The figure's document; unlike the rest of the preparation, figures can change after the generation."""
    try:
        row = _get_or_404(conn, occlusion.get(conn, occlusion_id)["document_id"])
    except LookupError:
        raise HTTPException(404, "schéma inconnu") from None
    return row


def _with_pdf(row: sqlite3.Row) -> sqlite3.Row:
    if row["purged_at"]:
        raise HTTPException(409, "le PDF d'origine a été purgé")
    return row


@protected.post("/documents/{doc_id}/occlusions", status_code=201, tags=["occlusions"])
def add_occlusion(doc_id: int, body: FigureZone, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    """A figure drawn by the user (PDF points): the vision model locates the labels to hide."""
    row = _with_pdf(_get_or_404(conn, doc_id))
    if not 1 <= body.page <= (row["pages"] or 0):
        raise HTTPException(404, "page inconnue")
    try:
        return {"id": occlusion.create(conn, row, body.page, (body.x0, body.y0, body.x1, body.y1), settings, clock())}
    except (occlusion.OcclusionError, reading.ReadingError) as exc:
        raise HTTPException(409, str(exc)) from None


@protected.post("/occlusions/{occlusion_id}/locate", tags=["occlusions"])
def locate_occlusion(occlusion_id: int, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    """Ask the model again; the masks are replaced when the answer comes."""
    _with_pdf(_occlusion_doc(conn, occlusion_id))
    try:
        return {"jobs": occlusion.locate(conn, occlusion_id, settings, clock())}
    except (occlusion.OcclusionError, reading.ReadingError) as exc:
        raise HTTPException(409, str(exc)) from None


@protected.put("/occlusions/{occlusion_id}", status_code=204, tags=["occlusions"])
def save_occlusion(occlusion_id: int, body: OcclusionBody, request: Request, conn: Conn, settings: AppSettings,
                   clock: Now) -> None:
    """The masks as corrected by the user; validated: one card per mask, ready for Anki."""
    row = _with_pdf(_occlusion_doc(conn, occlusion_id))
    try:
        occlusion.save(conn, occlusion_id, [m.model_dump() for m in body.masks], body.title, body.hide_all,
                       body.validated, settings, clock())
    except occlusion.OcclusionError as exc:
        raise HTTPException(409, str(exc)) from None
    review.refresh_status(conn, row["id"], clock(), request.app.state.settings.purge_after_days)


@protected.delete("/occlusions/{occlusion_id}", status_code=204, tags=["occlusions"])
def delete_occlusion(occlusion_id: int, request: Request, conn: Conn, clock: Now) -> None:
    row = _occlusion_doc(conn, occlusion_id)
    try:
        occlusion.delete(conn, occlusion_id)
    except occlusion.OcclusionError as exc:
        raise HTTPException(409, str(exc)) from None
    review.refresh_status(conn, row["id"], clock(), request.app.state.settings.purge_after_days)


@protected.get("/documents/{doc_id}/zones/{zone_id}/image", tags=["documents"])
def zone_image(doc_id: int, zone_id: int, conn: Conn, settings: AppSettings):
    """A described figure, as cards show it."""
    doc = _get_or_404(conn, doc_id)
    zone = conn.execute("SELECT * FROM page_zones WHERE id = ? AND document_id = ?", (zone_id, doc_id)).fetchone()
    if zone is None:
        raise HTTPException(404, "schéma introuvable")
    if doc["purged_at"] or not file_path(settings, doc["sha256"]).exists():
        raise HTTPException(410, "le PDF d'origine n'est plus disponible")
    try:
        out = figures.image_file(settings, doc["sha256"], zone)
    except RenderError as exc:
        raise HTTPException(500, str(exc)) from None
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@protected.get("/occlusions/{occlusion_id}/image", tags=["occlusions"])
def occlusion_image(occlusion_id: int, conn: Conn, settings: AppSettings):
    doc = _occlusion_doc(conn, occlusion_id)
    if doc["purged_at"] or not file_path(settings, doc["sha256"]).exists():
        raise HTTPException(410, "le PDF d'origine n'est plus disponible")
    try:
        out = occlusion.image_file(settings, {**dict(occlusion.get(conn, occlusion_id)), "sha256": doc["sha256"]})
    except RenderError as exc:
        raise HTTPException(500, str(exc)) from None
    return FileResponse(out, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=86400"})


@protected.delete("/documents/{doc_id}", status_code=204, tags=["documents"])
async def delete_document(doc_id: int, request: Request, conn: Conn, settings: AppSettings, anki: bool = False) -> None:
    """`?anki=true` also deletes from Anki the notes sent from this document (explicit choice of the user).
    If that fails, nothing is deleted."""
    row = _get_or_404(conn, doc_id)
    if row["status"] == documents.EXTRACTING:
        raise HTTPException(409, "extraction in progress")
    if anki:
        bridge = request.app.state.anki
        if not bridge.configured:
            raise HTTPException(503, "Anki sync is not configured")
        try:
            await run_in_threadpool(anki_export.remove_document_notes, conn, bridge, doc_id)
        except AnkiBusy:
            raise HTTPException(409, "une opération Anki est déjà en cours") from None
        except AnkiError as exc:
            raise HTTPException(502, f"suppression dans Anki impossible : {exc}") from None
    documents.delete(conn, doc_id)
    file_path(settings, row["sha256"]).unlink(missing_ok=True)
    remove_derived(settings, row["sha256"])
    log.info("document %d deleted", doc_id)


# --- export and import (app/transfer.py) -------------------------------------------------------------------------------


@protected.get("/documents/{doc_id}/export", tags=["documents"])
def export_document(doc_id: int, conn: Conn, settings: AppSettings, anki: bool = False) -> FileResponse:
    """The document and everything done on it, as a `.cardfactory` file. `anki`: keep the link to the Anki notes."""
    try:
        name, path = transfer.export_document(conn, settings, doc_id, with_anki=anki)
    except transfer.TransferError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return FileResponse(path, media_type="application/zip", filename=name, background=BackgroundTask(path.unlink, missing_ok=True))


@protected.post("/documents/import", status_code=201, tags=["documents"])
def import_document(request: Request, file: Annotated[UploadFile, File()], conn: Conn, settings: AppSettings,
                    clock: Now) -> dict:
    """A `.cardfactory` file: a new document with its state (a copy if this PDF is already here)."""
    # Read where it was received (on disk past 1 MB, in TMPDIR), without another copy.
    file.file.seek(0, os.SEEK_END)
    if file.file.tell() > settings.max_upload_mb * 1024 * 1024 + transfer.MAX_EXTRA_BYTES:
        raise HTTPException(413, "fichier trop gros")
    file.file.seek(0)
    try:
        result = transfer.import_document(conn, settings, file.file, clock())
    except transfer.TransferError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    request.app.state.extractor.wake()  # chunked again if the file had no layout
    log.info("document %s imported (%s)", result["id"], "copy" if result["copy"] else "new")
    return result
