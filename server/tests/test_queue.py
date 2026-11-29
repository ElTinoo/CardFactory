import json

import pytest

from app import queue
from app.llm.request import LLMRequest

MODEL = "qwen3.8:latest"
T0 = 1_800_000_000
LEASE = 600
MAX = 3


def request(**extra):
    fields = {
        "messages": [{"role": "user", "content": "x"}],
        "output_schema": {"type": "object"},
        "num_ctx": 32768,
    }
    fields.update(extra)
    return LLMRequest(**fields)


def add(db, kind="generate", model=MODEL, now=T0):
    return queue.enqueue(db, kind, model, request(), now)


def lease(db, now=T0, kinds=("generate", "ocr", "embed"), models=None, max_jobs=10):
    return queue.lease(
        db, kinds=list(kinds), models=models, max_jobs=max_jobs, now=now, lease_seconds=LEASE, max_attempts=MAX
    )


def job(db, job_id):
    return db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()


# --- enqueue ---------------------------------------------------------------


@pytest.mark.parametrize("kind", ["generate", "ocr"])
def test_enqueue_requires_schema_for_structured_kinds(db, kind):
    with pytest.raises(queue.InvalidJobRequest, match="output_schema"):
        queue.enqueue(db, kind, MODEL, request(output_schema=None), T0)


@pytest.mark.parametrize("kind,model", [("translate", MODEL), ("embed", MODEL), ("generate", "")])
def test_enqueue_rejects_bad_jobs(db, kind, model):
    with pytest.raises(queue.InvalidJobRequest):
        queue.enqueue(db, kind, model, request(), T0)


def test_enqueue_stores_neutral_request(db):
    j = add(db)
    assert LLMRequest.model_validate_json(job(db, j)["payload_json"]) == request()


# --- lease -----------------------------------------------------------------


def test_lease_marks_jobs_and_returns_request(db):
    j = add(db)
    [leased] = lease(db)
    assert leased.id == j
    assert leased.attempt == 1
    assert leased.lease_until == T0 + LEASE
    assert leased.request == request()
    row = job(db, j)
    assert (row["status"], row["attempts"], row["lease_until"]) == ("leased", 1, T0 + LEASE)


def test_lease_respects_max_and_order(db):
    ids = [add(db) for _ in range(5)]
    assert [j.id for j in lease(db, max_jobs=2)] == ids[:2]
    assert [j.id for j in lease(db, max_jobs=2)] == ids[2:4]


def test_leased_job_is_not_leased_twice(db):
    add(db)
    assert len(lease(db)) == 1
    assert lease(db) == []


def test_lease_batch_has_a_single_model_oldest_first(db):
    a1 = add(db, model="a:1")
    b1 = add(db, model="b:1")
    a2 = add(db, model="a:1")
    assert [j.id for j in lease(db)] == [a1, a2]
    assert [j.id for j in lease(db)] == [b1]


def test_lease_filters_kinds(db):
    add(db, kind="generate")
    o = add(db, kind="ocr")
    assert [j.id for j in lease(db, kinds=["ocr"])] == [o]


def test_lease_filters_models(db):
    add(db, model="missing:1")
    ok = add(db, model=MODEL)
    assert [j.id for j in lease(db, models=[MODEL])] == [ok]
    assert lease(db, models=[]) == []


def test_pending_job_never_expires(db):
    j = add(db)
    three_days = T0 + 3 * 24 * 3600
    with queue.immediate(db):
        queue.requeue_expired(db, three_days, MAX)
    assert job(db, j)["status"] == "pending"
    assert [x.id for x in lease(db, now=three_days)] == [j]


# --- lease expiry ----------------------------------------------------------


def test_expired_lease_goes_back_to_queue(db):
    j = add(db)
    lease(db)
    assert lease(db, now=T0 + LEASE - 1) == []  # still leased
    [again] = lease(db, now=T0 + LEASE)
    assert (again.id, again.attempt) == (j, 2)


def test_third_expired_lease_fails_the_job(db):
    j = add(db)
    now = T0
    for _ in range(MAX):
        assert len(lease(db, now=now)) == 1
        now += LEASE
    assert lease(db, now=now) == []
    row = job(db, j)
    assert (row["status"], row["error"], row["finished_at"], row["lease_until"]) == (
        "failed",
        queue.LEASE_EXPIRED,
        now,
        None,
    )


# --- fail ------------------------------------------------------------------


def test_fail_retries_then_fails_after_max_attempts(db):
    j = add(db)
    for attempt in range(1, MAX + 1):
        [leased] = lease(db)
        assert leased.attempt == attempt
        outcome = queue.fail(db, j, "boom", retryable=True, now=T0, max_attempts=MAX)
        assert outcome == queue.Outcome(True, "pending" if attempt < MAX else "failed")
    assert lease(db) == []
    assert job(db, j)["error"] == "boom"


def test_non_retryable_failure_is_final(db):
    j = add(db)
    lease(db)
    assert queue.fail(db, j, "bad request", retryable=False, now=T0, max_attempts=MAX) == queue.Outcome(True, "failed")


