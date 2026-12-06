"""Lessons: the corrections and rejections the user chose to show to the model, for one profile."""

import pytest

from tests.test_generation_api import app_client, chunked_doc, profile_id, run_worker, single_cards  # noqa: F401


@pytest.fixture
def cards(app_client):
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    run_worker(app_client, lambda stage: single_cards())
    return doc, app_client.get(f"/api/documents/{doc}/review").json()["drafts"]


def act(client, draft, action, **kw):
    r = client.patch(f"/api/drafts/{draft['id']}", json={"action": action, **kw})
    assert r.status_code == 200, r.text
    return r.json()


def lessons_of(client, name="one"):
    return client.get(f"/api/profiles/{profile_id(client, name)}/lessons").json()["lessons"]


def test_a_correction_becomes_a_lesson(app_client, cards):
    _, (first, second, *_) = cards
    assert app_client.post(f"/api/drafts/{first['id']}/lesson", json={}).status_code == 422  # not reviewed yet
    act(app_client, first, "edit", fields={"Front": "Question 0, shorter?"})
    r = app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "  trop   longue "})
    assert r.status_code == 200, r.text
    lesson = r.json()
    assert (lesson["kind"], lesson["reason"], lesson["active"]) == ("edit", "trop longue", True)
    assert lesson["before"]["Front"] == "Question 0?" and lesson["after"]["Front"] == "Question 0, shorter?"
    assert app_client.get(f"/api/drafts/{first['id']}").json()["lesson"] == {"id": lesson["id"], "reason": "trop longue"}

    act(app_client, second, "reject")
    rejected = app_client.post(f"/api/drafts/{second['id']}/lesson", json={"reason": "hors sujet"}).json()
    assert rejected["kind"] == "reject" and rejected["after"] is None
    got = lessons_of(app_client)
    assert [x["id"] for x in got] == [rejected["id"], lesson["id"]]  # the most recent first
    assert lessons_of(app_client, "two") == []

    # the lesson follows the card: edited again, then back to review
    act(app_client, first, "edit", fields={"Front": "Q0?"})
    assert next(x for x in lessons_of(app_client) if x["id"] == lesson["id"])["after"]["Front"] == "Q0?"
    act(app_client, first, "reset")
    assert app_client.get(f"/api/drafts/{first['id']}").json()["lesson"] is None
    assert [x["id"] for x in lessons_of(app_client)] == [rejected["id"]]


def test_switch_off_change_and_delete(app_client, cards):
    _, (first, *_) = cards
    act(app_client, first, "reject")
    lesson = app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "fausse"}).json()
    assert app_client.patch(f"/api/lessons/{lesson['id']}", json={"active": False}).json()["active"] is False
    assert app_client.patch(f"/api/lessons/{lesson['id']}", json={"reason": "doublon"}).json()["reason"] == "doublon"
    assert app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "fausse"}).json()["active"] is True  # again
    assert app_client.delete(f"/api/lessons/{lesson['id']}").status_code == 204
    assert app_client.delete(f"/api/lessons/{lesson['id']}").status_code == 404
    assert lessons_of(app_client) == []
    act(app_client, first, "reject")
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={})
    assert app_client.delete(f"/api/drafts/{first['id']}/lesson").status_code == 204
    assert lessons_of(app_client) == []
    assert app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "x" * 301}).status_code == 422
    assert app_client.get("/api/profiles/999/lessons").status_code == 404


def test_a_lesson_outlives_its_card(app_client, cards, db):
    doc, (first, *_) = cards
    act(app_client, first, "reject")
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "hors sujet"})
    assert app_client.delete(f"/api/documents/{doc}").status_code == 204
    (lesson,) = lessons_of(app_client)
    assert lesson["draft_id"] is None and lesson["before"]["Front"] == "Question 0?"
