"""Settings page API (session required): what can be changed, and read-only information."""

import json
import sqlite3
from typing import Annotated, Any

from fastapi import Body, Depends, HTTPException, Request

from app import runtime_settings
from app.api import protected
from app.deps import Clock, db_conn, get_clock
from app.queue import immediate

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
Now = Annotated[Clock, Depends(get_clock)]


def _versions() -> dict[str, str]:
    import anki.buildinfo
    import pymupdf

    from app.main import APP_VERSION

    return {"cardfactory": APP_VERSION, "anki": anki.buildinfo.version, "pymupdf": pymupdf.__version__}


def _worker(conn: sqlite3.Connection) -> dict[str, Any] | None:
    row = conn.execute("SELECT worker_id, config_json FROM worker_status ORDER BY last_seen DESC LIMIT 1").fetchone()
    if row is None:
        return None
    config = json.loads(row["config_json"]) if row["config_json"] else {}
    return {"id": row["worker_id"], "pinned": config.get("pinned", []), "effective": config.get("effective", {})}


def _payload(request: Request, conn: sqlite3.Connection) -> dict[str, Any]:
    base = request.app.state.base_settings
    s = request.app.state.settings
    overrides = runtime_settings.load(conn)
    return {
        "settings": runtime_settings.describe(base, overrides),
        "worker": _worker(conn),
        "info": {
            "paths": {"database": str(s.app_db_path), "collection": str(s.app_collection_dir),
                      "files": str(s.files_dir), "sync_base": str(s.sync_base), "profiles": str(s.profiles_dir)},
            "journal_mode": s.app_db_journal_mode,
            "anki": {"endpoint": s.anki_sync_endpoint, "username": s.anki_sync_username},
            # presence only, never the values
            "secrets": {"WORKER_TOKEN": bool(s.worker_token_value()), "APP_PASSWORD_HASH": bool(s.password_hash_value()),
                        "ANKI_SYNC_PASSWORD": bool(s.anki_sync_password_value())},
            "engine": s.worker_engine,
            "versions": _versions(),
        },
    }


@protected.get("/settings", tags=["settings"])
def get_settings_page(request: Request, conn: Conn) -> dict:
    return _payload(request, conn)


@protected.put("/settings", tags=["settings"])
def put_settings(changes: Annotated[dict[str, Any], Body()], request: Request, conn: Conn, clock: Now) -> dict:
    """{key: value} sets an override, {key: null} goes back to the default. All or nothing."""
    from app.main import apply_settings

    try:
        with immediate(conn):  # all or nothing
            overrides = runtime_settings.save(conn, changes, clock())
    except runtime_settings.SettingError as exc:
        raise HTTPException(422, str(exc)) from None
    apply_settings(request.app, overrides)
    return _payload(request, conn)
