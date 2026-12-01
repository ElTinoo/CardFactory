import time

import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app
from app.pipeline.extractor import file_path
from tests.conftest import PASSWORD
from tests.pdf_factory import PageSpec, build, to_bytes


def pdf_bytes(tag="A", sections=4):
    page = PageSpec()
    for i in range(sections):
        page.heading(f"{i + 1}. Section {tag}{i}").paragraph(tag=f"{tag}X{i}")
    return to_bytes(build([page]))


@pytest.fixture
def auth_client(client):
    assert client.post("/api/auth/login", json={"password": PASSWORD}).status_code == 204
    return client


def upload(client, data: bytes, name="cours.pdf"):
    return client.post("/api/documents", files={"file": (name, data, "application/pdf")})


def extract_all(client):
    while client.app.state.extractor.process_next() is not None:
        pass


def test_upload_then_extract(auth_client, settings):
    data = pdf_bytes()
    r = upload(auth_client, data, "../../etc/Cours de test.pdf")
    assert r.status_code == 201, r.text
    doc = r.json()
    assert (doc["status"], doc["filename"], doc["size_bytes"]) == ("uploaded", "Cours de test.pdf", len(data))
    stored = list(settings.files_dir.glob("*.pdf"))
    assert len(stored) == 1 and stored[0].read_bytes() == data
    assert not list((settings.files_dir / ".incoming").iterdir())

    extract_all(auth_client)
    doc = auth_client.get(f"/api/documents/{doc['id']}").json()
    assert doc["status"] == "chunked"
    assert doc["pages"] == 1 and doc["chunk_count"] >= 1
    assert doc["page_info"][0] == {"page_no": 1, "char_count": doc["page_info"][0]["char_count"], "image_count": 0, "needs_ocr": False, "excluded": None}

    chunks = auth_client.get(f"/api/documents/{doc['id']}/chunks").json()
    assert "AX3" in "".join(c["text"] for c in chunks)
    assert all(c["tokens"] > 0 and c["heading_path"] is not None for c in chunks)

    listing = auth_client.get("/api/documents").json()
    assert [d["id"] for d in listing] == [doc["id"]]
    assert listing[0]["chunk_count"] == doc["chunk_count"]


def test_duplicate_upload(auth_client):
    data = pdf_bytes()
    first = upload(auth_client, data).json()
    r = upload(auth_client, data, "autre-nom.pdf")
    assert r.status_code == 409
    assert r.json()["id"] == first["id"]


def test_not_a_pdf(auth_client, settings):
    r = upload(auth_client, b"<html>not a pdf</html>", "page.pdf")
    assert r.status_code == 415
    assert not list(settings.files_dir.glob("*.pdf"))


def test_too_large(auth_client, settings):
    small = Settings(**{**settings.model_dump(), "max_upload_mb": 1})
    with TestClient(create_app(small)) as c:
        c.post("/api/auth/login", json={"password": PASSWORD})
        big = b"%PDF-1.7\n" + b"0" * (1024 * 1024 + 10)
        assert upload(c, big).status_code == 413
        assert not list((settings.files_dir / ".incoming").iterdir())


def test_broken_pdf_ends_in_error_and_server_keeps_working(auth_client):
    bad = upload(auth_client, b"%PDF-1.7\n\x00\x01 broken").json()
    good = upload(auth_client, pdf_bytes("B")).json()
    extract_all(auth_client)
    bad = auth_client.get(f"/api/documents/{bad['id']}").json()
    assert bad["status"] == "error" and "illisible" in bad["error"]
    assert auth_client.get(f"/api/documents/{good['id']}").json()["status"] == "chunked"
    assert auth_client.get("/health").status_code == 200


def test_reextract_with_another_target(auth_client):
    page = PageSpec()
    for i in range(10):
        page.heading(f"{i + 1}. Topic").paragraph(tag=f"R{i}")
    doc = upload(auth_client, to_bytes(build([page, PageSpec().paragraph(4)]))).json()
    extract_all(auth_client)
    before = len(auth_client.get(f"/api/documents/{doc['id']}/chunks").json())

    r = auth_client.post(f"/api/documents/{doc['id']}/reextract", json={"target_tokens": 200})
    assert r.status_code == 200 and r.json()["status"] == "uploaded"
    assert r.json()["chunk_target_tokens"] == 200
    extract_all(auth_client)
    after = len(auth_client.get(f"/api/documents/{doc['id']}/chunks").json())
    assert after > before

    assert auth_client.post(f"/api/documents/{doc['id']}/reextract", json={"target_tokens": 10}).status_code == 422