def test_fail_on_job_not_leased_is_ignored(db):
    j = add(db)
    assert queue.fail(db, j, "x", retryable=True, now=T0, max_attempts=MAX) == queue.Outcome(False, "pending")
    assert job(db, j)["attempts"] == 0


def test_fail_truncates_error(db):
    j = add(db)
    lease(db)
    queue.fail(db, j, "e" * 10_000, retryable=True, now=T0, max_attempts=MAX)
    assert len(job(db, j)["error"]) == queue.MAX_ERROR_LENGTH


# --- complete --------------------------------------------------------------


def test_complete_stores_result(db):
    j = add(db)
    lease(db)
    assert queue.complete(db, j, {"message": {"content": "{}"}}, T0 + 5) == queue.Outcome(True, "done")
    row = job(db, j)
    assert (row["status"], row["finished_at"], row["lease_until"]) == ("done", T0 + 5, None)
    assert row["result_json"] == '{"message": {"content": "{}"}}'


def test_late_result_for_done_job_is_ignored(db):
    j = add(db)
    lease(db)
    queue.complete(db, j, {"n": 1}, T0)
    assert queue.complete(db, j, {"n": 2}, T0) == queue.Outcome(False, "done")
    assert job(db, j)["result_json"] == '{"n": 1}'


def test_late_result_for_failed_job_is_ignored(db):
    j = add(db)
    lease(db)
    queue.fail(db, j, "x", retryable=False, now=T0, max_attempts=MAX)
    assert queue.complete(db, j, {"n": 1}, T0) == queue.Outcome(False, "failed")
    assert job(db, j)["result_json"] is None


def test_result_after_lease_expiry_is_accepted(db):
    j = add(db)
    lease(db)
    lease(db, now=T0 + LEASE, kinds=["ocr"])  # triggers requeue, leases nothing
    assert job(db, j)["status"] == "pending"
    assert queue.complete(db, j, {"n": 1}, T0 + LEASE + 1) == queue.Outcome(True, "done")


def test_result_for_never_leased_job_is_ignored(db):
    j = add(db)
    assert queue.complete(db, j, {"n": 1}, T0) == queue.Outcome(False, "pending")


def test_unknown_job(db):
    with pytest.raises(queue.JobNotFound):
        queue.complete(db, 999, {}, T0)
    with pytest.raises(queue.JobNotFound):
        queue.fail(db, 999, "x", retryable=True, now=T0, max_attempts=MAX)


def test_concurrent_leases_never_share_a_job(db, settings):
    import threading

    from app.db.connection import connect

    for _ in range(200):
        add(db)
    results: list[int] = []
    lock = threading.Lock()

    def worker():
        conn = connect(settings.app_db_path)
        try:
            while jobs := lease(conn, max_jobs=3):
                with lock:
                    results.extend(j.id for j in jobs)
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(results) == sorted(set(results))
    assert len(results) == 200


# --- result hooks ----------------------------------------------------------------------


def _hooks(calls, fail_with=None):
    def hook(conn, row, result, now):
        calls.append((row["id"], result))
        conn.execute("INSERT INTO worker_status (worker_id, last_seen) VALUES ('hook-side-effect', 0)")
        if fail_with:
            raise fail_with

    return {"generate": hook}


def test_hook_runs_in_the_transaction(db):
    j = add(db)
    lease(db)
    calls = []
    assert queue.complete(db, j, {"n": 1}, T0, hooks=_hooks(calls)) == queue.Outcome(True, "done")
    assert calls == [(j, {"n": 1})]
    assert db.execute("SELECT COUNT(*) FROM worker_status").fetchone()[0] == 1


def test_invalid_result_counts_as_a_failed_attempt(db):
    j = add(db)
    calls = []
    for attempt in range(1, MAX + 1):
        lease(db)
        outcome = queue.complete(db, j, {"n": attempt}, T0, hooks=_hooks(calls, queue.InvalidResult("bad")),
                                 max_attempts=MAX)
        assert outcome == queue.Outcome(True, "pending" if attempt < MAX else "failed")
        row = job(db, j)
        assert "résultat invalide : bad" in row["error"]
    assert job(db, j)["status"] == "failed"
    assert db.execute("SELECT COUNT(*) FROM worker_status").fetchone()[0] == 0  # side effects rolled back
    assert lease(db) == []


def test_other_hook_errors_roll_everything_back(db):
    j = add(db)
    lease(db)
    with pytest.raises(RuntimeError):
        queue.complete(db, j, {"n": 1}, T0, hooks=_hooks([], RuntimeError("bug")))
    row = job(db, j)
    assert (row["status"], row["result_json"]) == ("leased", None)
    assert not db.in_transaction


def test_late_result_does_not_run_the_hook(db):
    j = add(db)
    lease(db)
    queue.complete(db, j, {"n": 1}, T0)
    calls = []
    assert queue.complete(db, j, {"n": 2}, T0, hooks=_hooks(calls)) == queue.Outcome(False, "done")
    assert calls == []


def test_enqueue_with_chunk_and_context(db):
    j = queue.enqueue(db, "generate", MODEL, request(), T0, context={"stage": "facts"})
    assert json.loads(job(db, j)["context_json"]) == {"stage": "facts"}
