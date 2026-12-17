import sqlite3

import pytest

from app.db.connection import connect
from app.db.migrate import Migration, available_migrations, current_version, migrate

TABLES = {"documents", "chunks", "jobs", "card_drafts", "profiles", "worker_status"}


def tables(conn):
    rows = conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'").fetchall()
    return {r[0] for r in rows}


def test_fresh_database_gets_all_tables(tmp_path):
    conn = connect(tmp_path / "app.db")
    assert current_version(conn) == 0
    version = migrate(conn)
    assert version == len(available_migrations())
    assert TABLES <= tables(conn)


def test_migrate_is_idempotent(tmp_path):
    conn = connect(tmp_path / "app.db")
    v1 = migrate(conn)
    v2 = migrate(conn)
    assert v1 == v2
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == v1


def test_failed_migration_is_rolled_back(tmp_path):
    conn = connect(tmp_path / "app.db")
    broken = [
        Migration(1, "0001_ok.sql", "CREATE TABLE a (x INTEGER) STRICT;"),
        Migration(2, "0002_broken.sql", "CREATE TABLE b (x INTEGER) STRICT; SELECT * FROM nope;"),
    ]
    with pytest.raises(sqlite3.OperationalError):
        migrate(conn, broken)
    assert current_version(conn) == 1
    assert "a" in tables(conn)
    assert "b" not in tables(conn)
    assert not conn.in_transaction


def test_refuses_database_newer_than_code(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn)
    conn.execute("INSERT INTO schema_version VALUES (999, '0999_future.sql', 0)")
    with pytest.raises(RuntimeError, match="newer"):
        migrate(conn)


def test_pragmas(db):
    assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert db.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def insert_job(db, **overrides):
    values = {"kind": "generate", "model": "qwen3.8:latest", "payload_json": "{}", "created_at": 0}
    values.update(overrides)
    cols = ", ".join(values)
    marks = ", ".join("?" for _ in values)
    db.execute(f"INSERT INTO jobs ({cols}) VALUES ({marks})", list(values.values()))


def test_job_defaults(db):
    insert_job(db)
    row = db.execute("SELECT status, attempts, lease_until FROM jobs").fetchone()
    assert tuple(row) == ("pending", 0, None)


@pytest.mark.parametrize(
    "overrides",
    [
        {"kind": "translate"},
        {"status": "running"},
        {"payload_json": "not json"},
        {"status": "leased"},  # leased without lease_until
        {"lease_until": 123},  # pending with lease_until
        {"attempts": -1},
    ],
)
def test_job_constraints(db, overrides):
    with pytest.raises(sqlite3.IntegrityError):
        insert_job(db, **overrides)


def test_card_draft_constraints(db):
    db.execute("INSERT INTO documents (filename, sha256, created_at) VALUES ('a.pdf', 'h', 0)")
    db.execute("INSERT INTO chunks (document_id, idx, text) VALUES (1, 0, 't')")
    db.execute("INSERT INTO card_drafts (chunk_id, note_type, fields_json) VALUES (1, 'Basic', '{}')")
    row = db.execute("SELECT status, anki_state FROM card_drafts").fetchone()
    assert tuple(row) == ("to_review", "none")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO card_drafts (chunk_id, note_type, fields_json, status)"
            " VALUES (1, 'Basic', '{}', 'maybe')"
        )
    with pytest.raises(sqlite3.IntegrityError):
        db.execute(
            "INSERT INTO card_drafts (chunk_id, note_type, fields_json, anki_state)"
            " VALUES (1, 'Basic', '{}', 'uploaded')"
        )


def test_foreign_keys_enforced(db):
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO chunks (document_id, idx, text) VALUES (42, 0, 't')")


def test_document_sha256_unique(db):
    db.execute("INSERT INTO documents (filename, sha256, created_at) VALUES ('a.pdf', 'h', 0)")
    with pytest.raises(sqlite3.IntegrityError):
        db.execute("INSERT INTO documents (filename, sha256, created_at) VALUES ('b.pdf', 'h', 0)")


def test_0024_strict_parts_for_documents_without_cards(tmp_path):
    conn = connect(tmp_path / "app.db")
    before = [m for m in available_migrations() if m.version < 24]
    migrate(conn, before)
    insert = ("INSERT INTO documents (filename, sha256, size_bytes, status, created_at, prep_rules_json)"
              " VALUES (?, ?, 1, ?, 0, ?)")
    conn.execute(insert, ("a.pdf", "a", "chunked", None))
    conn.execute(insert, ("b.pdf", "b", "chunked", '{"pages": {"2": "exclude"}, "zones": []}'))
    conn.execute(insert, ("c.pdf", "c", "in_review", None))
    conn.execute("INSERT INTO chunks (document_id, idx, text) VALUES (3, 0, 'x')")
    migrate(conn)
    rows = conn.execute("SELECT status, prep_rules_json FROM documents ORDER BY id").fetchall()
    assert rows[0][0] == "uploaded" and '"strict_parts":true' in rows[0][1]
    assert rows[1][0] == "uploaded" and '"2":"exclude"' in rows[1][1] and '"strict_parts":true' in rows[1][1]
    assert tuple(rows[2]) == ("in_review", None)  # generated: switched over by the user


def test_0025_documents_keep_their_order(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn, [m for m in available_migrations() if m.version < 25])
    for name in ("a", "b", "c"):
        conn.execute("INSERT INTO documents (filename, sha256, size_bytes, status, created_at) VALUES (?, ?, 1, 'chunked', 0)",
                     (f"{name}.pdf", name))
    migrate(conn)
    assert [r[0] for r in conn.execute("SELECT filename FROM documents ORDER BY position")] == ["c.pdf", "b.pdf", "a.pdf"]


def test_0026_zones_are_figures(tmp_path):
    conn = connect(tmp_path / "app.db")
    migrate(conn, [m for m in available_migrations() if m.version < 26])
    conn.execute("INSERT INTO documents (filename, sha256, size_bytes, status, created_at) VALUES ('a.pdf', 'a', 1, 'chunked', 0)")
    conn.execute("INSERT INTO page_zones (document_id, page_no, x0, y0, x1, y1, updated_at) VALUES (1, 1, 0, 0, 10, 10, 0)")
    migrate(conn)
    assert conn.execute("SELECT kind FROM page_zones").fetchone()[0] == "figure"
    assert conn.execute("SELECT reader_page FROM documents").fetchone()[0] is None
