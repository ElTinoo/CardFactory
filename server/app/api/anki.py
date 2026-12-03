"""Anki API: sync state, manual sync, decks and note types (session required)."""

import sqlite3
import unicodedata
from dataclasses import asdict
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response
from starlette.concurrency import run_in_threadpool

from app import anki_export, anki_package, documents, profiles
from app.anki_bridge import AnkiError, Busy
from app.api import protected
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
Now = Annotated[Clock, Depends(get_clock)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]


def _bridge(request: Request):
    return request.app.state.anki


@protected.get("/anki/status", tags=["anki"])
def status(request: Request) -> dict:
    return _bridge(request).status_dict()


@protected.post("/anki/sync", tags=["anki"])
async def sync(request: Request) -> dict:
    bridge = _bridge(request)
    if not bridge.configured:
        raise HTTPException(503, "Anki sync is not configured")
    try:
        result = await run_in_threadpool(bridge.sync, wait=False)
    except Busy:
        raise HTTPException(409, "une opération Anki est déjà en cours") from None
    except AnkiError as exc:
        raise HTTPException(502, str(exc)) from None
    return {"result": result.kind, "server_message": result.server_message or None}


@protected.get("/anki/decks", tags=["anki"])
def decks(request: Request) -> list[dict]:
    return [asdict(d) for d in _bridge(request).snapshot().decks]


@protected.get("/anki/notetypes", tags=["anki"])
def notetypes(request: Request) -> list[dict]:
    return [asdict(n) for n in _bridge(request).snapshot().notetypes]


@protected.post("/documents/{doc_id}/send-to-anki", tags=["anki"])
async def send_to_anki(doc_id: int, request: Request, conn: Conn, clock: Now) -> dict:
    """Sync → add the kept cards of the document → sync (docs/design.md §8)."""
    bridge = _bridge(request)
    if not bridge.configured:
        raise HTTPException(503, "Anki sync is not configured")
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    try:
        result = await run_in_threadpool(anki_export.send_document, conn, bridge, doc_id, clock())
    except Busy:
        raise HTTPException(409, "une opération Anki est déjà en cours") from None
    except AnkiError as exc:
        raise HTTPException(502, str(exc)) from None
    return {**asdict(result), "status": documents.get(conn, doc_id)["status"]}


@protected.post("/documents/{doc_id}/apkg", tags=["anki"])
def export_apkg(doc_id: int, conn: Conn, settings: AppSettings, clock: Now) -> Response:
    """Every kept card of the document as a file to import into Anki; marks them as exported."""
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise HTTPException(404, "document not found")
    try:
        data, count = anki_package.build(conn, doc_id, settings, clock())
    except anki_package.NothingToExport as exc:
        raise HTTPException(409, str(exc)) from None
    title = unicodedata.normalize("NFKD", doc["title"] or doc["filename"])  # "marées" → "marees", not "mares"
    name = profiles.slug(title.encode("ascii", "ignore").decode())
    return Response(data, media_type="application/octet-stream", headers={
        "Content-Disposition": f'attachment; filename="{name}.apkg"', "X-Card-Count": str(count),
        "Cache-Control": "no-store"})
