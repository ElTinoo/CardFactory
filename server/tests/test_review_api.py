import json

import pytest

from tests.conftest import AUTH
from tests.test_generation_api import (  # noqa: F401  (fixture)
    app_client,
    chunked_doc,
    profile_id,
    run_worker,
    single_cards,
)


@pytest.fixture
def reviewed_doc(app_client):
    """A document in review with 3 cards per chunk (2 Basic, 1 Cloze)."""
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    run_worker(app_client, lambda stage: single_cards())
    data = app_client.get(f"/api/documents/{doc}/review").json()
    assert data["document"]["status"] == "in_review"
    return doc, data["drafts"]


def patch(client, draft_id, **body):
    return client.patch(f"/api/drafts/{draft_id}", json=body)


def status_of(client, doc):
    return client.get(f"/api/documents/{doc}").json()["status"]


def test_accept_reject_and_document_validated(app_client, reviewed_doc):
    doc, drafts = reviewed_doc
    first, *rest = drafts
    r = patch(app_client, first["id"], action="accept")
    assert r.status_code == 200 and r.json()["status"] == "accepted" and r.json()["reviewed_at"]
    for d in rest:
        assert patch(app_client, d["id"], action="reject").json()["status"] == "rejected"
    assert status_of(app_client, doc) == "validated"

    # reconsidering a card puts the document back in review
    r = patch(app_client, first["id"], action="reset")
    assert (r.json()["status"], r.json()["reviewed_at"]) == ("to_review", None)
    assert status_of(app_client, doc) == "in_review"


def test_edit_keeps_the_original(app_client, reviewed_doc, db):
    _, drafts = reviewed_doc
    basic = next(d for d in drafts if d["note_type"] == "Basic")
    r = patch(app_client, basic["id"], action="edit", fields={"Front": "Better question? (2)", "Back": "- a\n- b"},
              tags="test  extra")
    assert r.status_code == 200, r.text
    out = r.json()
    assert out["status"] == "edited"
    assert out["fields"]["Back"] == "- a\n- b"
    assert out["original_fields"] == basic["fields"]
    assert out["tags"] == "test extra"
    # a second edit keeps the very first version as original
    out = patch(app_client, basic["id"], action="edit", fields={"Back": "- a\n- b\n- c"}).json()
    assert out["original_fields"] == basic["fields"]
    row = db.execute("SELECT original_fields_json FROM card_drafts WHERE id = ?", (basic["id"],)).fetchone()
    assert json.loads(row[0]) == basic["fields"]


@pytest.mark.parametrize(
    "note_type,fields,reason",
    [
        ("Basic", {"Front": ""}, "premier champ vide"),
        ("Basic", {"Back": ""}, "réponse vide"),
        ("Basic", {"Front": "Hidden {{c1::x}}?"}, "syntaxe cloze"),
        ("Cloze", {"Text": "No deletion any more."}, "cloze sans trou"),
    ],
)
def test_invalid_edits_are_refused(app_client, reviewed_doc, note_type, fields, reason):
    _, drafts = reviewed_doc
    draft = next(d for d in drafts if d["note_type"] == note_type)
    r = patch(app_client, draft["id"], action="edit", fields=fields)
    assert r.status_code == 422 and reason in r.json()["detail"]
    assert app_client.get(f"/api/drafts/{draft['id']}").json()["status"] == "to_review"


def test_edit_refuses_unknown_fields(app_client, reviewed_doc):
    _, drafts = reviewed_doc
    r = patch(app_client, drafts[0]["id"], action="edit", fields={"Nope": "x"})
    assert r.status_code == 422 and "inconnu" in r.json()["detail"]
    assert patch(app_client, drafts[0]["id"], action="edit").status_code == 422


def test_card_already_in_anki_is_frozen(app_client, reviewed_doc, db):
    _, drafts = reviewed_doc
    db.execute("UPDATE card_drafts SET anki_state = 'added_local' WHERE id = ?", (drafts[0]["id"],))
    assert patch(app_client, drafts[0]["id"], action="reject").status_code == 409


def test_bulk(app_client, reviewed_doc):
    doc, drafts = reviewed_doc
    ids = [d["id"] for d in drafts]
    r = app_client.post("/api/drafts/bulk", json={"ids": ids + [99999], "action": "accept"})
    assert r.json()["updated"] == len(ids)
    assert status_of(app_client, doc) == "validated"
    assert app_client.post("/api/drafts/bulk", json={"ids": ids, "action": "edit"}).status_code == 422


def test_review_listing_and_draft_detail(app_client, reviewed_doc):
    doc, drafts = reviewed_doc
    patch(app_client, drafts[0]["id"], action="reject")
    data = app_client.get(f"/api/documents/{doc}/review?status=to_review").json()
    assert len(data["drafts"]) == len(drafts) - 1
    assert data["counts"] == {"to_review": len(drafts) - 1, "rejected": 1}
    detail = app_client.get(f"/api/drafts/{drafts[1]['id']}").json()
    assert "Carrier landings" in detail["chunk_text"] and detail["pages"][0] == 1
    assert app_client.get("/api/drafts/99999").status_code == 404
    assert patch(app_client, 99999, action="accept").status_code == 404


def test_overview(app_client, reviewed_doc, clock):
    app_client.post("/api/worker/heartbeat", json={"worker_id": "gpu-box", "gpu_free": True}, headers=AUTH)
    clock.advance(3 * 3600)
    o = app_client.get("/api/overview").json()
    assert o["worker"]["id"] == "gpu-box" and o["worker"]["seconds_ago"] == 3 * 3600
    assert o["cards_to_review"] == len(reviewed_doc[1])
    assert o["documents"] == {"in_review": 1}
    assert o["anki"]["configured"] is False
    from app.main import APP_VERSION
    assert o["version"] == APP_VERSION


def test_overview_names_the_revision(app_client, monkeypatch):
    monkeypatch.setenv("CARDFACTORY_REVISION", "abc1234")
    assert app_client.get("/api/overview").json()["revision"] == "abc1234"


def test_failed_generation_is_not_validated(app_client):
    from tests.gen_helpers import raw

    doc = chunked_doc(app_client, sections=1, tag="F")
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    run_worker(app_client, lambda stage: raw("not json"))
    assert status_of(app_client, doc) == "in_review"  # failed chunks need a retry, not a validation
