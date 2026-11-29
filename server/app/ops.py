"""Operations: hot backup and environment self-check (docs/design.md §9, deploy/DEPLOY.md).

backup:    every SQLite file (app database, Anki collections, media databases) is copied with
           SQLite's online backup API, safe while the services write; media folders are copied
           as they are; each copy is checked (PRAGMA integrity_check); the last N backups are kept.
selfcheck: data paths, ownership, free space, SQLite journal modes on the data filesystem
           (WAL needs a shared-memory file that virtiofs without DAX may not support), sync server.
"""

import datetime
import hashlib
import json
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from pathlib import Path

from app.config import Settings

SQLITE_SUFFIXES = (".anki2", ".db", ".db2")
BACKUP_PREFIX = "cardfactory-"


class BackupError(Exception):
    pass


# --- backup ------------------------------------------------------------------------------------


LOCK_WAIT = 10  # seconds to wait for a busy database before giving up
COPY_DEADLINE = 600


def _sqlite_copy(src: Path, dst: Path) -> None:
    dst.parent.mkdir(parents=True, exist_ok=True)
    source = sqlite3.connect(f"file:{src}?mode=rw", uri=True, timeout=LOCK_WAIT)
    try:
        # anki.syncserver keeps its collections open with an exclusive lock: nobody else can read
        # them while it runs. The nightly dump stops the sync service first (deploy/dump-anki.service).
        source.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()
    except sqlite3.OperationalError as exc:
        source.close()
        raise BackupError(f"{src}: {exc} — le service sync doit être arrêté pendant le dump") from None
    target = sqlite3.connect(dst)
    deadline = time.monotonic() + COPY_DEADLINE

    def progress(status, remaining, total):
        # Python's backup() retries forever on a busy database: bound it.
        if time.monotonic() > deadline:
            raise BackupError(f"{src}: copie trop longue (base occupée ?)")

    try:
        source.backup(target, pages=1024, sleep=0.05, progress=progress)
        target.execute("PRAGMA journal_mode = DELETE")  # a backup is a single self-contained file
        # Anki indexes use its own "unicase" collation: quick_check (structure, no index order)
        # with a stand-in collation; the app database gets the full integrity_check.
        target.create_collation("unicase", _unicase)
        check = "quick_check" if src.suffix == ".anki2" else "integrity_check"
        result = target.execute(f"PRAGMA {check}").fetchone()[0]
        if result != "ok":
            raise BackupError(f"{src.name}: {check} → {result}")
    finally:
        target.close()
        source.close()


def _unicase(a: str, b: str) -> int:
    a, b = a.casefold(), b.casefold()
    return (a > b) - (a < b)


def _is_sqlite(path: Path) -> bool:
    if path.suffix not in SQLITE_SUFFIXES or not path.is_file():
        return False
    with path.open("rb") as f:
        return f.read(16) == b"SQLite format 3\x00"


def _is_media_dir(rel: Path) -> bool:
    """The sync server keeps media files in <user>/media/ (the app's copy: collection.media/)."""
    return rel.name == "media" or rel.name.endswith(".media")


def _sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            h.update(block)
    return h.hexdigest()


def backup(settings: Settings, dest: Path, keep: int = 7, now: datetime.datetime | None = None) -> Path:
    """Write dest/anki-YYYYmmdd-HHMMSS/ (app/app.db, sync/…); return its path."""
    stamp = (now or datetime.datetime.now()).strftime("%Y%m%d-%H%M%S")
    final = dest / f"{BACKUP_PREFIX}{stamp}"
    work = dest / f".tmp-{BACKUP_PREFIX}{stamp}"
    if work.exists():
        shutil.rmtree(work)
    work.mkdir(parents=True)
    manifest = {"created": stamp, "files": []}
    try:
        if not settings.app_db_path.exists():
            raise BackupError(f"base de l'app introuvable : {settings.app_db_path}")
        _sqlite_copy(settings.app_db_path, work / "app" / settings.app_db_path.name)
        if settings.sync_base.exists():
            for path in sorted(settings.sync_base.rglob("*")):
                rel = path.relative_to(settings.sync_base)
                in_media = any(_is_media_dir(p) for p in rel.parents if p != Path("."))
                if path.is_dir() and _is_media_dir(rel) and not in_media:
                    shutil.copytree(path, work / "sync" / rel, dirs_exist_ok=True)
                elif not in_media and _is_sqlite(path):
                    _sqlite_copy(path, work / "sync" / rel)
        for f in sorted(p for p in work.rglob("*") if p.is_file()):
            manifest["files"].append({"path": str(f.relative_to(work)), "bytes": f.stat().st_size,
                                      "sha256": _sha256(f)})
        (work / "MANIFEST.json").write_text(json.dumps(manifest, indent=1), encoding="utf-8")
        work.rename(final)
    except Exception:
        shutil.rmtree(work, ignore_errors=True)
        raise
    backups = sorted(p for p in dest.iterdir() if p.is_dir() and p.name.startswith(BACKUP_PREFIX))
    for old in backups[:-keep] if keep > 0 else []:
        shutil.rmtree(old)
    return final