def test_reextract_refused_once_cards_exist(auth_client, db):
    doc = upload(auth_client, pdf_bytes()).json()
    extract_all(auth_client)
    chunk_id = db.execute("SELECT id FROM chunks WHERE document_id = ?", (doc["id"],)).fetchone()[0]
    db.execute("INSERT INTO card_drafts (chunk_id, note_type, fields_json) VALUES (?, 'Basic', '{}')", (chunk_id,))
    assert auth_client.post(f"/api/documents/{doc['id']}/reextract", json={}).status_code == 409


def test_delete(auth_client, settings, db):
    doc = upload(auth_client, pdf_bytes()).json()
    extract_all(auth_client)
    sha = db.execute("SELECT sha256 FROM documents WHERE id = ?", (doc["id"],)).fetchone()[0]
    assert auth_client.delete(f"/api/documents/{doc['id']}").status_code == 204
    assert not file_path(settings, sha).exists()
    assert auth_client.get(f"/api/documents/{doc['id']}").status_code == 404
    assert db.execute("SELECT COUNT(*) FROM chunks").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM document_pages").fetchone()[0] == 0


def test_unknown_document(auth_client):
    assert auth_client.get("/api/documents/99").status_code == 404
    assert auth_client.get("/api/documents/99/chunks").status_code == 404
    assert auth_client.delete("/api/documents/99").status_code == 404


def test_upload_requires_a_session(client):
    assert upload(client, pdf_bytes()).status_code == 401


def test_background_thread_extracts(settings):
    live = Settings(**{**settings.model_dump(), "extractor_enabled": True})
    with TestClient(create_app(live)) as c:
        c.post("/api/auth/login", json={"password": PASSWORD})
        doc = upload(c, pdf_bytes()).json()
        deadline = time.monotonic() + 30
        while time.monotonic() < deadline:
            status = c.get(f"/api/documents/{doc['id']}").json()["status"]
            if status in ("chunked", "error"):
                break
            time.sleep(0.1)
        assert status == "chunked"


def test_purge_fields_and_reextract_refused(auth_client, db):
    doc = upload(auth_client, pdf_bytes("P")).json()
    extract_all(auth_client)
    db.execute("UPDATE documents SET purge_after = 100, purged_at = 200 WHERE id = ?", (doc["id"],))
    data = auth_client.get(f"/api/documents/{doc['id']}").json()
    assert (data["purge_after"], data["purged_at"]) == (100, 200)
    r = auth_client.post(f"/api/documents/{doc['id']}/reextract", json={})
    assert r.status_code == 409 and "purgé" in r.json()["detail"]


def test_rename(auth_client):
    doc = upload(auth_client, pdf_bytes("R")).json()
    r = auth_client.patch(f"/api/documents/{doc['id']}", json={"title": "  Mon   cours  "})
    assert r.status_code == 200 and r.json()["title"] == "Mon cours"
    assert auth_client.get("/api/documents").json()[0]["title"] == "Mon cours"
    assert auth_client.patch(f"/api/documents/{doc['id']}", json={"title": "   "}).status_code == 422
    assert auth_client.patch(f"/api/documents/{doc['id']}", json={"title": ""}).status_code == 422
    assert auth_client.patch("/api/documents/999", json={"title": "x"}).status_code == 404


def test_delete_after_generation_removes_cards_and_jobs(auth_client, db):
    doc = upload(auth_client, pdf_bytes("D")).json()
    extract_all(auth_client)
    chunk = db.execute("SELECT id FROM chunks WHERE document_id = ?", (doc["id"],)).fetchone()[0]
    job = db.execute("INSERT INTO jobs (kind, model, payload_json, created_at, chunk_id) VALUES ('generate', 'm', '{}', 0, ?)",
                     (chunk,)).lastrowid
    db.execute("INSERT INTO card_drafts (chunk_id, job_id, note_type, fields_json, anki_state) VALUES (?, ?, 'Basic', '{}', 'synced')",
               (chunk, job))
    assert auth_client.delete(f"/api/documents/{doc['id']}").status_code == 204
    assert db.execute("SELECT COUNT(*) FROM card_drafts").fetchone()[0] == 0
    assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    assert auth_client.get(f"/api/documents/{doc['id']}").status_code == 404
