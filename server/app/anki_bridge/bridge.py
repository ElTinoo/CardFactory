"""The app's own copy of the Anki collection, synced like one more device (docs/design.md §8).

Rules enforced here:
- one operation on the collection at a time (a lock);
- a full sync is always a download, never an upload; an empty server is refused;
- the copy is trusted only once it came from a full download of a collection holding cards
  (marker file next to it): until then, the first sync downloads, and nothing is read from it;
- note types are only read, never created or changed;
- the sync key (hkey) lives in memory only.
The local copy is only a cache: the reference is the sync server.
"""

import logging
import shutil
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from anki.collection import Collection
from anki.errors import NetworkError, SyncError, SyncErrorKind
from anki.sync import SyncAuth, SyncOutput

from app.config import Settings

log = logging.getLogger("cardfactory.anki")

COLLECTION_FILE = "collection.anki2"
# Written next to the copy after a successful full download: the copy is the server's, not a fresh local one.
READY_MARKER = ".downloaded"
IMAGE_OCCLUSION_KIND = 6
MEDIA_TIMEOUT = 300  # seconds
EMPTY_SERVER = (
    "le serveur de synchro est vide : faites d'abord un envoi complet depuis Anki Desktop "
    "(Synchroniser → Envoyer vers AnkiWeb/le serveur), puis relancez la synchro"
)
NO_CARDS = (
    "la collection du serveur de synchro ne contient aucune carte : depuis Anki Desktop, faites d'abord un envoi "
    "complet (Synchroniser → Envoyer) d'une collection qui contient au moins une carte, puis relancez la synchro"
)


class AnkiError(Exception):
    """A sync or collection problem, with a message fit for the UI."""


class Busy(AnkiError):
    pass


@dataclass(frozen=True)
class NoteType:
    id: int
    name: str
    kind: str  # "standard" | "cloze"
    fields: list[str]
    sort_field: str
    # Anki's originalStockKind: 1 Basic…, 5 Cloze, 6 Image Occlusion (0 = custom/unknown).
    stock_kind: int = 0

    @property
    def image_occlusion(self) -> bool:
        return self.stock_kind == IMAGE_OCCLUSION_KIND


@dataclass(frozen=True)
class Deck:
    id: int
    name: str


@dataclass
class Status:
    configured: bool
    busy: bool = False
    last_sync_at: int | None = None
    last_result: str | None = None  # "synced" | "full_download"
    last_error: str | None = None
    server_message: str | None = None
    media_error: str | None = None  # the last sending of the figures' images (anki_export.push_images)


@dataclass(frozen=True)
class SyncResult:
    # "synced": normal sync (changes, if any, went both ways); "full_download": the copy was replaced.
    # (SyncOutput.required tells what is still required after the sync, not what was done.)
    kind: str
    server_message: str = ""


@dataclass
class Snapshot:
    decks: list[Deck] = field(default_factory=list)
    notetypes: list[NoteType] = field(default_factory=list)


# The types carried by our .apkg files (app/anki_package.py). Importing one adds them to the user's collection.
OWN_TYPES = {1764600000001: "CardFactory Basic", 1764600000002: "CardFactory Cloze", 1764600000003: "CardFactory Image Occlusion"}


def users_types(candidates: list, key: Callable[[Any], tuple[int, str]]) -> list:
    """Among note types of the same stock kind, the user's own; ours only when there is nothing else. `key`: (id, name)."""
    def ours(item) -> bool:
        type_id, name = key(item)
        return int(type_id) in OWN_TYPES or name in OWN_TYPES.values()
    return [c for c in candidates if not ours(c)] or candidates


def read_notetypes(col: Collection) -> list[NoteType]:
    out = []
    for entry in col.models.all_names_and_ids():
        nt = col.models.get(entry.id)
        fields = [f["name"] for f in nt["flds"]]
        sort = fields[nt.get("sortf", 0)] if fields else ""
        kind = "cloze" if nt.get("type") == 1 else "standard"
        out.append(NoteType(int(nt["id"]), nt["name"], kind, fields, sort, int(nt.get("originalStockKind") or 0)))
    return out


def read_decks(col: Collection) -> list[Deck]:
    """Filtered decks excluded: cards cannot be added to them."""
    return [Deck(int(d.id), d.name) for d in col.decks.all_names_and_ids(include_filtered=False)]


def _now_ms() -> int:
    return time.time_ns() // 1_000_000


def _wait_past_last_sync(col: Collection, max_wait: float = 2.0) -> None:
    """Anki only pushes local changes when the collection mtime is *after* the last sync time.

    A change made in the same millisecond as the last sync (sync → add → sync, as the app does)
    would be skipped until a later change: wait until the clock has moved past it.
    """
    last_sync = col.db.scalar("SELECT ls FROM col") or 0
    deadline = time.monotonic() + max_wait
    while _now_ms() <= last_sync:
        if time.monotonic() > deadline:
            log.warning("last sync time is %d ms in the future: clock skew with the sync server?", last_sync - _now_ms())
            return
        time.sleep(0.002)


