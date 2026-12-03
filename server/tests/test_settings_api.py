import json

import pytest
from fastapi.testclient import TestClient

from app import anki_export, runtime_settings
from app.config import Settings
from app.main import create_app
from tests.conftest import PASSWORD, TOKEN
from tests.test_documents_api import auth_client, pdf_bytes, upload  # noqa: F401  (fixture)


def by_key(payload):
    return {s["key"]: s for s in payload["settings"]}


def test_page_lists_editable_settings_and_never_secrets(auth_client):
    data = auth_client.get("/api/settings").json()
    s = by_key(data)
    assert set(s) == set(runtime_settings.EDITABLE)
    assert s["max_upload_mb"].items() >= {"value": 100, "default": 100, "origin": "default", "unit": "Mo", "gt": 0}.items()
    assert s["worker_gpu_check"]["choices"] == ["auto", "amd", "nvidia", "off"]
    assert data["info"]["secrets"] == {"WORKER_TOKEN": True, "APP_PASSWORD_HASH": True, "ANKI_SYNC_PASSWORD": False}
    text = json.dumps(data)
    assert TOKEN not in text and "scrypt$" not in text
    assert data["info"]["versions"]["anki"]


def test_a_change_applies_at_once_and_can_be_undone(auth_client):
    r = auth_client.put("/api/settings", json={"max_upload_mb": 1})
    assert r.status_code == 200, r.text
    assert by_key(r.json())["max_upload_mb"].items() >= {"value": 1, "default": 100, "origin": "ui"}.items()
    big = pdf_bytes() + b"%" * (1024 * 1024 + 10)
    assert upload(auth_client, big).status_code == 413  # no restart needed

    r = auth_client.put("/api/settings", json={"max_upload_mb": None})
    assert by_key(r.json())["max_upload_mb"].items() >= {"value": 100, "origin": "default"}.items()
    assert upload(auth_client, big).status_code == 201


def test_background_components_get_the_new_values(auth_client):
    auth_client.put("/api/settings", json={"chunk_target_tokens": 800, "purge_after_days": 5})
    state = auth_client.app.state
    assert state.extractor.settings.chunk_target_tokens == 800
    assert state.maintenance.settings.purge_after_days == 5
    assert state.anki.settings.purge_after_days == 5


@pytest.mark.parametrize("changes,message", [
    ({"max_upload_mb": 0}, "Taille maximale"),
    ({"worker_gpu_check": "intel"}, "Outil de contrôle"),
    ({"app_password_hash": "x"}, "non modifiable"),
    ({"worker_token": "x"}, "non modifiable"),
    ({"app_db_path": "/tmp/x"}, "non modifiable"),
    ({"max_pages": 10, "max_upload_mb": -1}, "Taille maximale"),  # all or nothing
])
def test_invalid_changes_are_refused_and_nothing_is_saved(auth_client, changes, message):
    r = auth_client.put("/api/settings", json=changes)
    assert r.status_code == 422 and message in r.json()["detail"]
    assert all(s["origin"] != "ui" for s in auth_client.get("/api/settings").json()["settings"])


def test_overrides_survive_a_restart(settings):
    with TestClient(create_app(settings)) as c:
        c.post("/api/auth/login", json={"password": PASSWORD})
        c.put("/api/settings", json={"lease_seconds": 1200, "worker_gpu_card": "card1"})
    with TestClient(create_app(settings)) as c:
        assert c.app.state.settings.lease_seconds == 1200
        assert c.app.state.base_settings.lease_seconds == 600
        assert runtime_settings.worker_config(c.app.state.settings) == {"gpu_card": "card1"}


def test_settings_page_needs_a_session(client):
    assert client.get("/api/settings").status_code == 401
    assert client.put("/api/settings", json={"max_pages": 5}).status_code == 401


def test_origin_shows_environment_values():
    base = Settings(max_pages=42)
    described = {d["key"]: d for d in runtime_settings.describe(base, {}, env={"MAX_PAGES": "42"})}
    assert described["max_pages"]["origin"] == "env" and described["max_upload_mb"]["origin"] == "default"


def test_empty_text_clears_an_optional_setting():
    assert runtime_settings.validate("worker_gpu_card", "  ") is None
    assert runtime_settings.validate("default_profile", "general-fr") == "general-fr"


def test_purge_delay_comes_from_the_settings(db):
    doc = db.execute("INSERT INTO documents (filename, sha256, status, created_at) VALUES ('d', 's', 'validated', 0)"
                     ).lastrowid
    chunk = db.execute("INSERT INTO chunks (document_id, idx, text) VALUES (?, 0, 't')", (doc,)).lastrowid
    db.execute("INSERT INTO card_drafts (chunk_id, note_type, fields_json, status, anki_state)"
               " VALUES (?, 'Basic', '{}', 'accepted', 'synced')", (chunk,))
    anki_export.refresh_status(db, doc, 1000, purge_days=5)
    assert db.execute("SELECT status, purge_after FROM documents").fetchone()[:] == ("in_anki", 1000 + 5 * 86400)


def test_a_domain_example_is_not_the_default_profile(auth_client):
    marked = [p["name"] for p in auth_client.get("/api/profiles").json() if p["default"]]
    assert marked == ["general-fr"]  # although "exemple-dcs-en" comes first


def test_default_profile_is_marked(auth_client):
    profiles = auth_client.get("/api/profiles").json()
    assert [p["default"] for p in profiles].count(True) == 1
    other = profiles[-1]["name"]
    auth_client.put("/api/settings", json={"default_profile": other})
    assert next(p for p in auth_client.get("/api/profiles").json() if p["default"])["name"] == other
