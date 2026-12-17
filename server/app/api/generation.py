"""Profiles, card generation and drafts (session required)."""

import json
import sqlite3
from typing import Annotated

from fastapi import Body, Depends, File, HTTPException, Request, UploadFile
from fastapi.responses import Response
from pydantic import BaseModel, Field, ValidationError

from app import documents, lessons, parts, profiles, review, transfer
from app.api import protected
from app.config import Settings
from app.deps import Clock, db_conn, get_app_settings, get_clock
from app.pipeline import generation

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Now = Annotated[Clock, Depends(get_clock)]


class GenerateBody(BaseModel):
    profile_id: int
    deck: str | None = Field(default=None, max_length=1000)  # None: the profile's


def available_note_types(request: Request):
    """Those of the user's collection; without a sync server, Basic and Cloze (exported as .apkg)."""
    bridge = request.app.state.anki
    available = bridge.snapshot().notetypes
    if not available and not bridge.configured:
        return list(profiles.DEFAULT_NOTE_TYPES)
    if not available:
        raise HTTPException(409, "aucune copie de la collection Anki téléchargée : lancez d'abord une synchro (pastille Anki)")
    return available


@protected.get("/profiles", tags=["generation"])
def list_profiles(conn: Conn, settings: AppSettings) -> list[dict]:
    """`default`: the profile preselected in the UI (DEFAULT_PROFILE / settings page, else the first one that is not
    a domain example, "exemple-*": on another subject, its learning goal makes the model select nothing);
    `origin`: file (profiles/*.yaml) or ui; `documents`: how many documents use it."""
    found = profiles.list_all(conn)
    names = [spec.name for _, spec in found]
    default = profiles.default_name(names, settings.default_profile)
    meta = {r["id"]: r for r in conn.execute("SELECT id, origin, updated_at FROM profiles")}
    lessons_count = dict(conn.execute("SELECT profile_id, COUNT(*) FROM lessons WHERE active = 1 GROUP BY profile_id").fetchall())
    return [{"id": pid, **spec.model_dump(), "default": spec.name == default, "origin": meta[pid]["origin"],
             "updated_at": meta[pid]["updated_at"], "documents": profiles.usage(conn, pid),
             "lessons": lessons_count.get(pid, 0)} for pid, spec in found]


def _spec(body: dict) -> profiles.ProfileSpec:
    try:
        return profiles.ProfileSpec.model_validate(body)
    except ValidationError as exc:
        err = exc.errors()[0]
        where = ".".join(str(x) for x in err["loc"])
        raise HTTPException(422, f"{where} : {err['msg']}") from None


def _profile_out(conn, pid: int) -> dict:
    found = profiles.get(conn, pid)
    if found is None:
        raise HTTPException(404, "profil introuvable")
    row = conn.execute("SELECT origin, updated_at FROM profiles WHERE id = ?", (pid,)).fetchone()
    return {"id": pid, **found[1].model_dump(), "origin": row["origin"], "updated_at": row["updated_at"],
            "documents": profiles.usage(conn, pid)}


@protected.get("/prompts", tags=["generation"])
def list_prompts() -> dict:
    """Versions of the base prompt (prompts/<version>/), and the current one."""
    from app import prompts as prompt_files

    return {"versions": prompt_files.versions(generation.PROMPTS_DIR), "current": generation.PROMPT_VERSION}


@protected.get("/profiles/{profile_id}", tags=["generation"])
def get_profile(profile_id: int, conn: Conn) -> dict:
    return _profile_out(conn, profile_id)


@protected.post("/profiles", status_code=201, tags=["generation"])
def create_profile(body: Annotated[dict, Body()], conn: Conn, clock: Now) -> dict:
    try:
        pid = profiles.create(conn, _spec(body), clock())
    except profiles.ProfileError as exc:
        raise HTTPException(409, str(exc)) from None
    return _profile_out(conn, pid)


