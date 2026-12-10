"""Exporting and importing a profile or a document, with everything done on it (docs/design.md §7).

A profile: a YAML file, the profile as in profiles/*.yaml plus its lessons. A document: a `.cardfactory` file, a zip with
the PDF, the preparation, the texts read, the figures, the chunks, the cards and the jobs that made them (the generation
state depends on them). Not exported: what is computed again (page images, embeddings) or belongs to the instance (the
queue, the Anki collection's copy). The file comes from someone else: every part is checked, the import writes nothing
until all of it is valid, and in one transaction.
"""

from __future__ import annotations

import hashlib
import json
import os
import secrets
import sqlite3
import tempfile
import zipfile
from pathlib import Path
from typing import Any, BinaryIO

import yaml
from pydantic import ValidationError

from app import anki_export, documents, occlusion, profiles, review
from app.queue import immediate
from app.config import Settings
from app.pipeline.extractor import file_path, layout_path

FORMAT = 1
DOCUMENT_SUFFIX = ".cardfactory"
MAX_PROFILE_BYTES = 2 * 1024 * 1024
# Uncompressed, read into memory at import: far above real documents (a 356-page manual with its cards: data.json
# 0.7 MB, layout.json 0.05 MB), far below the app's 512 MB container. The PDF is never read into memory.
MAX_DATA_BYTES = 32 * 1024 * 1024
MAX_LAYOUT_BYTES = 32 * 1024 * 1024
MAX_EXTRA_BYTES = MAX_DATA_BYTES + MAX_LAYOUT_BYTES + 1024 * 1024  # a file: the PDF (MAX_UPLOAD_MB) and at most this


class TransferError(Exception):
    def __init__(self, message: str, status: int = 422):
        super().__init__(message)
        self.status = status


# --- profiles ---------------------------------------------------------------------------------------------------------


def export_profile(conn: sqlite3.Connection, profile_id: int) -> tuple[str, str]:
    """(file name, YAML): the profile as in profiles/*.yaml, under `profile`, and its lessons."""
    found = profiles.get(conn, profile_id)
    if found is None:
        raise TransferError("profil introuvable", 404)
    spec = found[1]
    rows = conn.execute("SELECT * FROM lessons WHERE profile_id = ? ORDER BY created_at, id", (profile_id,)).fetchall()
    lessons = [{"kind": r["kind"], "note_type": r["note_type"], "before": json.loads(r["before_json"]),
                **({"after": json.loads(r["after_json"])} if r["after_json"] else {}),
                "reason": r["reason"], "active": bool(r["active"]), "created_at": r["created_at"]} for r in rows]
    data = {"cardfactory": "profile", "format": FORMAT, "profile": spec.model_dump(), "lessons": lessons}
    head = f"# CardFactory: profile « {spec.name} », {len(lessons)} lesson(s). Import it from the Profiles page.\n"
    return f"{spec.name}.yaml", head + yaml.safe_dump(data, allow_unicode=True, sort_keys=False, width=120)


def _free_name(conn: sqlite3.Connection, name: str) -> str:
    if not profiles.name_taken(conn, name):
        return name
    for i in range(2, 1000):
        candidate = f"{name[:60]}-{i}"
        if not profiles.name_taken(conn, candidate):
            return candidate
    raise TransferError("trop de profils de ce nom")


def _spec(raw: Any) -> profiles.ProfileSpec:
    try:
        return profiles.ProfileSpec.model_validate(raw)
    except ValidationError as exc:
        err = exc.errors()[0]
        raise TransferError(f"profil invalide : {'.'.join(str(x) for x in err['loc'])} : {err['msg']}") from None


