import logging
import re
import threading
from pathlib import Path

import pytest
from anki.collection import Collection
from fastapi.testclient import TestClient

from app.anki_bridge import AnkiBridge, AnkiError, Busy, find_note_by_guid
from app.anki_bridge.bridge import EMPTY_SERVER, NO_CARDS
from app.config import Settings
from app.main import create_app
from tests.anki_server import _REAL_FULL_SYNC, PASSWORD, USER, Desktop, SyncServer
from tests.conftest import PASSWORD as UI_PASSWORD


@pytest.fixture
def server(tmp_path):
    srv = SyncServer(tmp_path / "sync")
    yield srv
    srv.stop()


@pytest.fixture
def desktop(tmp_path, server):
    d = Desktop(tmp_path / "desktop" / "collection.anki2", server.endpoint)
    d.add("Seed question")
    d.sync()  # empty server: the desktop uploads the reference collection
    yield d
    d.close()


@pytest.fixture
def anki_settings(settings, server):
    return Settings(
        **{
            **settings.model_dump(),
            "anki_sync_endpoint": server.endpoint,
            "anki_sync_username": USER,
            "anki_sync_password": PASSWORD,
        }
    )


@pytest.fixture
def bridge(anki_settings):
    b = AnkiBridge(anki_settings)
    yield b
    b.close()


@pytest.fixture
def no_upload(monkeypatch):
    """Spy: the app must never call a full sync with upload=True."""
    calls = []
    real = Collection.full_upload_or_download

    def spy(self, *, auth, server_usn, upload):
        calls.append(upload)
        assert upload is False, "the app tried to upload the collection"
        return real(self, auth=auth, server_usn=server_usn, upload=upload)

    monkeypatch.setattr(Collection, "full_upload_or_download", spy)
    return calls


def app_fronts(bridge) -> set[str]:
    with bridge.session() as col:
        return {col.get_note(i)["Front"] for i in col.find_notes("")}


# --- sync ------------------------------------------------------------------------------


def test_first_sync_downloads_the_collection(bridge, desktop, no_upload):
    assert not bridge.path.exists()
    assert bridge.sync().kind == "full_download"
    assert no_upload == [False]
    assert app_fronts(bridge) == {"Seed question"}

    snap = bridge.snapshot()
    types = {n.name: n for n in snap.notetypes}
    assert types["Basic"].fields == ["Front", "Back"] and types["Basic"].kind == "standard"
    assert types["Cloze"].fields == ["Text", "Back Extra"] and types["Cloze"].kind == "cloze"
    assert types["Basic"].sort_field == "Front"
    assert "Default" in {d.name for d in snap.decks}
    assert bridge.status.last_result == "full_download" and bridge.status.last_error is None


def test_normal_sync_both_ways(bridge, desktop, no_upload):
    bridge.sync()
    desktop.add("Added on desktop")
    desktop.sync()
    assert bridge.sync().kind == "synced"
    assert "Added on desktop" in app_fronts(bridge)

    with bridge.session() as col:  # a note added by the app reaches the desktop
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"], note.guid = "Added by the app", "cf-test-1"
        col.add_note(note, col.decks.id("Default"))
    bridge.sync()
    desktop.sync()
    assert "Added by the app" in desktop.fronts()
    assert no_upload == [False]  # only the first download


def test_full_sync_after_desktop_schema_change_is_a_download(bridge, desktop, no_upload):
    bridge.sync()
    with bridge.session() as col:  # a local note never synced: lost in the download
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"] = "Local only"
        col.add_note(note, col.decks.id("Default"))
    hook_calls = []
    bridge.after_full_download.append(lambda col: hook_calls.append(col.note_count()))

    nt = desktop.col.models.by_name("Basic")  # the desktop changes a note type → full upload
    desktop.col.models.add_field(nt, desktop.col.models.new_field("Extra"))
    desktop.col.models.update_dict(nt)
    desktop.sync()

    assert bridge.sync().kind == "full_download"
    assert no_upload == [False, False]
    assert "Local only" not in app_fronts(bridge)
    assert hook_calls == [1]
    assert {n.name: n for n in bridge.snapshot().notetypes}["Basic"].fields == ["Front", "Back", "Extra"]


