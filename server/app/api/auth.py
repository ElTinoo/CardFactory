"""Login / logout for the web UI."""

import logging
import sqlite3
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, Field

from app.api import protected
from app.auth import sessions
from app.auth.passwords import verify_password
from app.config import Settings
from app.deps import (
    Clock,
    db_conn,
    get_app_settings,
    get_clock,
    require_password_configured,
    require_session,
    session_policy,
    set_session_cookie,
)

log = logging.getLogger("cardfactory.auth")

public = APIRouter(prefix="/api/auth", tags=["auth"])

Conn = Annotated[sqlite3.Connection, Depends(db_conn)]
AppSettings = Annotated[Settings, Depends(get_app_settings)]
Now = Annotated[Clock, Depends(get_clock)]


class LoginBody(BaseModel):
    password: str = Field(min_length=1, max_length=1024)


@public.post("/login", status_code=204, dependencies=[Depends(require_password_configured)])
def login(body: LoginBody, request: Request, response: Response, conn: Conn, settings: AppSettings, clock: Now):
    throttle = request.app.state.login_throttle
    now = clock()
    wait = throttle.retry_after(now)
    if wait:
        raise HTTPException(429, "too many failed logins", headers={"Retry-After": str(wait)})
    if not verify_password(body.password, settings.password_hash_value()):
        throttle.failure(now)
        log.warning("login refused")
        raise HTTPException(401, "wrong password")
    throttle.success()
    sessions.purge_expired(conn, now)
    token, expires_at = sessions.create(conn, session_policy(settings), now, request.headers.get("user-agent"))
    set_session_cookie(response, settings, token, expires_at, now)
    log.info("login succeeded")


@public.post("/logout", status_code=204)
def logout(request: Request, response: Response, conn: Conn, settings: AppSettings):
    sessions.revoke(conn, request.cookies.get(sessions.COOKIE_NAME))
    response.delete_cookie(
        sessions.COOKIE_NAME, path="/", secure=settings.session_cookie_secure, httponly=True, samesite="lax"
    )


@protected.get("/auth/me", tags=["auth"])
def me(expires_at: Annotated[int, Depends(require_session)]) -> dict:
    return {"authenticated": True, "expires_at": expires_at}
