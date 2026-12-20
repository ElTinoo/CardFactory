import logging
import sqlite3
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from fastapi import Depends, FastAPI, Request
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.concurrency import run_in_threadpool

from app import anki_export, runtime_settings, similar
from app.anki_bridge import AnkiBridge
from app.api import anki as _anki_routes  # noqa: F401  (registers its routes on `protected`)
from app.api import documents as _documents_routes  # noqa: F401
from app.api import generation as _generation_routes  # noqa: F401
from app.api import review as _review_routes  # noqa: F401
from app.api import settings as _settings_routes  # noqa: F401
from app.api import lab as _lab_routes  # noqa: F401
from app.api import is_public, protected
from app.api.auth import public as auth_router
from app.auth import sessions
from app.auth.throttle import LoginThrottle
from app.config import Settings, get_settings
from app.db.connection import connect
from app.db.migrate import current_version, migrate
from app.deps import Clock, db_conn, get_clock, session_policy, set_session_cookie, unix_now
from app.logging_setup import setup_logging
from app.maintenance import Maintenance
from app.pipeline.extractor import Extractor
from app.profiles import load_profiles
from app.worker_api.routes import router as worker_router

log = logging.getLogger("cardfactory")

APP_VERSION = "0.11.0"
WEB_DIR = Path(__file__).resolve().parents[1] / "web"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}
DOCS_PATHS = ("/docs", "/redoc")
CSP = (
    "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; connect-src 'self'; "
    "manifest-src 'self'; worker-src 'self'; object-src 'none'; base-uri 'none'; form-action 'self'; "
    "frame-ancestors 'none'"
)


def apply_settings(app: FastAPI, overrides: dict) -> Settings:
    """Put the configuration in force (environment + UI overrides) everywhere it is read."""
    current = runtime_settings.effective(app.state.base_settings, overrides)
    app.state.settings = current
    app.state.extractor.settings = current
    app.state.maintenance.settings = current
    app.state.anki.settings = current
    return current


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or get_settings()
    setup_logging(settings.log_level)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        conn = connect(settings.app_db_path, settings.app_db_journal_mode)
        try:
            version = migrate(conn)
            loaded = load_profiles(conn, settings.profiles_dir)
            overrides = runtime_settings.load(conn)
        finally:
            conn.close()
        apply_settings(app, overrides)
        if overrides:
            log.info("settings changed from the UI: %s", ", ".join(sorted(overrides)))
        log.info("profiles loaded from %s: %s", settings.profiles_dir, ", ".join(loaded) or "none")
        log.info("database ready at %s (schema v%d)", settings.app_db_path, version)
        if not settings.worker_token_value():
            log.warning("WORKER_TOKEN is not set: the worker API is disabled")
        if not settings.password_hash_value():
            log.warning("APP_PASSWORD_HASH is not set: the web UI is disabled")
        if settings.extractor_enabled:
            app.state.extractor.start()
        if settings.maintenance_enabled:
            app.state.maintenance.start()
        if app.state.anki.configured and settings.anki_sync_on_startup:
            app.state.anki.sync_in_background()
        elif not app.state.anki.configured:
            log.warning("Anki sync is not configured (ANKI_SYNC_ENDPOINT, ANKI_SYNC_USERNAME, ANKI_SYNC_PASSWORD)")
        try:
            yield
        finally:
            app.state.extractor.stop()
            app.state.maintenance.stop()
            app.state.anki.close()

    app = FastAPI(title="CardFactory", version=APP_VERSION, lifespan=lifespan)
    app.state.base_settings = settings  # the environment; app.state.settings adds the UI overrides
    app.state.settings = settings
    app.state.clock = unix_now
    app.state.login_throttle = LoginThrottle()
    app.state.worker_activity = {}  # worker id → the job it is on (POST /api/worker/activity); not kept on restart
    app.state.extractor = Extractor(settings)
    app.state.maintenance = Maintenance(settings, lambda: app.state.clock())
    app.state.anki = AnkiBridge(settings, clock=lambda: app.state.clock())
    anki_export.install_hooks(app.state.anki, settings, lambda: app.state.clock())
    similar.install_hooks(app.state.anki, settings)

    def _has_session(token: str | None) -> bool:
        conn = connect(settings.app_db_path, settings.app_db_journal_mode)
        try:
            return sessions.lookup(conn, token, session_policy(app.state.settings), app.state.clock()) is not None
        finally:
            conn.close()

    @app.middleware("http")
    async def require_session_for_api(request: Request, call_next):
        """Default deny for /api/*, before routing: a route that forgets its guard stays closed."""
        if not is_public(request.method, request.url.path):
            if not settings.password_hash_value():
                return JSONResponse({"detail": "web UI disabled: APP_PASSWORD_HASH is not configured"}, 503)
            token = request.cookies.get(sessions.COOKIE_NAME)
            if not await run_in_threadpool(_has_session, token):
                return JSONResponse({"detail": "not authenticated"}, status_code=401)
        return await call_next(request)

    # Declared last, so it runs first.
    @app.middleware("http")
    async def refuse_cross_origin_writes(request: Request, call_next):
        """CSRF guard on top of SameSite: a browser always sends Origin on cross-origin writes."""
        origin = request.headers.get("origin")
        if request.method not in SAFE_METHODS and origin is not None:
            if urlsplit(origin).netloc != request.headers.get("host", ""):
                return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        """Card text comes from an LLM: a strict CSP (no inline script) limits what injected text could do."""
        response = await call_next(request)
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        if not request.url.path.startswith(DOCS_PATHS):  # Swagger UI loads its scripts from a CDN
            response.headers.setdefault("Content-Security-Policy", CSP)
        return response

    app.include_router(worker_router)
    app.include_router(auth_router)
    # Routes are registered on `protected` at import time; include it last.
    app.include_router(protected)

    @app.get("/health")
    def health(conn: Annotated[sqlite3.Connection, Depends(db_conn)]):
        try:
            version = current_version(conn)
        except sqlite3.Error as exc:
            log.warning("health check: database error: %s", exc)
            return JSONResponse({"status": "error", "db": "error"}, status_code=503)
        return {"status": "ok", "db": "ok", "schema_version": version}

    @app.get("/login", include_in_schema=False)
    def login_page():
        return FileResponse(WEB_DIR / "login.html")

    @app.get("/", include_in_schema=False)
    def home(
        request: Request,
        conn: Annotated[sqlite3.Connection, Depends(db_conn)],
        clock: Annotated[Clock, Depends(get_clock)],
    ):
        token = request.cookies.get(sessions.COOKIE_NAME)
        now = clock()
        expires_at = (
            sessions.lookup(conn, token, session_policy(app.state.settings), now) if settings.password_hash_value() else None
        )
        if expires_at is None:
            return RedirectResponse("/login", status_code=303)
        response = FileResponse(WEB_DIR / "index.html", headers={"Cache-Control": "no-cache"})
        set_session_cookie(response, app.state.settings, token, expires_at, now)
        return response

    # The PWA shell: public files without data (the API stays behind the session).
    @app.get("/sw.js", include_in_schema=False)
    def service_worker():
        return FileResponse(WEB_DIR / "sw.js", media_type="text/javascript", headers={"Cache-Control": "no-cache"})

    @app.get("/manifest.webmanifest", include_in_schema=False)
    def manifest():
        return FileResponse(WEB_DIR / "manifest.webmanifest", media_type="application/manifest+json")

    app.mount("/static", StaticFiles(directory=WEB_DIR / "static"), name="static")
    return app