def test_fresh_local_copy_and_empty_server_are_refused(bridge, server, no_upload):
    """The app's own fresh collection and an empty server look "in sync" to Anki: the app must not
    trust that copy (its note types are Anki's defaults, not the user's)."""
    with bridge.session() as col:  # a fresh local collection, with a note of the app's own
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"] = "Local only"
        col.add_note(note, col.decks.id("Default"))
    with pytest.raises(AnkiError, match="ne contient aucune carte"):
        bridge.sync()
    assert no_upload == [False]  # it tried to download, never to upload
    assert bridge.status.last_error == NO_CARDS
    assert not bridge.ready
    assert bridge.snapshot().notetypes == []
    assert app_fronts(bridge) == set()  # the local note is gone with the fresh copy


def test_server_collection_without_cards_is_refused(tmp_path, bridge, server, no_upload):
    empty = Desktop(tmp_path / "empty-desktop" / "collection.anki2", server.endpoint)
    empty.col.close_for_full_sync()
    _REAL_FULL_SYNC(empty.col, auth=empty.auth, server_usn=None, upload=True)
    empty.col.reopen(after_full_sync=True)
    empty.close()
    with pytest.raises(AnkiError, match="ne contient aucune carte"):
        bridge.sync()
    assert not bridge.ready and bridge.snapshot().notetypes == []


def test_first_download_replaces_a_fresh_local_copy(bridge, desktop, no_upload):
    """The reported case: notes added to a never-downloaded copy, then the desktop uploads its collection."""
    with bridge.session() as col:
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"] = "Local only"
        col.add_note(note, col.decks.id("Default"))
    assert bridge.sync().kind == "full_download"
    assert bridge.ready
    assert app_fronts(bridge) == {"Seed question"}
    assert no_upload == [False]


def test_empty_server_is_refused_once_the_copy_is_trusted(bridge, server, desktop, no_upload, anki_settings):
    bridge.sync()  # trusted copy
    with bridge.session() as col:
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"] = "x"
        col.add_note(note, col.decks.id("Default"))
    server.stop()  # the server loses its data
    import shutil
    shutil.rmtree(server.base)
    server.start()
    with pytest.raises(AnkiError, match="serveur de synchro est vide"):
        bridge.sync()
    assert no_upload == [False]  # the first download only: nothing uploaded, no second download
    assert bridge.status.last_error == EMPTY_SERVER


def test_wrong_password(anki_settings, desktop, caplog):
    bad = AnkiBridge(Settings(**{**anki_settings.model_dump(), "anki_sync_password": "wrong-pass"}))
    with caplog.at_level(logging.DEBUG), pytest.raises(AnkiError, match="identifiants"):
        bad.sync()
    assert "wrong-pass" not in caplog.text and PASSWORD not in caplog.text
    bad.close()


def test_unreachable_server(settings):
    from tests.anki_server import free_port

    b = AnkiBridge(
        Settings(
            **{
                **settings.model_dump(),
                "anki_sync_endpoint": f"http://127.0.0.1:{free_port()}/",
                "anki_sync_username": "u",
                "anki_sync_password": "p",
            }
        )
    )
    with pytest.raises(AnkiError, match="injoignable"):
        b.sync()
    assert b.status.last_error
    b.close()


def test_not_configured(settings):
    b = AnkiBridge(settings)
    assert not b.configured
    with pytest.raises(AnkiError, match="non configurée"):
        b.sync()


def test_one_operation_at_a_time(bridge, desktop):
    bridge.sync()
    entered, release = threading.Event(), threading.Event()

    def hold():
        with bridge.session():
            entered.set()
            release.wait(5)

    t = threading.Thread(target=hold)
    t.start()
    entered.wait(5)
    with pytest.raises(Busy):
        bridge.sync(wait=False)
    assert bridge.status.busy
    release.set()
    t.join()
    assert bridge.sync(wait=False).kind == "synced"


