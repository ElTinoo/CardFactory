"""Exporting and importing a profile or a document with everything done on it (app/transfer.py)."""

import io
import json
import zipfile

import yaml

from tests.test_generation_api import app_client, chunked_doc, profile_id, run_worker, single_cards  # noqa: F401
from tests.test_lessons import act, cards  # noqa: F401  (fixture)


def upload(client, url, content, name):
    return client.post(url, files={"file": (name, content, "application/octet-stream")})


# --- profiles ---------------------------------------------------------------------------------------------------------


def test_a_profile_and_its_lessons_round_trip(app_client, cards):
    _, (first, *_) = cards
    act(app_client, first, "reject")
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "hors sujet"})
    r = app_client.get(f"/api/profiles/{profile_id(app_client, 'one')}/export")
    assert r.status_code == 200 and 'filename="one.yaml"' in r.headers["content-disposition"]
    data = yaml.safe_load(r.text)
    assert data["profile"]["name"] == "one" and [x["reason"] for x in data["lessons"]] == ["hors sujet"]

    got = upload(app_client, "/api/profiles/import", r.content, "one.yaml").json()
    assert got["name"] == "one-2" and got["renamed"] and got["lessons"] == 1  # "one" is taken
    lessons = app_client.get(f"/api/profiles/{got['id']}/lessons").json()["lessons"]
    assert lessons[0]["kind"] == "reject" and lessons[0]["draft_id"] is None and lessons[0]["reason"] == "hors sujet"

    # a plain profile file, as in profiles/*.yaml
    plain = yaml.safe_dump({**data["profile"], "name": "plain"}).encode()
    assert upload(app_client, "/api/profiles/import", plain, "p.yaml").json()["name"] == "plain"
    # refused, nothing created
    before = len(app_client.get("/api/profiles").json())
    assert upload(app_client, "/api/profiles/import", b"name: [", "x.yaml").status_code == 422
    assert upload(app_client, "/api/profiles/import", yaml.safe_dump({**data, "format": 99}).encode(), "x.yaml").status_code == 422
    bad = yaml.safe_dump({**data, "lessons": [{"kind": "edit", "note_type": "Basic", "before": {}}]}).encode()
    assert upload(app_client, "/api/profiles/import", bad, "x.yaml").status_code == 422
    assert len(app_client.get("/api/profiles").json()) == before


# --- documents --------------------------------------------------------------------------------------------------------


def summary(client, doc):
    """What the user sees of a document, ids aside."""
    d = client.get(f"/api/documents/{doc}").json()
    drafts = client.get(f"/api/documents/{doc}/drafts").json()
    gen = client.get(f"/api/documents/{doc}/generation").json()
    chunks = client.get(f"/api/documents/{doc}/chunks").json()
    return {"status": d["status"], "pages": d["pages"], "chunks": [(c["idx"], c["text"]) for c in chunks],
            "cards": [(x["status"], x["fields"], x["importance"], x["source_excerpt"]) for x in drafts],
            "changes": gen["changes"], "jobs_done": gen["jobs_done"], "failed": gen["jobs_failed"]}


