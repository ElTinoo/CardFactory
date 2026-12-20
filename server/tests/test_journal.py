"""The journal of the tasks (app/journal.py): what happened to each job, attempt by attempt."""

import json

from app import journal, queue
from app.maintenance import Maintenance
from tests.conftest import AUTH, PASSWORD
from tests.gen_helpers import raw
from tests.test_generation_api import (  # noqa: F401  (fixture)
    app_client, cards_for_facts, chunked_doc, facts_answer, profile_id)
from tests.test_progress import answer, lease_one
from tests.test_reading import scanned


def read(client, **params):
    return client.get("/api/journal", params=params).json()


def send(client, job, body):
    return client.post(f"/api/worker/jobs/{job['id']}/result", json=body, headers=AUTH).json()["status"]


def test_every_attempt_is_kept_with_its_reason(app_client, clock):  # noqa: F811
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    before = read(app_client, document_id=doc)
    assert before["jobs"] == [] and before["waiting"] >= 1 and len(before["waiting_models"]) == 1
    job = lease_one(app_client)
    for phase in ("loading", "loading", "running", "running"):
        app_client.post("/api/worker/activity", json={"worker_id": "fake", "job_id": job["id"], "phase": phase}, headers=AUTH)
        clock.advance(10)
    assert send(app_client, job, raw(facts_answer()["message"]["content"], done_reason="length")) == "pending"
    again = lease_one(app_client)
    assert again["id"] == job["id"]
    clock.advance(21)
    answer(app_client, again)

    done = read(app_client, document_id=doc)["jobs"][0]
    assert [(e["attempt"], e["event"]) for e in done["events"]] == [
        (1, "leased"), (1, "loading"), (1, "running"), (1, "answer"), (1, "retry"), (2, "leased"), (2, "answer"), (2, "done")]
    first, second = (e for e in done["events"] if e["event"] == "answer")
    assert first["seconds"] == 40 and first["tokens_out"] == 100 and first["tokens_in"] == 500 and first["done_reason"] == "length"
    assert second["seconds"] == 21
    assert "tronquée" in done["events"][4]["detail"] and "fait" in done["events"][-1]["detail"]
    assert done["what"] == "facts" and done["status"] == "done" and done["attempts"] == 2
    assert [j["id"] for j in read(app_client, problems=True)["jobs"]] == [job["id"]]


def test_the_place_counts_passages_not_requests(app_client):  # noqa: F811
    doc = chunked_doc(app_client, sections=3)
    chunks = len(app_client.get(f"/api/documents/{doc}/chunks").json())
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    while job := lease_one(app_client):
        answer(app_client, job)
    jobs = read(app_client, document_id=doc)["jobs"]
    assert len(jobs) == 2 * chunks and {j["total"] for j in jobs} == {chunks}
    for n in range(1, chunks + 1):
        assert sorted(j["what"] for j in jobs if j["n"] == n) == ["cards", "facts"]


def test_no_text_of_the_documents_unless_asked(app_client):  # noqa: F811
    doc = chunked_doc(app_client, sections=1, tag="SECRET")
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    job = lease_one(app_client)
    send(app_client, job, raw("not json, REPONSE"))
    plain = read(app_client)
    assert "excerpt" not in plain["jobs"][0] and "REPONSE" not in json.dumps(plain)
    excerpt = read(app_client, excerpts=True)["jobs"][0]["excerpt"]
    assert excerpt and len(excerpt) <= journal.EXCERPT_CHARS + 1 and "<mark>" not in excerpt and not excerpt.startswith("#")
    assert app_client.get(f"/api/journal/{job['id']}/answer").json() == {"answer": "not json, REPONSE"}
    assert app_client.get("/api/journal/9999/answer").status_code == 404


def test_a_page_read_by_the_model(app_client, db):  # noqa: F811
    doc = scanned(app_client, 2)
    other = scanned(app_client, 1)
    app_client.post(f"/api/documents/{doc}/reading", json={"pages": [1, 2]})
    job = lease_one(app_client)
    assert read(app_client, excerpts=True, document_id=doc)["jobs"][0]["excerpt"] is None  # nothing read yet
    send(app_client, job, raw({"blocks": [{"type": "heading", "level": 1, "text": "Titre"}, {"type": "paragraph", "level": 0, "text": "Le texte."}]}))
    shown = read(app_client, excerpts=True, document_id=doc)
    assert shown["jobs"][0]["excerpt"] == "Titre Le texte." and shown["jobs"][0]["pages"] == [1, 1]
    assert (shown["jobs"][0]["n"], shown["jobs"][0]["total"], shown["waiting"]) == (1, 2, 1)
    assert read(app_client, document_id=other)["jobs"] == []


def test_a_lease_expired_a_failure_and_a_stop(app_client, clock, settings):  # noqa: F811
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    lease_one(app_client)
    clock.advance(settings.lease_seconds + 1)
    job = lease_one(app_client)
    app_client.post(f"/api/worker/jobs/{job['id']}/fail", json={"error": "moteur : 500"}, headers=AUTH)
    batch = app_client.get("/api/overview").json()["queue"]["batches"][0]["batch"]
    app_client.post(f"/api/queue/{batch}/stop")
    events = read(app_client)["jobs"][0]["events"]
    assert [(e["event"], e["detail"]) for e in events if e["event"] != "leased"] == [
        ("retry", queue.LEASE_EXPIRED), ("retry", "moteur : 500"), ("stopped", "arrêté à votre demande")]


def test_kept_thirty_days_and_gone_with_the_document(app_client, db, clock, settings):  # noqa: F811
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    while job := lease_one(app_client):
        answer(app_client, job)
    count = lambda: db.execute("SELECT COUNT(*) FROM job_events").fetchone()[0]  # noqa: E731
    assert count()
    Maintenance(settings, clock).run_once()
    assert count()
    clock.advance(journal.KEEP_DAYS * 86400 + 1)
    Maintenance(settings, clock).run_once()
    assert count() == 0
    app_client.post("/api/auth/login", json={"password": PASSWORD})  # the session expired meanwhile
    assert read(app_client)["jobs"][0]["events"] == []  # the task still shows, with its end
    assert app_client.delete(f"/api/documents/{doc}").status_code == 204
    assert read(app_client)["jobs"] == []


def test_the_journal_needs_a_session(app_client):  # noqa: F811
    app_client.cookies.clear()
    assert app_client.get("/api/journal").status_code == 401
    assert app_client.get("/api/journal/1/answer").status_code == 401
