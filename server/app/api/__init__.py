"""Web UI API.

Default deny, twice:
- a middleware (app.main) refuses every /api/* request without a valid session,
  before routing, unless `is_public()` says otherwise;
- user API routes are declared on `protected`, whose dependency also extends
  the session and refreshes its cookie.
"""

from fastapi import APIRouter, Depends

from app.deps import require_session

protected = APIRouter(prefix="/api", dependencies=[Depends(require_session)])

# (method, path) reachable without a session. The worker API has its own token.
PUBLIC_ROUTES = {
    ("GET", "/health"),
    ("GET", "/login"),
    ("GET", "/sw.js"),  # PWA shell, no data
    ("GET", "/manifest.webmanifest"),
    ("POST", "/api/auth/login"),
    ("POST", "/api/auth/logout"),
    ("GET", "/docs"),
    ("GET", "/docs/oauth2-redirect"),
    ("GET", "/redoc"),
    ("GET", "/openapi.json"),
}
PUBLIC_PREFIXES = ("/api/worker/",)


def is_public(method: str, path: str) -> bool:
    """Whether the session middleware lets this request through.

    Only /api/* is guarded there; pages outside /api handle their own redirect to /login.
    """
    if not path.startswith("/api/") or path.startswith(PUBLIC_PREFIXES):
        return True
    return (method, path) in PUBLIC_ROUTES