def _lesson_rows(raw: Any) -> list[tuple]:
    if not isinstance(raw, list):
        raise TransferError("leçons invalides : une liste est attendue")
    rows = []
    for x in raw:
        if not isinstance(x, dict) or x.get("kind") not in ("edit", "reject") or not isinstance(x.get("before"), dict) \
                or (x["kind"] == "edit") != isinstance(x.get("after"), dict) or not isinstance(x.get("note_type"), str):
            raise TransferError("leçon invalide dans le fichier")
        fields = lambda d: {str(k): str(v) for k, v in d.items()}  # noqa: E731
        rows.append((x["kind"], x["note_type"][:200], json.dumps(fields(x["before"]), ensure_ascii=False),
                     json.dumps(fields(x["after"]), ensure_ascii=False) if x["kind"] == "edit" else None,
                     str(x.get("reason") or "")[:300], 1 if x.get("active", True) else 0, int(x.get("created_at") or 0)))
    return rows


def import_profile(conn: sqlite3.Connection, content: bytes, now: int) -> dict:
    """A profile export, or a plain profile file (profiles/*.yaml). A name already taken gets a number."""
    if len(content) > MAX_PROFILE_BYTES:
        raise TransferError("fichier trop gros pour un profil", 413)
    try:
        data = yaml.safe_load(content.decode("utf-8"))
    except (UnicodeDecodeError, yaml.YAMLError):
        raise TransferError("ce fichier n'est pas un profil (YAML illisible)") from None
    if not isinstance(data, dict):
        raise TransferError("ce fichier n'est pas un profil")
    wrapped = data.get("cardfactory") == "profile"
    if wrapped and int(data.get("format") or 0) > FORMAT:
        raise TransferError("profil exporté par une version plus récente de CardFactory : mettez-la à jour")
    spec = _spec(data.get("profile") if wrapped else data)
    lesson_rows = _lesson_rows(data.get("lessons") or []) if wrapped else []
    with immediate(conn):
        name = _free_name(conn, spec.name)
        pid = profiles.create(conn, spec.model_copy(update={"name": name}), now)
        conn.executemany(
            "INSERT INTO lessons (profile_id, draft_id, kind, note_type, before_json, after_json, reason, active, created_at)"
            " VALUES (?, NULL, ?, ?, ?, ?, ?, ?, ?)", [(pid, *r) for r in lesson_rows])
    return {"id": pid, "name": name, "renamed": name != spec.name, "lessons": len(lesson_rows)}


# --- documents: export ------------------------------------------------------------------------------------------------

# The tables of a document, in the order of their dependencies.
DOC_TABLES = ("document_pages", "page_texts", "page_zones", "occlusions", "chunks", "jobs", "card_drafts")
ANKI_DRAFT = {"anki_state": "none", "anki_guid": None, "anki_note_id": None, "exported_at": None, "figure_media_synced": 0}
ANKI_OCCLUSION = {"anki_state": "none", "anki_guid": None, "anki_note_id": None, "exported_at": None, "media_synced": 0}


def _rows(conn: sqlite3.Connection, sql: str, *params: Any) -> list[dict]:
    return [dict(r) for r in conn.execute(sql, params)]