def find_note_by_guid(col: Collection, guid: str) -> int | None:
    """add_note() does not refuse a duplicate guid: callers must check with this first."""
    return col.db.scalar("SELECT id FROM notes WHERE guid = ?", guid)


class AnkiBridge:
    def __init__(self, settings: Settings, clock: Callable[[], int] = lambda: int(time.time())):
        self.settings = settings
        self.clock = clock
        self._lock = threading.Lock()
        self._col: Collection | None = None
        self._auth: SyncAuth | None = None
        self._snapshot = Snapshot()
        self.status = Status(configured=self.configured)
        # Called (inside the lock, collection open) after each full download; they return how many
        # notes they added (step 7 re-adds the notes that existed only in the discarded copy).
        self.after_full_download: list[Callable[[Collection], int]] = []
        # Called after each successful sync (step 7 marks the pushed notes as synced).
        self.after_sync: list[Callable[[Collection], None]] = []

    # -- configuration ----------------------------------------------------------------

    @property
    def configured(self) -> bool:
        s = self.settings
        return bool(s.anki_sync_endpoint and s.anki_sync_username and s.anki_sync_password_value())

    @property
    def path(self) -> Path:
        return self.settings.app_collection_dir / COLLECTION_FILE

    @property
    def _marker(self) -> Path:
        return self.settings.app_collection_dir / READY_MARKER

    @property
    def ready(self) -> bool:
        """The copy came from a full download of a collection with cards (never a fresh local collection)."""
        return self._marker.exists()

    # -- locking ------------------------------------------------------------------------

    @contextmanager
    def session(self, *, wait: bool = True) -> Iterator[Collection]:
        """Exclusive access to the open collection."""
        if not self._lock.acquire(blocking=wait):
            raise Busy("une opération Anki est déjà en cours")
        self.status.busy = True
        try:
            col = self._open()
            _wait_past_last_sync(col)
            yield col
        finally:
            self.status.busy = False
            self._lock.release()

    def _open(self) -> Collection:
        if self._col is None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self._col = Collection(str(self.path))
        return self._col

    def close(self) -> None:
        with self._lock:
            if self._col is not None:
                self._col.close()
                self._col = None

    # -- sync ---------------------------------------------------------------------------

    def _login(self, col: Collection) -> SyncAuth:
        if self._auth is None:
            s = self.settings
            self._auth = col.sync_login(s.anki_sync_username, s.anki_sync_password_value(), s.anki_sync_endpoint)
        return self._auth

    def _full_download(self, col: Collection, auth: SyncAuth, server_usn: int | None) -> Collection:
        """The only full sync this app ever does."""
        col.close_for_full_sync()
        try:
            col.full_upload_or_download(auth=auth, server_usn=server_usn, upload=False)
        finally:
            col.reopen(after_full_sync=True)
        if col.card_count() == 0:
            # An empty collection is not a user's collection: its note types would be Anki's defaults
            # (e.g. English "Basic" instead of the user's "Basique"), and cards made for them would not fit.
            self._marker.unlink(missing_ok=True)
            self._snapshot = Snapshot()
            raise AnkiError(NO_CARDS)
        self._marker.write_text(str(self.clock()), encoding="utf-8")
        if self.after_full_download:
            _wait_past_last_sync(col)  # changes in the same millisecond as the download would not be pushed
            added = sum(hook(col) or 0 for hook in self.after_full_download)
            if added:
                log.info("%d note(s) re-added after the full download: pushing them", added)
                col.sync_collection(auth, False)
        return col

    def _sync_locked(self, col: Collection) -> SyncResult:
        if not self.ready:
            # Never trust a copy the app did not download: a fresh local collection and an empty server
            # look "in sync" to Anki, which would let the app work on its own default note types.
            log.info("no downloaded copy yet: downloading the collection from the server")
            self._full_download(col, self._login(col), None)
            self._snapshot = Snapshot(read_decks(col), read_notetypes(col))
            return SyncResult("full_download")
        for attempt in (1, 2):
            auth = self._login(col)
            try:
                out = col.sync_collection(auth, False)  # media: only when a figure is sent (sync_media)
                break
            except SyncError as exc:
                if exc.kind == SyncErrorKind.AUTH and attempt == 1:
                    self._auth = None  # stale key: log in again once
                    continue
                raise
        col.models._clear_cache()  # the library keeps the note types as they were before the sync (a renamed one, e.g.)
        if out.new_endpoint:
            self._auth = SyncAuth(hkey=auth.hkey, endpoint=out.new_endpoint)

        if out.required == SyncOutput.FULL_UPLOAD:
            raise AnkiError(EMPTY_SERVER)
        if out.required in (SyncOutput.FULL_SYNC, SyncOutput.FULL_DOWNLOAD):
            log.info("full sync required: downloading the collection from the server")
            self._full_download(col, self._auth or auth, out.server_media_usn)
            kind = "full_download"
        else:
            kind = "synced"
        self._snapshot = Snapshot(read_decks(col), read_notetypes(col))
        return SyncResult(kind, out.server_message or "")

    def sync_media(self, col: Collection, timeout: float = MEDIA_TIMEOUT) -> None:
        """Exchange the images and sounds with the server, inside an open session and after a successful sync.

        Anki offers no way to send a file alone: the first time, everything the collection uses is downloaded too.
        Interrupted by the timeout, it continues from there at the next call."""
        try:
            self._wait_for_media(col, timeout)  # one may be running since a full download
            col.sync_media(self._login(col))
            self._wait_for_media(col, timeout)
        except AnkiError:
            raise
        except Exception as exc:  # SyncError, NetworkError, or an error of the media folder
            raise AnkiError(f"synchro des images impossible : {exc}") from None

    @staticmethod
    def _wait_for_media(col: Collection, timeout: float) -> None:
        deadline = time.monotonic() + timeout
        while col.media_sync_status().active:  # raises when the sync failed
            if time.monotonic() > deadline:
                col.abort_media_sync()
                raise AnkiError("synchro des images trop longue : elle reprendra à la prochaine synchro")
            time.sleep(0.1)

    def _check_configured(self) -> None:
        if not self.configured:
            raise AnkiError("synchro Anki non configurée (ANKI_SYNC_ENDPOINT, ANKI_SYNC_USERNAME, ANKI_SYNC_PASSWORD)")

    def _sync_checked(self, col: Collection) -> SyncResult:
        """One sync inside an open session: errors become AnkiError, status and hooks updated."""
        try:
            result = self._sync_locked(col)
        except SyncError as exc:
            message = "identifiants de synchro refusés" if exc.kind == SyncErrorKind.AUTH else f"synchro refusée : {exc}"
            self._auth = None if exc.kind == SyncErrorKind.AUTH else self._auth
            self._record_error(message)
            raise AnkiError(message) from None
        except NetworkError as exc:
            self._record_error(f"serveur de synchro injoignable : {exc}")
            raise AnkiError(self.status.last_error) from None
        except AnkiError as exc:
            self._record_error(str(exc))
            raise
        self.status.last_sync_at = self.clock()
        self.status.last_result = result.kind
        self.status.last_error = None
        self.status.server_message = result.server_message or None
        log.info("anki sync: %s", result.kind)
        for hook in self.after_sync:
            hook(col)
        return result

    def sync(self, *, wait: bool = True) -> SyncResult:
        self._check_configured()
        with self.session(wait=wait) as col:
            return self._sync_checked(col)

    def between_syncs(self, action: Callable[[Collection], Any], *, wait: bool = True) -> tuple[Any, str | None]:
        """sync → action(col) → sync, holding the lock throughout (docs/design.md §8).

        The first sync must succeed. If the second one fails, the action's changes stay in the
        local copy and go out with the next successful sync: (result, error message).
        """
        self._check_configured()
        with self.session(wait=wait) as col:
            self._sync_checked(col)
            _wait_past_last_sync(col)
            result = action(col)
            try:
                self._sync_checked(col)
            except AnkiError as exc:
                return result, str(exc)
            return result, None

    def _record_error(self, message: str) -> None:
        self.status.last_sync_at = self.clock()
        self.status.last_result = None
        self.status.last_error = message
        log.warning("anki sync failed: %s", message)

    def sync_in_background(self) -> threading.Thread:
        def run():
            try:
                self.sync()
            except AnkiError:
                pass  # recorded in status
            except Exception:
                log.exception("unexpected error during the startup sync")

        thread = threading.Thread(target=run, name="anki-startup-sync", daemon=True)
        thread.start()
        return thread

    def reset(self) -> SyncResult:
        """Drop the local copy (a cache) and download it again."""
        with self._lock:
            if self._col is not None:
                self._col.close()
                self._col = None
            if self.path.parent.exists():
                shutil.rmtree(self.path.parent)
            self._auth = None
            self._snapshot = Snapshot()
        return self.sync()

    # -- reading ------------------------------------------------------------------------

    def snapshot(self) -> Snapshot:
        """Decks and note types as of the last sync (read from the copy if never synced yet).

        Empty until the copy came from a full download: nothing is offered from a fresh local collection."""
        if not self.ready:
            return Snapshot()
        if not self._snapshot.notetypes and self.path.exists():
            try:
                with self.session(wait=False) as col:
                    self._snapshot = Snapshot(read_decks(col), read_notetypes(col))
            except Busy:
                pass  # a sync is running: it refreshes the snapshot when done
        return self._snapshot

    def status_dict(self) -> dict[str, Any]:
        return {**self.status.__dict__, "configured": self.configured, "ready": self.ready}
