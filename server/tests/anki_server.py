"""A real Anki sync server (python -m anki.syncserver) and a "desktop" client, for tests."""

import os
import signal
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

from anki.collection import Collection
from anki.sync import SyncOutput

USER, PASSWORD = "tester", "sync-test-password"
# Kept before any test spy replaces it: the desktop legitimately uploads.
_REAL_FULL_SYNC = Collection.full_upload_or_download


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class SyncServer:
    def __init__(self, base: Path):
        self.base = base
        self.port = free_port()
        self.endpoint = f"http://127.0.0.1:{self.port}/"
        self.start()

    def start(self):
        """(Re)start the server on the same port and base directory."""
        base = self.base
        base.mkdir(parents=True, exist_ok=True)
        env = {
            **os.environ,
            "SYNC_USER1": f"{USER}:{PASSWORD}",
            "SYNC_BASE": str(base),
            "SYNC_HOST": "127.0.0.1",
            "SYNC_PORT": str(self.port),
        }
        self.log = open(base / "server.log", "ab")
        self.proc = subprocess.Popen(
            [sys.executable, "-m", "anki.syncserver"], env=env, stdout=self.log, stderr=subprocess.STDOUT
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(self.endpoint, timeout=1)
                return
            except urllib.error.HTTPError:
                return  # up (it answers 404 on /)
            except OSError:
                time.sleep(0.1)
        raise RuntimeError("sync server did not start")

    def stop(self):
        self.proc.send_signal(signal.SIGTERM)
        try:
            self.proc.wait(5)
        except subprocess.TimeoutExpired:
            self.proc.kill()
        self.log.close()


class Desktop:
    """Stands for Anki Desktop: the device that owns the reference collection."""

    def __init__(self, path: Path, endpoint: str):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.col = Collection(str(path))
        self.auth = self.col.sync_login(USER, PASSWORD, endpoint)

    def add(self, front: str, back: str = "back", deck: str = "Default", tags=()) -> int:
        note = self.col.new_note(self.col.models.by_name("Basic"))
        note["Front"], note["Back"] = front, back
        note.tags = list(tags)
        self.col.add_note(note, self.col.decks.id(deck))
        return note.id

    def sync(self) -> int:
        """Normal sync; a full sync from the desktop is an upload (it is the reference)."""
        out = self.col.sync_collection(self.auth, False)
        if out.required in (SyncOutput.FULL_SYNC, SyncOutput.FULL_UPLOAD):
            self.col.close_for_full_sync()
            _REAL_FULL_SYNC(self.col, auth=self.auth, server_usn=out.server_media_usn, upload=True)
            self.col.reopen(after_full_sync=True)
        return out.required

    def fronts(self) -> set[str]:
        return {self.col.get_note(i)["Front"] for i in self.col.find_notes("")}

    def close(self):
        self.col.close()
