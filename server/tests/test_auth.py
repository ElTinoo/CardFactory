import re

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient
from pydantic import ValidationError

from app.api import PUBLIC_PREFIXES, PUBLIC_ROUTES
from app.auth import passwords, sessions
from app.auth.throttle import FIRST_LOCK, MAX_FAILURES, MAX_LOCK, LoginThrottle
from app.config import Settings
from app.deps import get_clock
from app.main import create_app
from tests.conftest import AUTH, PASSWORD

HOUR, DAY = 3600, 86400


def login(client, password=PASSWORD, **kw):
    return client.post("/api/auth/login", json={"password": password}, **kw)


# --- passwords ---------------------------------------------------------------


def test_hash_roundtrip():
    h = passwords.hash_password("s3cret-password", n=2**10)
    assert h.startswith("scrypt$1024$8$1$")
    assert passwords.verify_password("s3cret-password", h)
    assert not passwords.verify_password("s3cret-passwore", h)
    assert h != passwords.hash_password("s3cret-password", n=2**10)  # random salt


def test_default_parameters_are_strong():
    h = passwords.parse_hash(passwords.hash_password("x" * 12))
    assert (h.n, h.r, h.p) == (2**15, 8, 1)


@pytest.mark.parametrize(
    "bad",
    ["plain-password", "scrypt$1024$8$1$c2FsdA", "bcrypt$1$2$3$4$5", "scrypt$1000$8$1$c2FsdHNhbHQ$" + "A" * 43],
)
def test_malformed_hash_blocks_startup(bad, settings):
    with pytest.raises(ValidationError):
        Settings(**{**settings.model_dump(), "app_password_hash": bad})


def test_password_hash_not_in_repr(settings):
    assert settings.password_hash_value() not in repr(settings)


# --- login / sessions ----------------------------------------------------------


def test_login_me_logout(client, db):
    assert client.get("/api/auth/me").status_code == 401
    r = login(client)
    assert r.status_code == 204
    cookie = r.headers["set-cookie"]
    assert "cf_session=" in cookie and "HttpOnly" in cookie and "samesite=lax" in cookie.lower()
    assert f"Max-Age={24 * HOUR}" in cookie

    assert client.get("/api/auth/me").json()["authenticated"] is True
    token = client.cookies.get(sessions.COOKIE_NAME)
    stored = db.execute("SELECT token_hash FROM sessions").fetchone()[0]
    assert stored != token and len(stored) == 64  # only the SHA-256 hash is kept

    assert client.post("/api/auth/logout").status_code == 204
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0
    client.cookies.set(sessions.COOKIE_NAME, token)  # replaying the old cookie
    assert client.get("/api/auth/me").status_code == 401


def test_wrong_password(client):
    assert login(client, "nope").status_code == 401
    assert client.get("/api/auth/me").status_code == 401


def test_idle_timeout(client, clock):
    login(client)
    clock.advance(24 * HOUR)
    assert client.get("/api/auth/me").status_code == 401


def test_activity_extends_session_up_to_max_lifetime(client, clock):
    login(client)
    for _ in range(6):  # use it every 23 h: still valid after 6 days
        clock.advance(23 * HOUR)
        r = client.get("/api/auth/me")
        assert r.status_code == 200
    assert f"Max-Age={24 * HOUR}" in r.headers["set-cookie"]
    clock.advance(23 * HOUR)  # 161 h: the expiry is now capped by the 7-day lifetime
    r = client.get("/api/auth/me")
    assert r.status_code == 200
    created = clock() - 7 * 23 * HOUR
    assert r.json()["expires_at"] == created + 7 * DAY
    assert f"Max-Age={7 * HOUR}" in r.headers["set-cookie"]
    clock.advance(7 * HOUR)  # 168 h = 7 days
    assert client.get("/api/auth/me").status_code == 401


def test_revoke_all(client, db):
    login(client)
    assert sessions.revoke_all(db) == 1
    assert client.get("/api/auth/me").status_code == 401


def test_expired_sessions_are_purged_at_login(client, db, clock):
    login(client)
    clock.advance(25 * HOUR)
    login(client)
    assert db.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


def test_worker_token_is_not_a_session(client):
    assert client.get("/api/auth/me", headers=AUTH).status_code == 401
    client.cookies.set(sessions.COOKIE_NAME, "test-token")
    assert client.get("/api/auth/me").status_code == 401


@pytest.mark.parametrize("value", [None, ""])
def test_ui_closed_without_configured_password(settings, value):
    settings = Settings(**{**settings.model_dump(), "app_password_hash": value})
    with TestClient(create_app(settings)) as c:
        assert login(c).status_code == 503
        assert c.get("/api/auth/me").status_code == 503
        assert c.get("/", follow_redirects=False).status_code == 303


