"""Shared FastAPI dependencies."""

import sqlite3
import time
from collections.abc import Callable, Iterator
from typing import Annotated

from fastapi import Depends, HTTPException, Request, Response

from app.auth import sessions
from app.config import Settings
from app.db.connection import connect

Clock = Callable[[], int]


def unix_now() -> int:
    return int(time.time())


def get_clock(request: Request) -> Clock:
    """app.state.clock: replaced in tests to simulate the passage of time."""
    return request.app.state.clock


def get_app_settings(request: Request) -> Settings:
    return request.app.state.settings


def db_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """One SQLite connection per request (cheap, and avoids sharing across threads)."""
    settings: Settings = request.app.state.settings
    conn = connect(settings.app_db_path, settings.app_db_journal_mode)
    try:
        yield conn
    finally:
        conn.close()


def session_policy(settings: Settings) -> sessions.SessionPolicy:
    return sessions.SessionPolicy(
        idle_seconds=settings.session_idle_hours * 3600,
        max_seconds=settings.session_max_days * 86400,
    )


def set_session_cookie(response: Response, settings: Settings, token: str, expires_at: int, now: int) -> None:
    response.set_cookie(
        sessions.COOKIE_NAME,
        token,
        max_age=max(0, expires_at - now),
        path="/",
        secure=settings.session_cookie_secure,
        httponly=True,
        samesite="lax",
    )


def require_password_configured(settings: Annotated[Settings, Depends(get_app_settings)]) -> None:
    if not settings.password_hash_value():
        raise HTTPException(503, "web UI disabled: APP_PASSWORD_HASH is not configured")


def require_session(
    request: Request,
    response: Response,
    settings: Annotated[Settings, Depends(get_app_settings)],
    conn: Annotated[sqlite3.Connection, Depends(db_conn)],
    clock: Annotated[Clock, Depends(get_clock)],
    _: Annotated[None, Depends(require_password_configured)],
) -> int:
    """Reject requests without a valid session; extend the cookie when the session is extended."""
    token = request.cookies.get(sessions.COOKIE_NAME)
    now = clock()
    expires_at = sessions.lookup(conn, token, session_policy(settings), now)
    if expires_at is None:
        raise HTTPException(401, "not authenticated")
    set_session_cookie(response, settings, token, expires_at, now)
    return expires_at