def export_document(conn: sqlite3.Connection, settings: Settings, doc_id: int, *, with_anki: bool) -> tuple[str, Path]:
    """(file name, temporary file to send then delete). `with_anki`: keep the cards' link to their Anki notes (a backup,
    the same collection); without it, the cards are as if never sent (to share)."""
    from app.main import APP_VERSION  # not at import time: app.main imports the routers

    doc = documents.get(conn, doc_id)
    if doc is None:
        raise TransferError("document introuvable", 404)
    if doc["status"] in (documents.UPLOADED, documents.EXTRACTING, documents.GENERATING) or conn.execute(
            "SELECT 1 FROM jobs j LEFT JOIN chunks c ON c.id = j.chunk_id LEFT JOIN occlusions o ON o.id = j.occlusion_id"
            " WHERE COALESCE(j.document_id, c.document_id, o.document_id) = ? AND j.status IN ('pending', 'leased')",
            (doc_id,)).fetchone():
        raise TransferError("le document est en cours de traitement (découpage, lecture ou génération) : "
                            "attendez la fin ou arrêtez-la", 409)
    instance = anki_export.instance_id(conn)
    chunks = "SELECT id FROM chunks WHERE document_id = ?"
    tables = {
        "document_pages": _rows(conn, "SELECT * FROM document_pages WHERE document_id = ? ORDER BY page_no", doc_id),
        "page_texts": _rows(conn, "SELECT * FROM page_texts WHERE document_id = ? ORDER BY page_no", doc_id),
        "page_zones": _rows(conn, "SELECT * FROM page_zones WHERE document_id = ? ORDER BY id", doc_id),
        "occlusions": _rows(conn, "SELECT * FROM occlusions WHERE document_id = ? ORDER BY id", doc_id),
        "chunks": _rows(conn, "SELECT * FROM chunks WHERE document_id = ? ORDER BY id", doc_id),
        # the jobs that made the cards: which chunks are generated, failed… (not the readings: their texts are here)
        "jobs": _rows(conn, f"SELECT * FROM jobs WHERE kind = 'generate' AND chunk_id IN ({chunks}) ORDER BY id", doc_id),
        "card_drafts": _rows(conn, f"SELECT * FROM card_drafts WHERE chunk_id IN ({chunks}) ORDER BY id", doc_id),
    }
    for d in tables["card_drafts"]:
        if with_anki:
            d["anki_guid"] = d["anki_guid"] or (anki_export.guid_for(instance, d["id"]) if d["anki_state"] != "none" else None)
        else:
            d.update(ANKI_DRAFT)
    for o in tables["occlusions"]:
        if with_anki:
            o["anki_guid"] = o["anki_guid"] or (occlusion.guid_for(instance, o["id"]) if o["anki_state"] != "none" else None)
        else:
            o.update(ANKI_OCCLUSION)
    found = profiles.get(conn, doc["profile_id"]) if doc["profile_id"] else None
    pdf = file_path(settings, doc["sha256"])
    layout = layout_path(settings, doc["sha256"])
    manifest = {
        "cardfactory": "document", "format": FORMAT, "app_version": APP_VERSION,
        "schema_version": conn.execute("SELECT MAX(version) FROM schema_version").fetchone()[0],
        "instance": instance, "with_anki": with_anki, "sha256": doc["sha256"],
        "pdf": not doc["purged_at"] and pdf.exists(), "layout": layout.exists(),
    }
    data = {"document": dict(doc), "profile": found[1].model_dump() if found else None, "tables": tables}
    if not with_anki:
        data["document"]["purge_after"] = None
    content = json.dumps(data, ensure_ascii=False).encode()
    if len(content) > MAX_DATA_BYTES:  # an export is always importable
        raise TransferError("document trop gros pour l'export", 413)
    fd, tmp = tempfile.mkstemp(suffix=DOCUMENT_SUFFIX, dir=settings.files_dir)
    os.close(fd)
    try:
        with zipfile.ZipFile(tmp, "w", compression=zipfile.ZIP_DEFLATED) as z:
            z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
            z.writestr("data.json", content)
            if manifest["pdf"]:
                z.write(pdf, "document.pdf", compress_type=zipfile.ZIP_STORED)  # already compressed
            if manifest["layout"]:
                z.write(layout, "layout.json")
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    name = "".join(ch if ch.isalnum() or ch in " -_." else "_" for ch in (doc["title"] or doc["filename"]))[:80].strip()
    return f"{name or 'document'}{DOCUMENT_SUFFIX}", Path(tmp)


# --- documents: import ------------------------------------------------------------------------------------------------


def _read(z: zipfile.ZipFile, name: str, limit: int) -> bytes | None:
    try:
        info = z.getinfo(name)
    except KeyError:
        return None
    if info.file_size > limit:
        raise TransferError(f"{name} trop gros dans le fichier", 413)
    with z.open(info) as f:
        out = f.read(limit + 1)
    if len(out) > limit:
        raise TransferError(f"{name} trop gros dans le fichier", 413)
    return out


