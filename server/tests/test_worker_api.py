import json

import pytest
from fastapi.testclient import TestClient

from app import queue
from app.config import Settings
from app.llm.request import LLMRequest
from app.main import create_app
from tests.conftest import AUTH

MODEL = "qwen3.8:latest"
REQUEST = LLMRequest(
    messages=[{"role": "user", "content": "x"}],
    output_schema={"type": "object"},
    num_ctx=32768,
    temperature=0.3,
)


def add_job(db, clock, model=MODEL, kind="generate"):
    return queue.enqueue(db, kind, model, REQUEST, clock())


def post_lease(client, max_jobs=1, kinds="generate,ocr", models=(MODEL,)):
    r = client.post(
        f"/api/worker/lease?max={max_jobs}&kinds={kinds}",
        json={"worker_id": "gpu-box", "models": list(models)},
        headers=AUTH,
    )
    assert r.status_code == 200, r.text
    return r.json()["jobs"]


# --- authentication --------------------------------------------------------

ENDPOINTS = [
    ("/api/worker/heartbeat", {"worker_id": "gpu-box"}),
    ("/api/worker/lease", {"worker_id": "gpu-box"}),
    ("/api/worker/jobs/1/result", {}),
    ("/api/worker/jobs/1/fail", {"error": "x"}),
]


@pytest.mark.parametrize("path,body", ENDPOINTS)
@pytest.mark.parametrize(
    "headers",
    [{}, {"Authorization": "Bearer wrong"}, {"Authorization": "test-token"}, {"Authorization": "Basic test-token"}],
)
def test_requires_valid_token(client, path, body, headers):
    r = client.post(path, json=body, headers=headers)
    assert r.status_code == 401
    assert r.headers["www-authenticate"] == "Bearer"


@pytest.mark.parametrize("token", [None, ""])
def test_disabled_without_configured_token(settings, token):
    settings = Settings(**{**settings.model_dump(), "worker_token": token})
    with TestClient(create_app(settings)) as c:
        r = c.post("/api/worker/heartbeat", json={"worker_id": "gpu-box"}, headers=AUTH)
    assert r.status_code == 503


def test_health_needs_no_token(client):
    assert client.get("/health").status_code == 200


# --- heartbeat -------------------------------------------------------------


def test_heartbeat_upserts_worker_status(client, db, clock):
    body = {"worker_id": "gpu-box", "version": "0.1", "gpu_free": True, "models": [MODEL]}
    assert client.post("/api/worker/heartbeat", json=body, headers=AUTH).json() == {"ok": True, "config": {}}
    clock.advance(30)
    body.update(gpu_free=False, models=[])
    client.post("/api/worker/heartbeat", json=body, headers=AUTH)
    rows = db.execute("SELECT * FROM worker_status").fetchall()
    assert len(rows) == 1
    assert (rows[0]["last_seen"], rows[0]["gpu_free"], json.loads(rows[0]["models_json"])) == (clock(), 0, [])


# --- lease / result / fail -------------------------------------------------


def test_lease_returns_full_request(client, db, clock):
    j = add_job(db, clock)
    [leased] = post_lease(client)
    assert leased == {
        "id": j,
        "kind": "generate",
        "model": MODEL,
        "attempt": 1,
        "lease_until": clock() + 600,
        "request": {
            "method": "POST",
            "path": "/api/chat",
            "body": {
                "model": MODEL,
                "messages": [{"role": "user", "content": "x"}],
                "stream": False,
                "think": False,
                "options": {"num_ctx": 32768, "temperature": 0.3},
                "format": {"type": "object"},
            },
        },
    }


def test_lease_query_params(client, db, clock):
    ids = [add_job(db, clock) for _ in range(3)]
    add_job(db, clock, kind="ocr", model=MODEL)
    assert [j["id"] for j in post_lease(client, max_jobs=10, kinds="generate")] == ids


def test_lease_rejects_unknown_kind(client):
    r = client.post("/api/worker/lease?kinds=generate,dance", json={"worker_id": "gpu-box"}, headers=AUTH)
    assert r.status_code == 422


def test_lease_without_models_accepts_any(client, db, clock):
    j = add_job(db, clock, model="other:1")
    r = client.post("/api/worker/lease", json={"worker_id": "gpu-box"}, headers=AUTH)
    assert [x["id"] for x in r.json()["jobs"]] == [j]


def test_full_cycle_and_late_result(client, db, clock):
    j = add_job(db, clock)
    post_lease(client)
    r = client.post(f"/api/worker/jobs/{j}/result", json={"message": {"content": "{}"}}, headers=AUTH)
    assert r.json() == {"accepted": True, "status": "done"}
    r = client.post(f"/api/worker/jobs/{j}/result", json={"message": {"content": "late"}}, headers=AUTH)
    assert r.json() == {"accepted": False, "status": "done"}
    assert json.loads(db.execute("SELECT result_json FROM jobs").fetchone()[0]) == {"message": {"content": "{}"}}