# --- self-check ---------------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    ok: bool
    detail: str
    blocking: bool = True


_WRITER = """
import sqlite3, sys, time
db = sqlite3.connect(sys.argv[1], timeout=30)
db.execute("PRAGMA journal_mode = " + sys.argv[2])
for i in range(int(sys.argv[3])):
    db.execute("INSERT INTO t (who, n) VALUES (?, ?)", (sys.argv[4], i))
    db.commit()
db.close()
"""


def sqlite_concurrency(directory: Path, mode: str, rows: int = 300) -> tuple[bool, str]:
    """Two processes write to one database in `mode`, while this one reads; all rows must be seen."""
    directory.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=directory, prefix=".selfcheck-") as tmp:
        path = Path(tmp) / "test.db"
        db = sqlite3.connect(path, timeout=30)
        got = db.execute(f"PRAGMA journal_mode = {mode}").fetchone()[0]
        if got.lower() != mode.lower():
            db.close()
            return False, f"mode {mode} refusé (SQLite a gardé {got})"
        db.execute("CREATE TABLE t (who TEXT, n INTEGER)")
        db.commit()
        procs = [subprocess.Popen([sys.executable, "-c", _WRITER, str(path), mode, str(rows), who])
                 for who in ("a", "b")]
        seen = 0
        while any(p.poll() is None for p in procs):
            seen = max(seen, db.execute("SELECT COUNT(*) FROM t").fetchone()[0])
            time.sleep(0.01)
        codes = [p.wait() for p in procs]
        total = db.execute("SELECT COUNT(*) FROM t").fetchone()[0]
        integrity = db.execute("PRAGMA integrity_check").fetchone()[0]
        db.close()
        if codes != [0, 0]:
            return False, f"un processus d'écriture a échoué (codes {codes})"
        if total != 2 * rows or integrity != "ok":
            return False, f"{total}/{2 * rows} lignes, integrity_check : {integrity}"
        return True, f"{total} écritures de deux processus, lectures concurrentes, intégrité ok"


def selfcheck(settings: Settings, *, role: str = "app", min_free_mb: int = 1024) -> list[Check]:
    checks: list[Check] = []
    uid = os.getuid()
    dirs = {"app": [settings.app_db_path.parent, settings.app_collection_dir, settings.files_dir],
            "sync": [settings.sync_base]}[role]
    tmpdir = Path(os.environ.get("TMPDIR", tempfile.gettempdir()))
    for d in [*dirs, tmpdir]:
        try:
            d.mkdir(parents=True, exist_ok=True)
            probe = d / f".selfcheck-{os.getpid()}"
            probe.write_text("ok")
            probe.unlink()
            owner = d.stat().st_uid
            checks.append(Check(f"écriture {d}", True, f"propriétaire {owner}, processus {uid}"))
        except OSError as exc:
            checks.append(Check(f"écriture {d}", False, str(exc)))
    for d in dirs[:1]:
        try:
            free = shutil.disk_usage(d).free // (1024 * 1024)
            checks.append(Check(f"espace libre {d}", free >= min_free_mb, f"{free} Mo"))
        except OSError as exc:
            checks.append(Check(f"espace libre {d}", False, str(exc)))

    probe_dir = dirs[0]
    for mode in ("DELETE", "WAL"):
        try:
            ok, detail = sqlite_concurrency(probe_dir, mode)
        except Exception as exc:  # report, do not crash the check
            ok, detail = False, f"{type(exc).__name__}: {exc}"
        blocking = mode == settings.app_db_journal_mode if role == "app" else mode == "WAL"
        if mode == "WAL" and not ok:
            detail += " → garder APP_DB_JOURNAL_MODE=DELETE ; dump des collections Anki avec sync arrêté"
        checks.append(Check(f"SQLite {mode} sur {probe_dir}", ok, detail, blocking))

    if role == "app" and settings.anki_sync_endpoint:
        try:
            urllib.request.urlopen(settings.anki_sync_endpoint, timeout=5)
            checks.append(Check("serveur de synchro", True, settings.anki_sync_endpoint))
        except urllib.error.HTTPError as exc:  # it answers: reachable
            checks.append(Check("serveur de synchro", True, f"{settings.anki_sync_endpoint} (HTTP {exc.code})"))
        except OSError as exc:  # a warning: before `up`, the sync service is not running yet
            checks.append(Check("serveur de synchro", False, f"{settings.anki_sync_endpoint} : {exc}", blocking=False))

    try:
        import anki.buildinfo
        import pymupdf

        checks.append(Check("versions", True, f"anki {anki.buildinfo.version}, pymupdf {pymupdf.__version__}",
                            blocking=False))
    except Exception as exc:
        checks.append(Check("versions", False, str(exc), blocking=False))
    return checks