def _extract_pdf(z: zipfile.ZipFile, settings: Settings) -> tuple[Path, str] | None:
    """document.pdf copied to a file next to its destination, by blocks, hashed on the way: never whole in memory.
    Returns (that file, its sha256); the caller moves or deletes it."""
    try:
        info = z.getinfo("document.pdf")
    except KeyError:
        return None
    limit = settings.max_upload_mb * 1024 * 1024
    if info.file_size > limit:
        raise TransferError("document.pdf trop gros dans le fichier", 413)
    incoming = settings.files_dir / ".incoming"
    incoming.mkdir(parents=True, exist_ok=True)
    tmp = incoming / f"{secrets.token_hex(8)}.pdf"
    digest, size, head = hashlib.sha256(), 0, b""
    try:
        with z.open(info) as src, tmp.open("wb") as out:
            while block := src.read(1024 * 1024):
                head = head or block[:5]
                size += len(block)
                if size > limit:
                    raise TransferError("document.pdf trop gros dans le fichier", 413)
                digest.update(block)
                out.write(block)
        if not head.startswith(b"%PDF"):
            raise TransferError("fichier abîmé : le PDF ne correspond pas")
    except BaseException:
        tmp.unlink(missing_ok=True)
        raise
    return tmp, digest.hexdigest()


def _load(path: Path | BinaryIO, settings: Settings) -> tuple[dict, dict, Path | None, bytes | None]:
    """(manifest, data, the PDF in a temporary file, layout); the caller deletes the PDF file if it does not keep it."""
    try:
        z = zipfile.ZipFile(path)
    except (zipfile.BadZipFile, OSError):
        raise TransferError(f"ce fichier n'est pas un document CardFactory ({DOCUMENT_SUFFIX})") from None
    with z:
        try:
            manifest = json.loads(_read(z, "manifest.json", 64 * 1024) or b"null")
            if not isinstance(manifest, dict) or manifest.get("cardfactory") != "document":
                raise TransferError(f"ce fichier n'est pas un document CardFactory ({DOCUMENT_SUFFIX})")
            if int(manifest.get("format") or 0) > FORMAT:
                raise TransferError("document exporté par une version plus récente de CardFactory : mettez-la à jour")
            data = json.loads(_read(z, "data.json", MAX_DATA_BYTES) or b"null")
            layout = _read(z, "layout.json", MAX_LAYOUT_BYTES) if manifest.get("layout") else None
            if not isinstance(data, dict) or not isinstance(data.get("document"), dict) \
                    or not isinstance(data.get("tables"), dict):
                raise TransferError("fichier abîmé : contenu inattendu")
            if layout is not None:
                try:
                    if not isinstance(json.loads(layout), list):
                        raise ValueError
                except ValueError:
                    raise TransferError("fichier abîmé : la mise en page est illisible") from None
            # last, once everything else is known to be good: the only part written to disk
            extracted = _extract_pdf(z, settings) if manifest.get("pdf") else None
        except (ValueError, zipfile.BadZipFile, OSError, EOFError) as exc:
            if isinstance(exc, TransferError):
                raise
            raise TransferError("fichier abîmé : illisible") from None
    pdf = None
    if manifest.get("pdf"):
        if extracted is None or extracted[1] != manifest.get("sha256"):
            if extracted is not None:
                extracted[0].unlink(missing_ok=True)
            raise TransferError("fichier abîmé : le PDF ne correspond pas")
        pdf = extracted[0]
    return manifest, data, pdf, layout


def _columns(conn: sqlite3.Connection, table: str) -> set[str]:
    return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}


