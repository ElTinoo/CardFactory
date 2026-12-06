"""Lessons: the corrections and rejections the user chose to show to the model, for one profile."""

import json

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


# --- in the prompt -------------------------------------------------------------------------------

from tests.conftest import AUTH  # noqa: E402


def leased(client):
    return client.post("/api/worker/lease?max=20", json={"worker_id": "fake"}, headers=AUTH).json()["jobs"]


def system_of(job):
    return job["request"]["body"]["messages"][0]["content"]


def test_the_next_generations_see_the_lessons(app_client, cards, db):
    _, (first, second, third) = cards
    act(app_client, first, "edit", fields={"Front": "Q0, better?"})
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "trop longue"})
    act(app_client, second, "reject")
    app_client.post(f"/api/drafts/{second['id']}/lesson", json={"reason": "hors sujet"})
    act(app_client, third, "reject")
    off = app_client.post(f"/api/drafts/{third['id']}/lesson", json={"reason": "OFF-LESSON"}).json()
    app_client.patch(f"/api/lessons/{off['id']}", json={"active": False})

    doc = chunked_doc(app_client, sections=1, tag="N")
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    (job,) = leased(app_client)
    system = system_of(job)
    assert "Lessons from this learner's review" in system
    assert '- Corrected (Basic): {"Front": "Question 0?", "Back": "answer"} → {"Front": "Q0, better?", "Back": "answer"}. Why: trop longue.' in system
    assert '- Rejected (Basic): {"Front": "Question 1?", "Back": "answer"}. Why: hors sujet.' in system
    assert "OFF-LESSON" not in system  # switched off
    assert system.index("Corrected") < system.index("Rejected") < system.index("Answer with the JSON")  # oldest first, before the end
    ctx = json.loads(db.execute("SELECT context_json FROM jobs WHERE id = ?", (job["id"],)).fetchone()[0])
    assert [x["kind"] for x in ctx["lessons"]] == ["edit", "reject"]

    # another profile: its own lessons only, none here
    doc2 = chunked_doc(app_client, sections=1, tag="M")
    app_client.post(f"/api/documents/{doc2}/generate", json={"profile_id": profile_id(app_client, "two")})
    (facts,) = leased(app_client)
    assert "Lessons" not in system_of(facts)


def test_the_selection_of_facts_sees_the_rejections_only(app_client, db):
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    from tests.test_generation_api import facts_answer, run_worker, stage_of  # noqa: F401
    run_worker(app_client, lambda stage: facts_answer() if stage == "facts" else
               __import__("tests.gen_helpers", fromlist=["raw"]).raw({"cards": [
                   {"fact": 1, "note_type": "Basic", "Front": "Kept?", "Back": "yes"},
                   {"fact": 2, "note_type": "Basic", "Front": "Edited?", "Back": "yes"}]}))
    d = {x["fields"]["Front"]: x for x in app_client.get(f"/api/documents/{doc}/review").json()["drafts"]}
    act(app_client, d["Kept?"], "reject")
    app_client.post(f"/api/drafts/{d['Kept?']['id']}/lesson", json={"reason": "trop évidente"})
    act(app_client, d["Edited?"], "edit", fields={"Front": "Edited, better?"})
    app_client.post(f"/api/drafts/{d['Edited?']['id']}/lesson", json={})

    doc2 = chunked_doc(app_client, sections=1, tag="Z")
    app_client.post(f"/api/documents/{doc2}/generate", json={"profile_id": profile_id(app_client, "two")})
    (facts,) = leased(app_client)
    system = system_of(facts)
    assert "Rejected (Basic)" in system and "trop évidente" in system and "Corrected" not in system.split("Lessons")[1]
    app_client.post(f"/api/worker/jobs/{facts['id']}/result", json=facts_answer(), headers=AUTH)
    (cards_job,) = leased(app_client)
    assert "Corrected (Basic)" in system_of(cards_job) and "Rejected (Basic)" in system_of(cards_job)


