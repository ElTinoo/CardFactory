import datetime
import json
import os
import sqlite3
import threading

import pytest
from anki.collection import Collection

from app import ops
from app.db.connection import connect
from app.db.migrate import migrate
from app.maintenance import purge_due
from app.pipeline.extractor import file_path


@pytest.fixture
def populated(settings, db):
    """An app database and a sync base laid out like anki.syncserver's (user/collection.anki2, media/, media.db)."""
    db.execute("INSERT INTO documents (filename, sha256, created_at) VALUES ('a.pdf', 'h1', 0)")
    user = settings.sync_base / "dev"
    user.mkdir(parents=True)
    col = Collection(str(user / "collection.anki2"))
    note = col.new_note(col.models.by_name("Basic"))
    note["Front"] = "Backed up?"
    col.add_note(note, col.decks.id("Default"))
    col.close()
    (user / "media").mkdir()
    (user / "media" / "image.png").write_bytes(b"\x89PNG fake")
    media_db = sqlite3.connect(user / "media.db")
    media_db.execute("CREATE TABLE media (fname TEXT)")
    media_db.commit()
    media_db.close()
    return settings


def test_backup_contents_and_integrity(populated, tmp_path):
    out = ops.backup(populated, tmp_path / "dumps")
    names = {f["path"] for f in json.loads((out / "MANIFEST.json").read_text())["files"]}
    assert names == {"app/app.db", "sync/dev/collection.anki2", "sync/dev/media.db", "sync/dev/media/image.png"}
    restored = sqlite3.connect(out / "app" / "app.db")
    assert restored.execute("SELECT filename FROM documents").fetchone()[0] == "a.pdf"
    assert restored.execute("PRAGMA journal_mode").fetchone()[0] == "delete"
    col = Collection(str(out / "sync" / "dev" / "collection.anki2"))  # Anki opens the copy
    assert col.note_count() == 1
    col.close()
    assert not list((tmp_path / "dumps").glob(".tmp-*"))


def test_backup_while_the_app_writes(populated, tmp_path):
    stop = threading.Event()

    def writer():
        conn = connect(populated.app_db_path)
        i = 0
        while not stop.is_set():
            conn.execute("INSERT INTO documents (filename, sha256, created_at) VALUES (?, ?, 0)",
                         (f"w{i}.pdf", f"w{i}"))
            i += 1
        conn.close()

    t = threading.Thread(target=writer)
    t.start()
    try:
        outs = [ops.backup(populated, tmp_path / "dumps", now=datetime.datetime(2026, 1, 1, 3, 15, i)) for i in range(3)]
    finally:
        stop.set()
        t.join()
    for out in outs:
        check = sqlite3.connect(out / "app" / "app.db")
        assert check.execute("PRAGMA integrity_check").fetchone()[0] == "ok"


def test_backup_rotation(populated, tmp_path):
    for i in range(4):
        ops.backup(populated, tmp_path / "dumps", keep=2, now=datetime.datetime(2026, 1, i + 1, 3, 15))
    kept = sorted(p.name for p in (tmp_path / "dumps").iterdir())
    assert kept == ["cardfactory-20260103-031500", "cardfactory-20260104-031500"]


def test_backup_fails_cleanly_without_database(settings, tmp_path):
    with pytest.raises(ops.BackupError, match="introuvable"):
        ops.backup(settings, tmp_path / "dumps")
    assert list((tmp_path / "dumps").iterdir()) == []


def test_selfcheck_passes(settings, db):
    checks = ops.selfcheck(settings, min_free_mb=1)
    failed = [c for c in checks if not c.ok and c.blocking]
    assert failed == [], failed
    assert {c.name.split(" sur ")[0] for c in checks if c.name.startswith("SQLite")} == {"SQLite DELETE", "SQLite WAL"}


@pytest.mark.skipif(os.getuid() == 0, reason="root ignores permissions")
def test_selfcheck_reports_a_read_only_directory(settings, db):
    settings.files_dir.mkdir(parents=True, exist_ok=True)
    settings.files_dir.chmod(0o500)
    try:
        checks = ops.selfcheck(settings, min_free_mb=1)
    finally:
        settings.files_dir.chmod(0o700)
    bad = [c for c in checks if not c.ok]
    assert any(str(settings.files_dir) in c.name for c in bad)


def test_sqlite_concurrency_detects_a_refused_mode(tmp_path):
    ok, detail = ops.sqlite_concurrency(tmp_path, "WAL", rows=20)
    assert ok, detail


# --- purge -----------------------------------------------------------------------------------------


def test_purge_due(settings, db):
    settings.files_dir.mkdir(parents=True, exist_ok=True)
    rows = [("in_anki", 100, "due"), ("in_anki", 999, "later"), ("validated", 100, "not_in_anki")]
    for status, purge_after, sha in rows:
        db.execute("INSERT INTO documents (filename, sha256, status, purge_after, created_at) VALUES (?, ?, ?, ?, 0)",
                   (f"{sha}.pdf", sha, status, purge_after))
        file_path(settings, sha).write_bytes(b"%PDF-1.7")
    assert len(purge_due(db, settings, 500)) == 1
    assert not file_path(settings, "due").exists()
    assert file_path(settings, "later").exists() and file_path(settings, "not_in_anki").exists()
    assert db.execute("SELECT purged_at FROM documents WHERE sha256 = 'due'").fetchone()[0] == 500
    assert purge_due(db, settings, 600) == []  # once only


def test_a_locked_collection_fails_fast(populated, tmp_path, monkeypatch):
    """anki.syncserver holds an exclusive lock: the backup must say so, not hang."""
    import time

    monkeypatch.setattr(ops, "LOCK_WAIT", 1)
    holder = sqlite3.connect(populated.sync_base / "dev" / "collection.anki2")
    holder.execute("PRAGMA locking_mode = EXCLUSIVE")
    holder.execute("BEGIN EXCLUSIVE")
    started = time.monotonic()
    try:
        with pytest.raises(ops.BackupError, match="sync doit être arrêté"):
            ops.backup(populated, tmp_path / "dumps")
    finally:
        holder.rollback()
        holder.close()
    assert time.monotonic() - started < 10
    assert list((tmp_path / "dumps").iterdir()) == []  # no half-written backup
