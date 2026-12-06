"""The queue as the user sees it: launches as blocks, their progress and the time left (app/progress.py)."""

from app import progress
from tests.conftest import AUTH
from tests.test_generation_api import (  # noqa: F401  (fixture)
    app_client, cards_for_facts, chunked_doc, facts_answer, profile_id, single_cards, stage_of)

ANSWERS = {"facts": facts_answer(), "cards": cards_for_facts()}


def lease_one(client):
    jobs = client.post("/api/worker/lease?max=1", json={"worker_id": "fake"}, headers=AUTH).json()["jobs"]
    return jobs[0] if jobs else None


def answer(client, job):
    assert client.post(f"/api/worker/jobs/{job['id']}/result", json=ANSWERS[stage_of(job)], headers=AUTH).status_code == 200


def queue_of(client):
    return client.get("/api/overview").json()["queue"]


def test_a_document_is_processed_as_a_block(app_client, clock, monkeypatch):
    monkeypatch.setattr(progress, "MIN_SAMPLES", 1)  # the test documents have few chunks
    two = profile_id(app_client, "two")
    a, b = chunked_doc(app_client, sections=2, tag="A"), chunked_doc(app_client, sections=2, tag="B")
    app_client.post(f"/api/documents/{a}/generate", json={"profile_id": two})
    app_client.post(f"/api/documents/{b}/generate", json={"profile_id": two})
    q = queue_of(app_client)
    assert [x["document_id"] for x in q["batches"]] == [a, b] and q["batches"][0]["what"] == "cards"
    chunks_a = len(app_client.get(f"/api/documents/{a}/chunks").json())
    assert q["batches"][0]["total"] == 2 * chunks_a and q["batches"][0]["done"] == 0  # facts, then their cards
    assert q["remaining_seconds"] is None  # nothing measured yet

    order = []
    while job := lease_one(app_client):
        order.append((stage_of(job), job["id"]))
        clock.advance(60 if stage_of(job) == "facts" else 20)
        answer(app_client, job)
        if len(order) == 2 * chunks_a:  # every job of A, its cards stage included, before any of B
            assert app_client.get(f"/api/documents/{a}/generation").json()["status"] == "in_review"
            q = queue_of(app_client)
            assert [x["document_id"] for x in q["batches"]] == [b]
            # measured: 60 s per facts stage, 20 s per cards stage; B's facts each bring a cards stage
            assert q["remaining_seconds"] == q["batches"][0]["remaining_seconds"] == chunks_a * (60 + 20)
    assert queue_of(app_client) == {"batches": [], "remaining_seconds": 0}


def test_the_running_job_counts_what_it_has_left(app_client, clock, monkeypatch):
    monkeypatch.setattr(progress, "MIN_SAMPLES", 1)
    doc = chunked_doc(app_client, sections=8)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    job = lease_one(app_client)
    clock.advance(100)
    app_client.post(f"/api/worker/jobs/{job['id']}/result", json=single_cards(), headers=AUTH)
    q = queue_of(app_client)["batches"][0]
    left = q["total"] - q["done"]
    assert q["done"] == 1 and left >= 1 and q["remaining_seconds"] == left * 100
    job = lease_one(app_client)
    clock.advance(30)
    # the worker starts on it now (a job leased with others waits its turn on the worker)
    app_client.post("/api/worker/activity", json={"worker_id": "fake", "job_id": job["id"], "phase": "running"}, headers=AUTH)
    clock.advance(40)
    q = queue_of(app_client)["batches"][0]
    assert q["running"] and q["remaining_seconds"] == left * 100 - 40


def test_stop_a_generation_then_resume_it(app_client):
    doc = chunked_doc(app_client, sections=8)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    running = lease_one(app_client)
    batch = queue_of(app_client)["batches"][0]["batch"]
    r = app_client.post(f"/api/queue/{batch}/stop")
    assert r.status_code == 200 and r.json()["stopped"] >= 2
    assert queue_of(app_client)["batches"] == []
    gen = app_client.get(f"/api/documents/{doc}/generation").json()
    assert gen["status"] == "in_review" and gen["jobs_failed"] == r.json()["stopped"]
    # the answer of the job the worker was on is not kept
    assert app_client.post(f"/api/worker/jobs/{running['id']}/result", json=ANSWERS["facts"], headers=AUTH).json()["status"] == "failed"
    assert app_client.post(f"/api/queue/{batch}/stop").status_code == 404
    assert app_client.post(f"/api/documents/{doc}/retry-failed").json()["jobs"] == r.json()["stopped"]  # resumed


def test_stop_a_reading(app_client):
    from tests.test_reading import scanned

    doc = scanned(app_client, 3)
    app_client.post(f"/api/documents/{doc}/reading", json={})
    lease_one(app_client)
    b = queue_of(app_client)["batches"][0]
    assert b["what"] == "reading" and b["total"] == 3 and b["running"]
    assert app_client.post(f"/api/queue/{b['batch']}/stop").json() == {"stopped": 3}
    pages = app_client.get(f"/api/documents/{doc}/reading").json()["pages"]
    assert all(p["job"] is None for p in pages.values())  # to read again