def test_pages(client):
    r = client.get("/", follow_redirects=False)
    assert (r.status_code, r.headers["location"]) == (303, "/login")
    assert "Mot de passe" in client.get("/login").text
    login(client)
    page = client.get("/")
    assert '<main id="main">' in page.text and "/static/app.js" in page.text


def test_pwa_shell_and_security_headers(client):
    login_page = client.get("/login")
    csp = login_page.headers["content-security-policy"]
    assert "script-src 'self'" in csp and "frame-ancestors 'none'" in csp and "unsafe-inline" not in csp
    assert "<script>" not in login_page.text  # no inline script (CSP)
    assert login_page.headers["x-content-type-options"] == "nosniff"
    assert client.get("/static/app.js").status_code == 200  # public shell, no data
    assert client.get("/sw.js").headers["content-type"].startswith("text/javascript")
    assert client.get("/manifest.webmanifest").json()["start_url"] == "/"
    assert "content-security-policy" not in client.get("/docs").headers  # Swagger UI uses a CDN


# --- throttling ------------------------------------------------------------------


def test_lockout_after_repeated_failures(client, clock):
    for _ in range(MAX_FAILURES):
        assert login(client, "nope").status_code == 401
    r = login(client)  # even the right password is refused while locked
    assert r.status_code == 429
    assert r.headers["retry-after"] == str(FIRST_LOCK)
    clock.advance(FIRST_LOCK)
    assert login(client).status_code == 204


def test_open_sessions_survive_a_lockout(client):
    login(client)
    other = TestClient(client.app)
    for _ in range(MAX_FAILURES):
        login(other, "nope")
    assert login(other).status_code == 429
    assert client.get("/api/auth/me").status_code == 200


def test_lock_doubles_then_caps():
    t, now = LoginThrottle(), 0
    locks = []
    for _ in range(6):
        for _ in range(MAX_FAILURES):
            t.failure(now)
        locks.append(t.retry_after(now))
        now += locks[-1]
    assert locks == [60, 120, 240, 480, MAX_LOCK, MAX_LOCK]


def test_lock_resets_after_a_quiet_window():
    t = LoginThrottle()
    for _ in range(MAX_FAILURES):
        t.failure(0)
    assert t.retry_after(0) == FIRST_LOCK
    later = FIRST_LOCK + 16 * 60
    for _ in range(MAX_FAILURES):
        t.failure(later)
    assert t.retry_after(later) == FIRST_LOCK


def test_failures_outside_the_window_do_not_count():
    t = LoginThrottle()
    for i in range(MAX_FAILURES - 1):
        t.failure(i)
    t.failure(16 * 60)
    assert t.retry_after(16 * 60) == 0


def test_success_resets():
    t = LoginThrottle()
    for _ in range(MAX_FAILURES - 1):
        t.failure(0)
    t.success()
    t.failure(1)
    assert t.retry_after(1) == 0


# --- origin check ------------------------------------------------------------------


def test_cross_origin_writes_are_refused(client):
    assert login(client, headers={"Origin": "https://evil.example"}).status_code == 403
    assert login(client, headers={"Origin": "null"}).status_code == 403
    assert login(client, headers={"Origin": "http://testserver"}).status_code == 204
    assert client.post("/api/auth/logout", headers={"Origin": "https://evil.example"}).status_code == 403


# --- every route is protected ---------------------------------------------------------


def all_routes(app) -> set[tuple[str, str]]:
    """(method, path) of every route: the OpenAPI schema covers included routers,
    app.routes adds the top-level routes hidden from the schema (pages)."""
    routes = {(m.upper(), p) for p, ops in app.openapi()["paths"].items() for m in ops}
    routes |= {(m, r.path) for r in app.routes if isinstance(r, APIRoute) for m in r.methods - {"HEAD"}}
    return routes


def test_every_route_requires_a_session(client):
    """A new route that forgets the session check fails here."""
    checked = 0
    for method, route in sorted(all_routes(client.app)):
        if (method, route) in PUBLIC_ROUTES or route.startswith(PUBLIC_PREFIXES) or route == "/":
            continue
        r = client.request(method, re.sub(r"\{[^}]+\}", "1", route))
        assert r.status_code == 401, f"{method} {route} answered {r.status_code} without a session"
        checked += 1
    assert checked >= 1


@pytest.mark.parametrize("method", ["GET", "POST", "DELETE"])
def test_unknown_api_paths_are_denied_before_routing(client, method):
    # 401, not 404: the guard does not depend on a route existing or declaring it.
    assert client.request(method, "/api/not-a-route").status_code == 401
    login(client)
    assert client.request(method, "/api/not-a-route").status_code == 404


def test_public_routes_list_is_not_stale(client):
    docs = {("GET", "/docs"), ("GET", "/docs/oauth2-redirect"), ("GET", "/redoc")}
    assert PUBLIC_ROUTES - docs <= all_routes(client.app) | {("GET", "/openapi.json")}