def test_lease_expiry_over_http(client, db, clock):
    j = add_job(db, clock)
    post_lease(client)
    clock.advance(11 * 60)
    [again] = post_lease(client)
    assert (again["id"], again["attempt"]) == (j, 2)


def test_fail_then_failed_after_three_attempts(client, db, clock):
    j = add_job(db, clock)
    statuses = []
    for _ in range(3):
        post_lease(client)
        r = client.post(f"/api/worker/jobs/{j}/fail", json={"error": "ollama down"}, headers=AUTH)
        statuses.append(r.json()["status"])
    assert statuses == ["pending", "pending", "failed"]
    assert post_lease(client) == []


def test_unknown_job_is_404(client):
    assert client.post("/api/worker/jobs/999/result", json={}, headers=AUTH).status_code == 404
    assert client.post("/api/worker/jobs/999/fail", json={"error": "x"}, headers=AUTH).status_code == 404


def test_heartbeat_stores_the_gpu_state_shown_in_the_overview(client):
    body = {"worker_id": "gpu-box", "gpu_free": False, "gpu_vendor": "nvidia", "gpu_card": "0",
            "gpu_reason": "GPU utilisé par : steam"}
    assert client.post("/api/worker/heartbeat", json=body, headers=AUTH).json()["ok"] is True
    from tests.conftest import PASSWORD
    client.post("/api/auth/login", json={"password": PASSWORD})
    w = client.get("/api/overview").json()["worker"]
    assert (w["gpu_vendor"], w["gpu_card"], w["gpu_reason"]) == ("nvidia", "0", "GPU utilisé par : steam")


def test_heartbeat_without_gpu_details_still_works(client):
    """An older worker sends no GPU details."""
    assert client.post("/api/worker/heartbeat", json={"worker_id": "old"}, headers=AUTH).json()["ok"] is True


def test_heartbeat_answers_the_worker_settings_and_stores_its_pins(client):
    from tests.conftest import PASSWORD
    client.post("/api/auth/login", json={"password": PASSWORD})
    client.put("/api/settings", json={"worker_gpu_check": "nvidia", "worker_poll_interval": 15})
    config = {"pinned": ["gpu_card"], "effective": {"gpu_check": "nvidia", "gpu_card": "1", "poll_interval": 15.0}}
    r = client.post("/api/worker/heartbeat", json={"worker_id": "gpu-box", "config": config}, headers=AUTH)
    assert r.json()["config"] == {"gpu_check": "nvidia", "poll_interval": 15}
    page = client.get("/api/settings").json()["worker"]
    assert (page["id"], page["pinned"], page["effective"]["gpu_card"]) == ("gpu-box", ["gpu_card"], "1")


def test_heartbeat_config_is_bounded(client):
    big = {"pinned": [], "effective": {"x": "y" * 5000}}
    assert client.post("/api/worker/heartbeat", json={"worker_id": "w", "config": big}, headers=AUTH).status_code == 422


def test_activity_while_a_job_runs(client, db, clock):
    from tests.conftest import PASSWORD
    client.post("/api/auth/login", json={"password": PASSWORD})
    client.post("/api/worker/heartbeat", json={"worker_id": "gpu-box", "gpu_free": True}, headers=AUTH)
    job = add_job(db, clock, kind="ocr")
    db.execute("UPDATE jobs SET page_no = 12 WHERE id = ?", (job,))
    post_lease(client)
    activity = lambda phase: client.post("/api/worker/activity", headers=AUTH,  # noqa: E731
                                         json={"worker_id": "gpu-box", "job_id": job, "phase": phase})
    assert activity("loading").json() == {"ok": True}
    clock.advance(200)  # a long load: the worker is still there
    activity("loading")
    w = client.get("/api/overview").json()["worker"]
    assert w["seconds_ago"] == 0
    assert w["activity"] == {"phase": "loading", "kind": "ocr", "document": None, "page": 12, "seconds": 200}
    clock.advance(5)
    activity("running")
    assert client.get("/api/overview").json()["worker"]["activity"]["phase"] == "running"
    clock.advance(31)
    assert client.get("/api/overview").json()["worker"]["activity"] is None  # no news: no longer said
    activity("running")
    client.post("/api/worker/heartbeat", json={"worker_id": "gpu-box", "gpu_free": True}, headers=AUTH)
    assert client.get("/api/overview").json()["worker"]["activity"] is None  # back between two jobs
    assert activity("thinking").status_code == 422
