"""Server-side sessions stored in SQLite (only the token hash is kept)."""

import hashlib
import secrets
import sqlite3
from dataclasses import dataclass

COOKIE_NAME = "cf_session"
# last_seen is written at most this often, to avoid a write on every request.
TOUCH_INTERVAL = 60


@dataclass(frozen=True)
class SessionPolicy:
    idle_seconds: int
    max_seconds: int

    def expiry(self, created_at: int, last_seen: int) -> int:
        return min(created_at + self.max_seconds, last_seen + self.idle_seconds)


def _hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def create(conn: sqlite3.Connection, policy: SessionPolicy, now: int, user_agent: str | None) -> tuple[str, int]:
    token = secrets.token_urlsafe(32)
    expires_at = policy.expiry(now, now)
    conn.execute(
        "INSERT INTO sessions (token_hash, created_at, last_seen, expires_at, user_agent) VALUES (?, ?, ?, ?, ?)",
        (_hash(token), now, now, expires_at, (user_agent or "")[:200] or None),
    )
    return token, expires_at


def lookup(conn: sqlite3.Connection, token: str | None, policy: SessionPolicy, now: int) -> int | None:
    """Return the (possibly extended) expiry of a valid session, or None."""
    if not token:
        return None
    row = conn.execute(
        "SELECT created_at, last_seen, expires_at FROM sessions WHERE token_hash = ?", (_hash(token),)
    ).fetchone()
    if row is None or row["expires_at"] <= now:
        return None
    if now - row["last_seen"] < TOUCH_INTERVAL:
        return row["expires_at"]
    expires_at = policy.expiry(row["created_at"], now)
    conn.execute(
        "UPDATE sessions SET last_seen = ?, expires_at = ? WHERE token_hash = ?", (now, expires_at, _hash(token))
    )
    return expires_at


def revoke(conn: sqlite3.Connection, token: str | None) -> None:
    if token:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_hash(token),))


def revoke_all(conn: sqlite3.Connection) -> int:
    return conn.execute("DELETE FROM sessions").rowcount


def purge_expired(conn: sqlite3.Connection, now: int) -> None:
    conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (now,))
