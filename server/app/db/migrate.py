"""Versioned SQL migrations.

Files live in `app/db/migrations/` and are named `NNNN_description.sql`.
Each one is applied once, inside its own transaction, and recorded in
`schema_version`. A migration that has been committed must never be edited:
add a new file instead.
"""

import re
import sqlite3
import time
from dataclasses import dataclass
from importlib import resources

_NAME = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str


def available_migrations() -> list[Migration]:
    migrations = []
    for entry in resources.files("app.db.migrations").iterdir():
        match = _NAME.match(entry.name)
        if match:
            migrations.append(Migration(int(match[1]), entry.name, entry.read_text("utf-8")))
    migrations.sort(key=lambda m: m.version)
    versions = [m.version for m in migrations]
    if versions != list(range(1, len(versions) + 1)):
        raise RuntimeError(f"migrations must be numbered 1..N without gaps: {versions}")
    return migrations


def current_version(conn: sqlite3.Connection) -> int:
    row = conn.execute(
        "SELECT name FROM sqlite_master WHERE type = 'table' AND name = 'schema_version'"
    ).fetchone()
    if row is None:
        return 0
    return conn.execute("SELECT COALESCE(MAX(version), 0) FROM schema_version").fetchone()[0]


def migrate(conn: sqlite3.Connection, migrations: list[Migration] | None = None) -> int:
    """Apply pending migrations and return the resulting schema version."""
    if migrations is None:
        migrations = available_migrations()
    conn.execute(
        "CREATE TABLE IF NOT EXISTS schema_version ("
        " version INTEGER PRIMARY KEY,"
        " name TEXT NOT NULL,"
        " applied_at INTEGER NOT NULL"
        ") STRICT"
    )
    version = current_version(conn)
    known = migrations[-1].version if migrations else 0
    if version > known:
        raise RuntimeError(f"database schema v{version} is newer than this code (v{known})")
    for m in migrations:
        if m.version <= version:
            continue
        # executescript() commits any pending transaction first, then runs the
        # script as-is: the BEGIN/COMMIT inside make the migration atomic.
        try:
            conn.executescript(
                f"BEGIN IMMEDIATE;\n{m.sql}\n;"
                f"INSERT INTO schema_version (version, name, applied_at)"
                f" VALUES ({m.version}, '{m.name}', {int(time.time())});\n"
                "COMMIT;"
            )
        except Exception:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise
        version = m.version
    return version
