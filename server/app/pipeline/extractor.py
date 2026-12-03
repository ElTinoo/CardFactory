"""Background extraction: one PDF at a time, each in a child process.

No task queue library: a single thread takes `uploaded` documents from the
database, runs app.pipeline.extract_child, and stores the result.
"""

import json
import logging
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from app import documents
from app.config import Settings
from app.db.connection import connect
from app.pipeline.pdf import ExtractionError

log = logging.getLogger("cardfactory.extractor")

SERVER_DIR = Path(__file__).resolve().parents[2]
POLL_SECONDS = 5.0


def file_path(settings: Settings, sha256: str) -> Path:
    return settings.files_dir / f"{sha256}.pdf"


def layout_path(settings: Settings, sha256: str) -> Path:
    """What the extraction did, page by page (the preparation viewer reads it)."""
    return settings.files_dir / "layout" / f"{sha256}.json"


def cache_dir(settings: Settings, sha256: str) -> Path:
    """Rendered page images."""
    return settings.files_dir / "pages" / sha256


def remove_derived(settings: Settings, sha256: str) -> None:
    """Layout and page images of a document (deleted with its PDF)."""
    import shutil

    layout_path(settings, sha256).unlink(missing_ok=True)
    shutil.rmtree(cache_dir(settings, sha256), ignore_errors=True)


def run_extraction(path: Path, *, target_tokens: int, settings: Settings, title: str = "Document",
                   rules: str | None = None, read: dict[str, dict] | None = None) -> dict[str, Any]:
    """Run the extraction in a child process; any failure becomes an ExtractionError."""
    cmd = [
        sys.executable,
        "-m",
        "app.pipeline.extract_child",
        str(path),
        "--target-tokens",
        str(target_tokens),
        "--max-pages",
        str(settings.max_pages),
        "--max-memory-mb",
        str(settings.extract_max_memory_mb),
        "--title",
        title,
    ]
    if rules:
        cmd += ["--rules", rules]
    if read:
        cmd.append("--texts-stdin")
    try:
        proc = subprocess.run(
            cmd, cwd=SERVER_DIR, input=json.dumps(read) if read else "", capture_output=True, text=True, timeout=settings.extract_timeout, check=False
        )
    except subprocess.TimeoutExpired:
        raise ExtractionError(f"extraction trop longue (plus de {settings.extract_timeout} s)") from None
    if proc.returncode != 0:
        detail = proc.stderr.strip().splitlines()[-1:] or [f"code {proc.returncode}"]
        if proc.returncode < 0:
            detail = [f"signal {-proc.returncode}"]
        raise ExtractionError(f"le processus d'extraction a échoué ({detail[0][:300]})")
    try:
        out = json.loads(proc.stdout)
    except ValueError:
        raise ExtractionError("réponse illisible du processus d'extraction") from None
    if not out.get("ok"):
        raise ExtractionError(out.get("error") or "erreur inconnue")
    return out["result"]


class Extractor:
    def __init__(self, settings: Settings):
        self.settings = settings
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()  # one extraction at a time, thread or direct call

    def _conn(self):
        return connect(self.settings.app_db_path, self.settings.app_db_journal_mode)

    def process_next(self) -> int | None:
        """Extract the oldest uploaded document; return its id, or None if there was nothing to do."""
        with self._lock:
            from app import reading, review  # they import this module

            conn = self._conn()
            try:
                doc = documents.claim_next(conn)
                if doc is None:
                    return None
                target = doc["chunk_target_tokens"] or self.settings.chunk_target_tokens
                read = reading.validated(conn, doc["id"])
                try:
                    result = run_extraction(
                        file_path(self.settings, doc["sha256"]),
                        target_tokens=target,
                        settings=self.settings,
                        title=Path(doc["filename"]).stem,
                        rules=doc["prep_rules_json"],
                        read=read,
                    )
                except ExtractionError as exc:
                    documents.mark_error(conn, doc["id"], str(exc))
                    log.warning("document %d: extraction failed: %s", doc["id"], exc)
                else:
                    layout = layout_path(self.settings, doc["sha256"])
                    layout.parent.mkdir(parents=True, exist_ok=True)
                    layout.write_text(json.dumps(result.pop("layout", []), ensure_ascii=False), encoding="utf-8")
                    documents.store_extraction(conn, doc["id"], result)
                    review.refresh_status(conn, doc["id"], int(time.time()), self.settings.purge_after_days)
                    log.info("document %d: %d pages, %d chunks", doc["id"], result["page_count"], len(result["chunks"]))
                reading.rechunk_if_changed(conn, doc["id"], read)
                return doc["id"]
            finally:
                conn.close()

    def wake(self) -> None:
        self._wake.set()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                while self.process_next() is not None and not self._stop.is_set():
                    pass
            except Exception:
                log.exception("extractor loop error")
            self._wake.wait(POLL_SECONDS)
            self._wake.clear()

    def start(self) -> None:
        conn = self._conn()
        try:
            if n := documents.reset_stale(conn):
                log.info("%d interrupted extraction(s) back in the queue", n)
        finally:
            conn.close()
        self._thread = threading.Thread(target=self._run, name="extractor", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        self._wake.set()
        if self._thread:
            self._thread.join(timeout=10)
