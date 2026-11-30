"""Documents API: upload, extraction state, chunks (session required)."""

import hashlib
import logging
import os
import secrets
import sqlite3
from pathlib import Path
from typing import Annotated

from fastapi import Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field

from app import documents
from app.api import protected
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock
from app.pipeline.extractor import file_path

log = logging.getLogger("cardfactory.documents")

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Now = Annotated[Clock, Depends(get_clock)]

COPY_CHUNK = 1024 * 1024
PDF_MAGIC = b"%PDF-"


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
    status: str
    error: str | None
    pages: int | None
    size_bytes: int | None
    chunk_target_tokens: int | None
    created_at: int
    chunk_count: int | None = None
    ocr_pages: int | None = None
    drafts_total: int | None = None
    drafts_to_review: int | None = None
    drafts_kept: int | None = None  # accepted or edited
    drafts_to_send: int | None = None  # kept, not in Anki yet
    purge_after: int | None = None
    purged_at: int | None = None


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


class RenameBody(BaseModel):
    title: str = Field(min_length=1, max_length=200)


class ReextractBody(BaseModel):
    target_tokens: int | None = Field(default=None, ge=200, le=100_000)


def _doc_out(row: sqlite3.Row, **extra) -> dict:
    fields = DocumentOut.model_fields
    data = {k: row[k] for k in row.keys() if k in fields}
    return {**data, **extra}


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


@protected.get("/documents", tags=["documents"])
def list_documents(conn: Conn) -> list[DocumentOut]:
    return [
        DocumentOut(
            **_doc_out(
                r,
                chunk_count=r["chunk_count"],
                ocr_pages=r["ocr_pages"],
                drafts_total=r["drafts_total"],
                drafts_to_review=r["drafts_to_review"],
                drafts_kept=r["drafts_kept"],
                drafts_to_send=r["drafts_to_send"],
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
        ),
        page_info=[PageOut(**{k: p[k] for k in p.keys() if k in PageOut.model_fields}) for p in page_rows],
    )


@protected.get("/documents/{doc_id}/chunks", tags=["documents"])
def get_chunks(doc_id: int, conn: Conn) -> list[ChunkOut]:
    _get_or_404(conn, doc_id)
    return [
        ChunkOut(
            id=c["id"],
            idx=c["idx"],
            page_start=c["page_start"],
            page_end=c["page_end"],
            heading_path=c["heading_path"],
            tokens=max(1, len(c["text"]) // 4),
            text=c["text"],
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
    if documents.has_drafts(conn, doc_id):
        raise HTTPException(409, "cards were already generated from this document")
    documents.requeue(conn, doc_id, body.target_tokens)
    request.app.state.extractor.wake()
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


@protected.patch("/documents/{doc_id}", tags=["documents"])
def rename_document(doc_id: int, body: RenameBody, conn: Conn) -> DocumentOut:
    """The name shown in the UI. Cards already generated keep their source field and src:: tag."""
    _get_or_404(conn, doc_id)
    title = " ".join(body.title.split())
    if not title:
        raise HTTPException(422, "le nom ne peut pas être vide")
    conn.execute("UPDATE documents SET title = ? WHERE id = ?", (title, doc_id))
    return DocumentOut(**_doc_out(documents.get(conn, doc_id)))


@protected.delete("/documents/{doc_id}", status_code=204, tags=["documents"])
def delete_document(doc_id: int, conn: Conn, settings: AppSettings) -> None:
    row = _get_or_404(conn, doc_id)
    if row["status"] == documents.EXTRACTING:
        raise HTTPException(409, "extraction in progress")
    if documents.has_drafts(conn, doc_id):
        raise HTTPException(409, "cards were already generated from this document")
    documents.delete(conn, doc_id)
    file_path(settings, row["sha256"]).unlink(missing_ok=True)
    log.info("document %d deleted", doc_id)