def _insert(conn: sqlite3.Connection, table: str, row: dict, known: set[str]) -> int:
    unknown = set(row) - known
    if unknown:
        raise TransferError(f"fichier abîmé : colonne inconnue {table}.{sorted(unknown)[0]}")
    cols = list(row)
    return conn.execute(f"INSERT INTO {table} ({', '.join(cols)}) VALUES ({', '.join('?' * len(cols))})",
                        [row[c] for c in cols]).lastrowid


def _list(tables: dict, name: str) -> list[dict]:
    rows = tables.get(name) or []
    if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
        raise TransferError(f"fichier abîmé : {name}")
    return rows


def _guids_taken(conn: sqlite3.Connection, guids: set[str]) -> bool:
    """Is one of these Anki notes already a card here (the document imported again on its own instance)?"""
    if not guids:
        return False
    instance = anki_export.instance_id(conn)
    here = {r[0] for r in conn.execute("SELECT anki_guid FROM card_drafts WHERE anki_guid IS NOT NULL")}
    here |= {r[0] for r in conn.execute("SELECT anki_guid FROM occlusions WHERE anki_guid IS NOT NULL")}
    here |= {anki_export.guid_for(instance, r[0]) for r in conn.execute("SELECT id FROM card_drafts WHERE anki_state != 'none'")}
    here |= {occlusion.guid_for(instance, r[0]) for r in conn.execute("SELECT id FROM occlusions WHERE anki_state != 'none'")}
    return bool(guids & here)


def import_document(conn: sqlite3.Connection, settings: Settings, path: Path | BinaryIO, now: int) -> dict:
    """A new document with the state of the exported one; a copy if the same PDF is already here. Returns
    {id, title, profile, anki: kept|dropped|none, copy}."""
    manifest, data, pdf, layout = _load(path, settings)
    try:
        return _import(conn, settings, manifest, data, pdf, layout, now)
    finally:
        if pdf is not None:
            pdf.unlink(missing_ok=True)  # moved to its place, unless the import failed or the file was there


