"""Periodic maintenance: purge of original PDFs once their cards are in Anki (docs/design.md §9).

A document in Anki gets purge_after = +30 days. Past that date its PDF file is deleted;
its chunks, cards and excerpts are kept. A small thread checks every hour.
"""

import logging
import threading

from app import journal, similar
from app.config import Settings
from app.db.connection import connect
from app.pipeline.extractor import file_path, remove_derived

log = logging.getLogger("cardfactory.maintenance")

INTERVAL_SECONDS = 3600


def purge_due(conn, settings: Settings, now: int) -> list[int]:
    rows = conn.execute(
        "SELECT id, sha256 FROM documents"
        " WHERE status = 'in_anki' AND purge_after IS NOT NULL AND purge_after <= ? AND purged_at IS NULL",
        (now,),
    ).fetchall()
    purged = []
    for row in rows:
        try:
            file_path(settings, row["sha256"]).unlink(missing_ok=True)
            remove_derived(settings, row["sha256"])
        except OSError as exc:
            log.warning("document %d: PDF not purged: %s", row["id"], exc)
            continue
        conn.execute("UPDATE documents SET purged_at = ? WHERE id = ?", (now, row["id"]))
        purged.append(row["id"])
    if purged:
        log.info("original PDF purged for documents %s", purged)
    return purged


class Maintenance:
    def __init__(self, settings: Settings, clock):
        self.settings = settings
        self.clock = clock
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def run_once(self) -> list[int]:
        conn = connect(self.settings.app_db_path, self.settings.app_db_journal_mode)
        try:
            similar.prune(conn, self.settings)
            journal.prune(conn, self.clock())
            return purge_due(conn, self.settings, self.clock())
        finally:
            conn.close()

    def _run(self) -> None:
        while not self._stop.is_set():
            try:
                self.run_once()
            except Exception:
                log.exception("maintenance error")
            self._stop.wait(INTERVAL_SECONDS)

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="maintenance", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread:
            self._thread.join(timeout=5)
