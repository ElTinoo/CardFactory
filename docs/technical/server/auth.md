---
title: Authentication and web security
tags: [server, security]
sources: [server/app/auth/passwords.py, server/app/auth/sessions.py, server/app/auth/throttle.py, server/app/api/auth.py, server/app/api/__init__.py, server/app/deps.py, server/app/main.py]
updated: 2026-11-30
---

# Authentication and web security

Single user, one password. Design reasons: [`design.md` §7 bis](../../design.md#7-bis-access-to-the-ui).

## Password — `auth/passwords.py`
- `hash_password(pw)` → `scrypt$<n>$<r>$<p>$<salt>$<hash>` (base64url without padding), with n = 2¹⁵, r = 8,
  p = 1 (~32 MiB, ~100 ms), 16-byte salt, 32-byte key. Standard library only (`hashlib.scrypt`).
- `parse_hash` validates the format and parameters; `Settings` calls it at startup, so a malformed
  `APP_PASSWORD_HASH` stops the app.
- `verify_password` uses `hmac.compare_digest`.
- Produced by `python -m app.cli hash-password` (prompted twice, never echoed).

## Sessions — `auth/sessions.py`
- Token: `secrets.token_urlsafe(32)` in cookie **`cf_session`**; the database stores only its SHA-256.
- Expiry: `min(created_at + SESSION_MAX_DAYS, last_seen + SESSION_IDLE_HOURS)` (`SessionPolicy.expiry`).
- `lookup` extends the session; `last_seen` is written at most once per `TOUCH_INTERVAL` (60 s) to avoid a write
  per request. `require_session` re-sends the cookie with the new `max_age`.
- Cookie: `HttpOnly`, `SameSite=Lax`, `Secure` unless `SESSION_COOKIE_SECURE=false`, path `/`.
- Expired rows are purged at each successful login; `app.cli revoke-sessions` deletes all of them.

## Login throttling — `auth/throttle.py`
Global, in memory (not per IP: behind a proxy or VPN everyone may share one address).
5 failures within 15 min → locked 1 min, then 2, 4, 8 … up to 15 min for each new lockout; a quiet window
resets the progression; a success resets everything. Open sessions are not affected. Locked → 429 + `Retry-After`.

## Default deny — `api/__init__.py`, `main.py`
- `PUBLIC_ROUTES` (exact method + path) and `PUBLIC_PREFIXES = ("/api/worker/",)` are the only `/api/*` requests the
  middleware lets through without a session. Paths outside `/api/` handle their own redirect (`/` → `/login`).
- A test walks every registered route and checks that all non-public ones answer 401 without a session.

## Middlewares (outermost first)
1. `refuse_cross_origin_writes`: a non-GET/HEAD/OPTIONS request whose `Origin` host differs from `Host` → 403
   (CSRF guard on top of `SameSite=Lax`).
2. `require_session_for_api`: the default deny above.
3. `security_headers`: `X-Content-Type-Options: nosniff`, `Referrer-Policy: same-origin`, and a strict
   **Content-Security-Policy** (`default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:;
   object-src 'none'; base-uri 'none'; form-action 'self'; frame-ancestors 'none'` …), except on `/docs` and `/redoc`
   (Swagger loads scripts from a CDN).

## Untrusted card text
LLM output is data, never markup: the PWA inserts it with `textContent` only (see [Web UI](web-ui.md)), and
[Anki export](anki-export.md) HTML-escapes it. A UI test checks that a card containing `<img onerror>` is shown as text.

## Proxy
uvicorn runs with `--proxy-headers --forwarded-allow-ips '*'` in the image: the app trusts `X-Forwarded-*`, so its
port must only be reachable by the reverse proxy.