@protected.put("/profiles/{profile_id}", tags=["generation"])
def update_profile(profile_id: int, body: Annotated[dict, Body()], conn: Conn, clock: Now) -> dict:
    _profile_out(conn, profile_id)
    try:
        profiles.update(conn, profile_id, _spec(body), clock())
    except profiles.ProfileError as exc:
        raise HTTPException(409, str(exc)) from None
    return _profile_out(conn, profile_id)


@protected.post("/profiles/{profile_id}/duplicate", status_code=201, tags=["generation"])
def duplicate_profile(profile_id: int, conn: Conn, clock: Now) -> dict:
    found = profiles.get(conn, profile_id)
    if found is None:
        raise HTTPException(404, "profil introuvable")
    spec = found[1]
    copy = spec.model_copy(update={"name": profiles.free_name(conn, spec.name),
                                   "description": (spec.description + " (copie)").strip()})
    new = profiles.create(conn, copy, clock())
    lessons.copy_to(conn, profile_id, new)  # the copy learns what the original learned
    return _profile_out(conn, new)


@protected.delete("/profiles/{profile_id}", status_code=204, tags=["generation"])
def delete_profile(profile_id: int, conn: Conn) -> None:
    _profile_out(conn, profile_id)
    try:
        profiles.delete(conn, profile_id)
    except profiles.ProfileError as exc:
        raise HTTPException(409, str(exc)) from None


@protected.post("/documents/{doc_id}/generate", tags=["generation"])
def generate(doc_id: int, body: GenerateBody, request: Request, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    try:
        jobs = generation.start_generation(conn, doc_id, body.profile_id, available_note_types(request), settings, clock(),
                                           body.deck)
    except generation.GenerationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"jobs": jobs, **generation.progress(conn, doc_id, generation.left_out(conn, settings, doc_id))}


class ChangesBody(BaseModel):
    replace: int = Field(ge=0)  # how many cards the user agreed to delete


@protected.post("/documents/{doc_id}/generate-changes", tags=["generation"])
def generate_changes(doc_id: int, body: ChangesBody, request: Request, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    """After a change of the preparation: cards for the new chunks, instead of those not reviewed of the chunks gone."""
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    try:
        jobs, deleted = generation.generate_changes(conn, doc_id, body.replace, lambda: available_note_types(request),
                                                    settings, clock())
    except generation.GenerationError as exc:
        raise HTTPException(409, str(exc)) from None
    review.refresh_status(conn, doc_id, clock(), settings.purge_after_days)
    return {"jobs": jobs, "deleted": deleted, **generation.progress(conn, doc_id, generation.left_out(conn, settings, doc_id))}


class RegenerateBody(BaseModel):
    replace: int = Field(ge=0)  # how many cards not reviewed the user agreed to lose
    profile_id: int | None = None  # None: the document's


class PartGenerateBody(BaseModel):
    replace: int = Field(default=0, ge=0)  # cards not reviewed of passages gone from the part, that the user agreed to lose
    profile_id: int | None = None  # None: the document's (required for its first generation)
    deck: str | None = Field(default=None, max_length=500)  # the first generation only; None: the profile's


@protected.get("/documents/{doc_id}/parts", tags=["generation"])
def document_parts(doc_id: int, conn: Conn, settings: AppSettings) -> list[dict]:
    """Every part, with its pages, what is left to prepare, its chunks and cards, and its state (app/parts.py)."""
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise HTTPException(404, "document not found")
    generation.refresh_document_status(conn, doc_id)
    return parts.overview(conn, settings, doc, generation.parts(conn, doc_id))


@protected.post("/documents/{doc_id}/parts/{part_no}/generate", tags=["generation"])
def generate_part(doc_id: int, part_no: int, body: PartGenerateBody, request: Request, conn: Conn, settings: AppSettings,
                  clock: Now) -> dict:
    """Generate the chunks of one part without cards yet; another part may be being generated (strict parts)."""
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    try:
        jobs, deleted = generation.generate_part(conn, doc_id, part_no, body.replace, body.profile_id, body.deck,
                                                 lambda: available_note_types(request), settings, clock())
    except generation.GenerationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"jobs": jobs, "deleted": deleted, **generation.progress(conn, doc_id, generation.left_out(conn, settings, doc_id))}