def test_change_right_after_a_sync_is_not_lost(bridge, desktop):
    """sync → add → sync within milliseconds (what step 7 does) must push the note."""
    bridge.sync()
    for i in range(5):
        desktop.add(f"Desktop {i}")
        desktop.sync()
        bridge.sync()  # pulls: the last sync time is "now"
        with bridge.session() as col:
            note = col.new_note(col.models.by_name("Basic"))
            note["Front"] = f"App {i}"
            col.add_note(note, col.decks.id("Default"))
        bridge.sync()
        with bridge.session() as col:
            assert col.db.scalar("SELECT usn FROM notes WHERE id = ?", note.id) != -1, f"note {i} not pushed"
    desktop.sync()
    assert {f"App {i}" for i in range(5)} <= desktop.fronts()


def test_find_note_by_guid(bridge, desktop):
    bridge.sync()
    with bridge.session() as col:
        assert find_note_by_guid(col, "cf-absent") is None
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"], note.guid = "g", "cf-guid-7"
        col.add_note(note, col.decks.id("Default"))
        assert find_note_by_guid(col, "cf-guid-7") == note.id


def test_reset_downloads_again(bridge, desktop):
    bridge.sync()
    with bridge.session() as col:
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"] = "Local only"
        col.add_note(note, col.decks.id("Default"))
    assert bridge.reset().kind == "full_download"
    assert app_fronts(bridge) == {"Seed question"}


# --- API ---------------------------------------------------------------------------------


def test_api(anki_settings, desktop):
    s = Settings(**{**anki_settings.model_dump(), "anki_sync_on_startup": False})
    with TestClient(create_app(s)) as c:
        c.post("/api/auth/login", json={"password": UI_PASSWORD})
        assert c.get("/api/anki/status").json()["configured"] is True
        assert c.get("/api/anki/notetypes").json() == []  # no copy yet
        r = c.post("/api/anki/sync")
        assert r.status_code == 200 and r.json()["result"] == "full_download"
        names = {n["name"]: n for n in c.get("/api/anki/notetypes").json()}
        assert names["Cloze"]["fields"] == ["Text", "Back Extra"]
        assert "Default" in [d["name"] for d in c.get("/api/anki/decks").json()]
        st = c.get("/api/anki/status").json()
        assert (st["last_result"], st["last_error"], st["busy"]) == ("full_download", None, False)


def test_api_sync_busy_and_unconfigured(settings, anki_settings, desktop):
    with TestClient(create_app(settings)) as c:  # not configured
        c.post("/api/auth/login", json={"password": UI_PASSWORD})
        assert c.post("/api/anki/sync").status_code == 503
    s = Settings(**{**anki_settings.model_dump(), "anki_sync_on_startup": False})
    with TestClient(create_app(s)) as c:
        c.post("/api/auth/login", json={"password": UI_PASSWORD})
        bridge = c.app.state.anki
        with bridge.session():
            assert c.post("/api/anki/sync").status_code == 409


def test_startup_sync_in_background(anki_settings, desktop):
    with TestClient(create_app(anki_settings)) as c:
        bridge = c.app.state.anki
        for _ in range(100):
            if bridge.status.last_result or bridge.status.last_error:
                break
            threading.Event().wait(0.1)
        assert bridge.status.last_result == "full_download"


# --- guard rails on the code -------------------------------------------------------------

FORBIDDEN = {
    r"upload\s*=\s*True": "the app never uploads the collection",
    r"models\.(add|save|update|update_dict|add_field|rem|remove|add_template|rename_field|set_sort_index)\b":
        "the app never creates or changes a note type",
    r"\bmod_schema\(": "the app never changes the collection schema",
}


def test_code_never_uploads_nor_changes_note_types():
    app_dir = Path(__file__).parents[1] / "app"
    offenders = []
    for path in app_dir.rglob("*.py"):
        text = path.read_text()
        for pattern, rule in FORBIDDEN.items():
            for m in re.finditer(pattern, text):
                line = text[: m.start()].count("\n") + 1
                offenders.append(f"{path.relative_to(app_dir)}:{line}: {rule}")
    assert offenders == []
