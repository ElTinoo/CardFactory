import sqlite3
from pathlib import Path


def connect(path: Path, journal_mode: str = "WAL") -> sqlite3.Connection:
    """Open the app database with the pragmas every connection needs.

    The connection is in autocommit mode: transactions are explicit
    (BEGIN ... COMMIT).
    """
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 5000")
    conn.execute(f"PRAGMA journal_mode = {_checked_journal_mode(journal_mode)}")
    return conn


def _checked_journal_mode(mode: str) -> str:
    mode = mode.upper()
    if mode not in {"WAL", "DELETE"}:
        raise ValueError(f"unsupported journal mode: {mode}")
    return mode