def _import(conn: sqlite3.Connection, settings: Settings, manifest: dict, data: dict, pdf: Path | None,
            layout: bytes | None, now: int) -> dict:
    doc_in = dict(data["document"])
    tables = {name: _list(data["tables"], name) for name in DOC_TABLES}
    spec = _spec(data["profile"]) if data.get("profile") else None
    guids = {r["anki_guid"] for name in ("card_drafts", "occlusions") for r in tables[name] if r.get("anki_guid")}

    files_written: list[Path] = []
    try:
        with immediate(conn):
            anki = "none"
            if guids:
                anki = "dropped" if _guids_taken(conn, guids) else "kept"
            # the profile: the same one if it is here unchanged, else a new one
            profile_id, profile_name = None, None
            if spec is not None:
                same = profiles.by_name(conn, spec.name)
                if same is not None and same[1] == spec:
                    profile_id, profile_name = same[0], spec.name
                else:
                    profile_name = _free_name(conn, spec.name)
                    profile_id = profiles.create(conn, spec.model_copy(update={"name": profile_name}), now)
            # the files, under the PDF's hash, or another key when this PDF is already a document here
            sha = str(manifest.get("sha256") or "")
            copy = conn.execute("SELECT 1 FROM documents WHERE sha256 = ?", (sha,)).fetchone() is not None
            key = secrets.token_hex(32) if copy or len(sha) != 64 else sha
            if pdf is not None:
                target = file_path(settings, key)
                if not target.exists():
                    target.parent.mkdir(parents=True, exist_ok=True)
                    os.replace(pdf, target)  # same file system (FILES_DIR): no copy
                    files_written.append(target)
            if layout is not None:
                target = layout_path(settings, key)
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(layout)
                files_written.append(target)

            known = {t: _columns(conn, t) for t in ("documents", *DOC_TABLES)}
            doc_in.pop("id", None)
            status = doc_in.get("status")
            doc_in.update({"sha256": key, "profile_id": profile_id, "created_at": now})
            if pdf is None:
                doc_in["purged_at"] = doc_in.get("purged_at") or now  # no PDF: as a purged document
            if layout is None and pdf is not None:
                doc_in["status"] = documents.UPLOADED  # chunked again here: the chunks stay, recognized by their text
            if copy:
                doc_in["title"] = f"{doc_in.get('title') or doc_in.get('filename') or 'Document'} (copie)"
                doc_in["title_custom"] = 1
            doc_id = _insert(conn, "documents", doc_in, known["documents"])

            for name in ("document_pages", "page_texts"):
                for r in tables[name]:
                    _insert(conn, name, {**r, "document_id": doc_id}, known[name])
            zones, occs, chunk_ids, job_ids = {}, {}, {}, {}
            for r in tables["page_zones"]:
                old = r.get("id")
                zones[old] = _insert(conn, "page_zones", {**{k: v for k, v in r.items() if k != "id"}, "document_id": doc_id},
                                     known["page_zones"])
            for r in tables["occlusions"]:
                row = {k: v for k, v in r.items() if k != "id"}
                if anki != "kept":
                    row.update(ANKI_OCCLUSION)
                occs[r.get("id")] = _insert(conn, "occlusions", {**row, "document_id": doc_id}, known["occlusions"])
            for r in tables["chunks"]:
                row = {k: v for k, v in r.items() if k != "id"}
                row.update({"document_id": doc_id, "idx": -10**9 - len(chunk_ids)})  # placed below, once the id is known
                new = _insert(conn, "chunks", row, known["chunks"])
                chunk_ids[r.get("id")] = new
                conn.execute("UPDATE chunks SET idx = ? WHERE id = ?", (r["idx"] if r.get("state") == "current" else -new, new))
            for r in tables["jobs"]:
                if r.get("status") not in ("done", "failed") or r.get("chunk_id") not in chunk_ids:
                    raise TransferError("fichier abîmé : une génération y est en cours")
                row = {k: v for k, v in r.items() if k not in ("id", "batch")}
                row.update({"chunk_id": chunk_ids[r["chunk_id"]], "document_id": None, "occlusion_id": None,
                            "zone_id": zones.get(r.get("zone_id")), "lease_until": None})
                new = _insert(conn, "jobs", row, known["jobs"])
                conn.execute("UPDATE jobs SET batch = ? WHERE id = ?", (new, new))
                job_ids[r.get("id")] = new
            next_id = documents.next_draft_id(conn)
            for i, r in enumerate(tables["card_drafts"]):
                if r.get("chunk_id") not in chunk_ids:
                    raise TransferError("fichier abîmé : une carte sans son morceau")
                row = {**r, "id": next_id + i, "chunk_id": chunk_ids[r["chunk_id"]], "job_id": job_ids.get(r.get("job_id")),
                       "zone_id": zones.get(r.get("zone_id")), "suggested_zone_id": zones.get(r.get("suggested_zone_id"))}
                if anki != "kept":
                    row.update(ANKI_DRAFT)
                _insert(conn, "card_drafts", row, known["card_drafts"])
            if anki != "kept" and status in (documents.IN_ANKI, documents.VALIDATED, documents.IN_REVIEW):
                conn.execute("UPDATE documents SET status = ? WHERE id = ?", (documents.IN_REVIEW, doc_id))
                review.refresh_status(conn, doc_id, now)
    except sqlite3.IntegrityError as exc:
        for f in files_written:
            f.unlink(missing_ok=True)
        raise TransferError(f"fichier abîmé : {exc}") from None
    except BaseException:
        for f in files_written:
            f.unlink(missing_ok=True)
        raise
    title = conn.execute("SELECT title, filename FROM documents WHERE id = ?", (doc_id,)).fetchone()
    return {"id": doc_id, "title": title["title"] or title["filename"], "profile": profile_name, "anki": anki, "copy": copy,
            "pdf": pdf is not None}