@protected.post("/documents/{doc_id}/parts/{part_no}/regenerate", tags=["generation"])
def regenerate_part(doc_id: int, part_no: int, body: RegenerateBody, request: Request, conn: Conn, settings: AppSettings,
                    clock: Now) -> dict:
    """Generate the cards of one part again; those already reviewed stay."""
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    try:
        jobs, deleted = generation.regenerate_part(conn, doc_id, part_no, body.replace, body.profile_id,
                                                   lambda: available_note_types(request), settings, clock())
    except generation.GenerationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"jobs": jobs, "deleted": deleted, **generation.progress(conn, doc_id, generation.left_out(conn, settings, doc_id))}


@protected.post("/documents/{doc_id}/retry-failed", tags=["generation"])
def retry_failed(doc_id: int, request: Request, conn: Conn, settings: AppSettings, clock: Now) -> dict:
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    try:
        jobs = generation.retry_failed(conn, doc_id, available_note_types(request), settings, clock())
    except generation.GenerationError as exc:
        raise HTTPException(409, str(exc)) from None
    return {"jobs": jobs, **generation.progress(conn, doc_id, generation.left_out(conn, settings, doc_id))}


@protected.get("/documents/{doc_id}/generation", tags=["generation"])
def generation_progress(doc_id: int, conn: Conn, settings: AppSettings) -> dict:
    doc = documents.get(conn, doc_id)
    if doc is None:
        raise HTTPException(404, "document not found")
    generation.refresh_document_status(conn, doc_id)  # covers jobs failed by lease expiry
    return {"status": documents.get(conn, doc_id)["status"], **generation.progress(conn, doc_id, generation.left_out(conn, settings, doc_id))}


@protected.get("/documents/{doc_id}/drafts", tags=["generation"])
def drafts(doc_id: int, conn: Conn) -> list[dict]:
    if documents.get(conn, doc_id) is None:
        raise HTTPException(404, "document not found")
    rows = conn.execute(
        "SELECT d.*, c.idx AS chunk_idx, c.page_start, c.page_end, c.heading_path"
        " FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id WHERE c.document_id = ? ORDER BY c.idx < 0, ABS(c.idx), d.id",
        (doc_id,),
    ).fetchall()
    return [
        {
            "id": r["id"],
            "chunk_idx": r["chunk_idx"],
            "pages": [r["page_start"], r["page_end"]],
            "heading_path": r["heading_path"],
            "note_type": r["note_type"],
            "fields": json.loads(r["fields_json"]),
            "tags": r["tags"],
            "importance": r["importance"],
            "source_excerpt": r["source_excerpt"],
            "excerpt_found": None if r["excerpt_found"] is None else bool(r["excerpt_found"]),
            "status": r["status"],
        }
        for r in rows
    ]


@protected.get("/profiles/{profile_id}/export", tags=["generation"])
def export_profile(profile_id: int, conn: Conn) -> Response:
    """The profile and its lessons, as YAML (app/transfer.py)."""
    try:
        name, text = transfer.export_profile(conn, profile_id)
    except transfer.TransferError as exc:
        raise HTTPException(exc.status, str(exc)) from None
    return Response(text, media_type="application/yaml; charset=utf-8",
                    headers={"Content-Disposition": f'attachment; filename="{name}"'})


@protected.post("/profiles/import", status_code=201, tags=["generation"])
def import_profile(file: Annotated[UploadFile, File()], conn: Conn, clock: Now) -> dict:
    """A profile export, or a profile file like profiles/*.yaml: a new profile (a number added to a name taken)."""
    content = file.file.read(transfer.MAX_PROFILE_BYTES + 1)
    try:
        return transfer.import_profile(conn, content, clock())
    except transfer.TransferError as exc:
        raise HTTPException(exc.status, str(exc)) from None