def test_only_the_most_recent_lessons(app_client, db, clock):
    from app import lessons
    pid = profile_id(app_client, "one")
    for i in range(lessons.MAX_SHOWN + 3):
        db.execute("INSERT INTO lessons (profile_id, kind, note_type, before_json, reason, created_at)"
                   " VALUES (?, 'reject', 'Basic', ?, ?, ?)", (pid, json.dumps({"Front": f"Old {i}?" , "Back": "x" * 500}), f"r{i}", i))
    shown = lessons.for_prompt(db, pid)
    assert [x["reason"] for x in shown] == [f"r{i}" for i in range(3, lessons.MAX_SHOWN + 3)]  # oldest of them first
    assert len(shown[0]["before"]["Back"]) == lessons.LESSON_FIELD_CHARS + 1  # cut, with "…"


# --- in the Laboratory ---------------------------------------------------------------------------


def test_a_trial_with_and_without_the_lessons(app_client, cards):
    doc, (first, *_) = cards
    act(app_client, first, "reject")
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "LAB-REASON"})
    pid = profile_id(app_client, "one")
    assert next(p for p in app_client.get("/api/profiles").json() if p["id"] == pid)["lessons"] == 1
    s = app_client.post("/api/lab/sets", json={"name": "S", "mode": "random", "size": 1, "document_ids": [doc]}).json()
    t = app_client.post("/api/lab/trials", json={"name": "Leçons", "test_set_id": s["id"], "variants": [
        {"kind": "profile", "id": pid}, {"kind": "profile", "id": pid, "lessons": False}]}).json()
    jobs = leased(app_client)
    with_lessons = [j for j in jobs if "LAB-REASON" in system_of(j)]
    assert len(jobs) == 2 and len(with_lessons) == 1  # one variant sees them, the other not
    r = app_client.post(f"/api/lab/trials/{t['id']}/reveal")
    assert r.status_code == 200, r.text
    labels = [v["label"] for v in app_client.get(f"/api/lab/trials/{t['id']}").json()["variants"]]
    assert labels == ["Profil one, avec 1 leçon(s)", "Profil one, sans ses leçons"]


def test_a_duplicated_profile_keeps_the_lessons(app_client, cards):
    _, (first, second, _) = cards
    act(app_client, first, "reject")
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "hors sujet"})
    act(app_client, second, "reject")
    lesson = app_client.post(f"/api/drafts/{second['id']}/lesson", json={"reason": "fausse"}).json()
    app_client.patch(f"/api/lessons/{lesson['id']}", json={"active": False})
    copy = app_client.post(f"/api/profiles/{profile_id(app_client, 'one')}/duplicate").json()
    got = app_client.get(f"/api/profiles/{copy['id']}/lessons").json()["lessons"]
    assert sorted((x["reason"], x["active"], x["draft_id"]) for x in got) == [("fausse", False, None), ("hors sujet", True, None)]
    # each its own: the original's lessons do not move
    app_client.delete(f"/api/lessons/{got[0]['id']}")
    assert len(lessons_of(app_client)) == 2


def test_a_laboratory_draft_has_its_profile_s_lessons(app_client, cards):
    doc, (first, *_) = cards
    act(app_client, first, "reject")
    app_client.post(f"/api/drafts/{first['id']}/lesson", json={"reason": "LAB-DRAFT"})
    draft = app_client.post("/api/lab/drafts", json={"profile_id": profile_id(app_client, "one")}).json()
    assert next(d for d in app_client.get("/api/lab/drafts").json() if d["id"] == draft["id"])["lessons"] == 1
    s = app_client.post("/api/lab/sets", json={"name": "S", "mode": "random", "size": 1, "document_ids": [doc]}).json()
    t = app_client.post("/api/lab/trials", json={"name": "Brouillon", "test_set_id": s["id"], "variants": [
        {"kind": "draft", "id": draft["id"]}, {"kind": "draft", "id": draft["id"], "lessons": False}]}).json()
    jobs = leased(app_client)
    assert len(jobs) == 2 and sum("LAB-DRAFT" in system_of(j) for j in jobs) == 1
    app_client.post(f"/api/lab/trials/{t['id']}/reveal")
    labels = [v["label"] for v in app_client.get(f"/api/lab/trials/{t['id']}").json()["variants"]]
    assert labels[0].endswith(", avec 1 leçon(s)") and labels[1].endswith(", sans les leçons")