def test_a_document_round_trip_as_a_copy(app_client, cards, db):
    doc, drafts = cards
    act(app_client, drafts[0], "accept")
    act(app_client, drafts[1], "edit", fields={"Front": "Corrected question?", "Back": "answer"})
    act(app_client, drafts[2], "reject")
    db.execute("UPDATE card_drafts SET anki_state = 'synced', anki_note_id = 42 WHERE id = ?", (drafts[0]["id"],))
    db.execute("UPDATE documents SET prep_rules_json = ? WHERE id = ?",
               (json.dumps({"pages": {"1": "include"}, "zones": []}), doc))
    db.commit()
    before = summary(app_client, doc)

    r = app_client.get(f"/api/documents/{doc}/export")
    assert r.status_code == 200 and r.headers["content-disposition"].endswith(".cardfactory")
    z = zipfile.ZipFile(io.BytesIO(r.content))
    assert set(z.namelist()) == {"manifest.json", "data.json", "document.pdf", "layout.json"}
    assert json.loads(z.read("manifest.json"))["with_anki"] is False

    got = upload(app_client, "/api/documents/import", r.content, "x.cardfactory")
    assert got.status_code == 201, got.text
    got = got.json()
    assert got["copy"] and got["anki"] == "none" and got["title"].endswith("(copie)") and got["profile"] == "one"
    after = summary(app_client, got["id"])
    sent = [c for c in before["cards"] if c[0] == "accepted"]
    assert after == {**before, "status": after["status"]} and len(sent) == 1
    assert after["changes"] is None  # nothing to generate: the jobs came along
    copy = db.execute("SELECT * FROM documents WHERE id = ?", (got["id"],)).fetchone()
    assert copy["sha256"] != db.execute("SELECT sha256 FROM documents WHERE id = ?", (doc,)).fetchone()[0]
    assert json.loads(copy["prep_rules_json"])["pages"] == {"1": "include"}
    states = {r[0] for r in db.execute("SELECT d.anki_state FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                                       " WHERE c.document_id = ?", (got["id"],))}
    assert states == {"none"}  # shared: never sent from here
    assert app_client.get(f"/api/documents/{got['id']}/pages/1/image").status_code == 200  # its own PDF
    texts = app_client.get(f"/api/documents/{got['id']}/drafts").json()
    assert all(d["id"] > max(x["id"] for x in drafts) for d in texts)  # new ids: new Anki guids


def test_a_backup_keeps_the_link_to_anki(app_client, cards, db):
    doc, drafts = cards
    act(app_client, drafts[0], "accept")
    db.execute("UPDATE card_drafts SET anki_state = 'synced', anki_note_id = 42 WHERE id = ?", (drafts[0]["id"],))
    db.commit()
    backup = app_client.get(f"/api/documents/{doc}/export?anki=true").content
    instance = db.execute("SELECT value FROM app_meta WHERE key = 'instance_id'").fetchone()[0]  # kept by the export
    guid = f"cf-{instance}-{drafts[0]['id']}"

    # here, the original still holds those notes: the copy gives up the link
    got = upload(app_client, "/api/documents/import", backup, "b.cardfactory").json()
    assert got["anki"] == "dropped" and got["copy"]
    # the original gone (as on another instance): the notes are the imported cards'
    app_client.delete(f"/api/documents/{doc}")
    app_client.delete(f"/api/documents/{got['id']}")
    got = upload(app_client, "/api/documents/import", backup, "b.cardfactory").json()
    assert got["anki"] == "kept" and not got["copy"]
    row = db.execute("SELECT d.anki_guid, d.anki_state, d.anki_note_id FROM card_drafts d JOIN chunks c ON c.id = d.chunk_id"
                     " WHERE c.document_id = ? AND d.anki_state != 'none'", (got["id"],)).fetchone()
    assert tuple(row) == (guid, "synced", 42)


def test_broken_or_busy_files_are_refused(app_client, cards, db):
    doc, _ = cards
    good = app_client.get(f"/api/documents/{doc}/export").content
    count = db.execute("SELECT COUNT(*) FROM documents").fetchone()[0]

    def rezip(change):
        z, out = zipfile.ZipFile(io.BytesIO(good)), io.BytesIO()
        with zipfile.ZipFile(out, "w") as w:
            for name in z.namelist():
                data = change(name, z.read(name))
                if data is not None:
                    w.writestr(name, data)
        return out.getvalue()

    def data_with(fn):
        return rezip(lambda n, b: json.dumps(fn(json.loads(b))).encode() if n == "data.json" else b)

    for content in (b"not a zip", rezip(lambda n, b: b"%PDF-forged" if n == "document.pdf" else b),
                    rezip(lambda n, b: json.dumps({**json.loads(b), "format": 99}).encode() if n == "manifest.json" else b),
                    data_with(lambda d: {**d, "tables": {**d["tables"], "chunks": [{**d["tables"]["chunks"][0], "evil": 1}]}}),
                    data_with(lambda d: {**d, "tables": {**d["tables"], "card_drafts": [{**d["tables"]["card_drafts"][0], "status": "x"}]}}),
                    data_with(lambda d: {**d, "tables": {**d["tables"], "jobs": [{**d["tables"]["jobs"][0], "status": "pending"}]}})):
        r = upload(app_client, "/api/documents/import", content, "x.cardfactory")
        assert r.status_code in (413, 422), r.text
    assert db.execute("SELECT COUNT(*) FROM documents").fetchone()[0] == count  # nothing written
    files = app_client.app.state.settings.files_dir
    pdfs = sorted(files.glob("*.pdf"))
    assert list((files / ".incoming").glob("*")) == []  # no temporary file left
    # a PDF good but other than the one the manifest names: refused once copied, and the copy removed
    r = upload(app_client, "/api/documents/import",
               rezip(lambda n, b: b + b"\n%%EOF" if n == "document.pdf" else b), "x.cardfactory")
    assert r.status_code == 422 and list((files / ".incoming").glob("*")) == [] and sorted(files.glob("*.pdf")) == pdfs
    # a good one: the PDF moved to its place, nothing left behind
    assert upload(app_client, "/api/documents/import", good, "x.cardfactory").status_code == 201
    assert list((files / ".incoming").glob("*")) == []

    other = chunked_doc(app_client, sections=1, tag="B")
    app_client.post(f"/api/documents/{other}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert app_client.get(f"/api/documents/{other}/export").status_code == 409  # being generated


def test_an_export_is_always_importable(app_client, cards, monkeypatch):
    from app import transfer
    doc, _ = cards
    monkeypatch.setattr(transfer, "MAX_DATA_BYTES", 100)
    r = app_client.get(f"/api/documents/{doc}/export")
    assert r.status_code == 413 and "trop gros" in r.text
