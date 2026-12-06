import time
"""Worker loop against fake server and engine objects."""

import threading

import pytest

from cardfactory_worker import main
from cardfactory_worker.config import Config
from cardfactory_worker.engine import RequestRejected
from cardfactory_worker.gpu import GpuState
from cardfactory_worker.http import Response, TransportError
from cardfactory_worker.main import Worker
from cardfactory_worker.server_api import ServerError

CONFIG = Config(server_url="https://s", token="t", worker_id="gpu-box", poll_interval=30)
REQUEST = {"method": "POST", "path": "/api/chat", "body": {"model": "m:1"}}


def job(job_id=1):
    return {"id": job_id, "kind": "generate", "model": "m:1", "attempt": 1, "lease_until": 0, "request": REQUEST}


class FakeServer:
    def __init__(self, jobs=(), down=False, result_errors=()):
        self.jobs = list(jobs)
        self.down = down
        self.result_errors = list(result_errors)
        self.heartbeats, self.leases, self.results, self.fails = [], [], [], []
        self.activities = []

    def _check(self):
        if self.down:
            raise TransportError("server down")

    def heartbeat(self, *, version, gpu_free, models, gpu=None, config=None):
        self._check()
        self.heartbeats.append((gpu_free, models))
        self.gpu_states = [*getattr(self, "gpu_states", []), gpu]
        self.reported_configs = [*getattr(self, "reported_configs", []), config]
        return {"ok": True, "config": getattr(self, "remote_config", {})}

    def lease(self, models):
        self._check()
        self.leases.append(models)
        jobs, self.jobs = self.jobs, []
        return jobs

    def result(self, job_id, raw):
        if self.result_errors:
            raise self.result_errors.pop(0)
        self.results.append((job_id, raw))
        return {"accepted": True, "status": "done"}

    def activity(self, job_id, phase):
        self.activities.append((job_id, phase))
        return {"ok": True}

    def fail(self, job_id, error, *, retryable):
        self.fails.append((job_id, error, retryable))
        return {"accepted": True, "status": "pending"}


class FakeEngine:
    def __init__(self, models=("m:1",), response=None, error=None, down=False):
        self._models = list(models)
        self.response = response or Response(200, {"message": {"content": "{}"}})
        self.error = error
        self.down = down
        self.relayed = []
        self.loaded = set()

    def models(self):
        if self.down:
            raise TransportError("ollama down")
        return self._models

    def loaded_vram_bytes(self):
        return 0

    def loaded_models(self):
        return self.loaded

    def relay(self, request):
        self.relayed.append(request)
        if self.error:
            raise self.error
        return self.response


FREE = lambda vram: GpuState(True, "free")  # noqa: E731
BUSY = lambda vram: GpuState(False, "GPU utilisé par : game")  # noqa: E731


class NoWaitEvent(threading.Event):
    """stop.wait() returns at once, so retry delays do not slow the tests."""

    def __init__(self):
        super().__init__()
        self.waits = []

    def wait(self, timeout=None):
        self.waits.append(timeout)
        return self.is_set()


def worker(server, engine, gpu=FREE):
    return Worker(CONFIG, server, engine, gpu, stop=NoWaitEvent())


def test_job_is_relayed_and_result_reported():
    server, engine = FakeServer(jobs=[job()]), FakeEngine()
    w = worker(server, engine)
    assert w.run_once() == 0.0  # work done: poll again at once
    assert engine.relayed == [REQUEST]
    assert server.results == [(1, {"message": {"content": "{}"}})]
    assert server.heartbeats == [(True, ["m:1"])]
    assert server.leases == [["m:1"]]
    assert w.run_once() == 30  # nothing left: wait


def test_busy_gpu_means_no_lease():
    server = FakeServer(jobs=[job()])
    assert worker(server, FakeEngine(), gpu=BUSY).run_once() == 30
    assert server.heartbeats == [(False, ["m:1"])]
    assert server.leases == []


def test_engine_down_means_no_lease():
    server = FakeServer(jobs=[job()])
    assert worker(server, FakeEngine(down=True)).run_once() == 30
    assert server.heartbeats == [(False, [])]
    assert server.leases == []


def test_no_models_means_no_lease():
    server = FakeServer(jobs=[job()])
    worker(server, FakeEngine(models=())).run_once()
    assert server.leases == []


@pytest.mark.parametrize(
    "engine,retryable",
    [
        (FakeEngine(response=Response(400, {"error": "invalid format"})), False),
        (FakeEngine(response=Response(404, {"error": "model not found"})), False),
        (FakeEngine(response=Response(500, {"error": "out of memory"})), True),
        (FakeEngine(response=Response(200, "not json")), True),
        (FakeEngine(error=TransportError("timed out")), True),
        (FakeEngine(error=RequestRejected("endpoint not allowed")), False),
    ],
)
def test_engine_failures_are_reported(engine, retryable):
    server = FakeServer(jobs=[job()])
    worker(server, engine).run_once()
    assert server.results == []
    [(job_id, error, got_retryable)] = server.fails
    assert (job_id, got_retryable) == (1, retryable)


def test_result_report_is_retried_when_server_flaps():
    server = FakeServer(jobs=[job()], result_errors=[TransportError("down"), TransportError("down")])
    w = worker(server, FakeEngine())
    w.run_once()
    assert server.results == [(1, {"message": {"content": "{}"}})]
    assert w.stop.waits[:2] == list(main.REPORT_DELAYS[:2])


def test_result_report_gives_up_on_client_error():
    server = FakeServer(jobs=[job()], result_errors=[ServerError(Response(404, {"detail": "job not found"}))])
    w = worker(server, FakeEngine())
    w.run_once()
    assert server.results == []
    assert w.stop.waits == []


def test_run_backs_off_while_server_is_down():
    server = FakeServer(down=True)
    stop = NoWaitEvent()
    w = Worker(CONFIG, server, FakeEngine(), FREE, stop=stop)

    original_wait = stop.wait

    def wait(timeout=None):
        if len(stop.waits) >= 5:
            stop.set()
        return original_wait(timeout)

    stop.wait = wait
    w.run()
    assert stop.waits == [30, 60, 120, 240, 300, 300]  # doubles, capped at MAX_BACKOFF


def test_stop_between_jobs_of_a_batch():
    server, engine = FakeServer(jobs=[job(1), job(2)]), FakeEngine()
    w = worker(server, engine)

    def relay(request):
        w.stop.set()
        return Response(200, {"message": {"content": "{}"}})

    engine.relay = relay
    w.run_once()
    assert [r[0] for r in server.results] == [1]


def test_gpu_busy_right_after_a_job_is_rechecked_soon():
    """The engine keeps the GPU busy for a moment after answering: no full poll interval lost."""
    states = iter([FREE, BUSY, BUSY])
    server = FakeServer(jobs=[job()])
    w = Worker(CONFIG, server, FakeEngine(), lambda vram: next(states)(vram), stop=NoWaitEvent())
    assert w.run_once() == 0.0  # the job
    assert w.run_once() == main.QUICK_CHECK_DELAY  # busy right after: quick re-check
    w._quick_checks = 0
    assert w.run_once() == 30  # quick checks used up: back to the poll interval


def test_quick_checks_are_limited():
    server = FakeServer(jobs=[job()])
    states = iter([FREE] + [BUSY] * (main.QUICK_CHECKS + 1))
    w = Worker(CONFIG, server, FakeEngine(), lambda vram: next(states)(vram), stop=NoWaitEvent())
    w.run_once()
    delays = [w.run_once() for _ in range(main.QUICK_CHECKS + 1)]
    assert delays == [main.QUICK_CHECK_DELAY] * main.QUICK_CHECKS + [30]


def test_resolve_vendor():
    assert main.resolve_vendor("auto", lambda: "nvidia") == "nvidia"
    assert main.resolve_vendor("auto", lambda: None) is None
    assert main.resolve_vendor("amd", lambda: "nvidia") == "amd"
    assert main.resolve_vendor("off", lambda: None) == "off"


def test_heartbeat_carries_the_gpu_state():
    server = FakeServer()
    worker(server, FakeEngine(), gpu=BUSY).run_once()
    assert server.gpu_states[-1].reason == "GPU utilisé par : game"


def test_server_settings_apply_except_the_pinned_ones():
    from cardfactory_worker.config import Config as C
    base = C.from_env({"CARDFACTORY_URL": "https://s", "WORKER_TOKEN": "t", "WORKER_ID": "w", "GPU_CARD": "card1"})
    assert base.pinned == frozenset({"gpu_card"})
    server = FakeServer()
    server.remote_config = {"poll_interval": 10, "gpu_card": "card0", "max_gpu_use": 50, "unknown": 1}
    w = Worker(base, server, FakeEngine(), FREE, stop=NoWaitEvent())
    w.run_once()
    assert (w.config.poll_interval, w.config.max_gpu_use, w.config.gpu_card) == (10.0, 50, "card1")  # card pinned
    assert server.reported_configs[-1]["pinned"] == ["gpu_card"]
    server.remote_config = {}  # the setting removed on the server: back to the local value
    w.run_once()
    assert (w.config.poll_interval, w.config.max_gpu_use) == (30.0, 30)


def test_invalid_server_values_are_ignored():
    base = CONFIG
    assert base.with_remote({"gpu_check": "intel", "poll_interval": 1, "max_gpu_use": -5}) == base
    assert base.with_remote("nonsense") == base


def test_the_server_hears_from_a_long_job(monkeypatch):
    """While the engine works, the worker says so: first the model loads, then it answers."""
    import cardfactory_worker.main as main_mod

    monkeypatch.setattr(main_mod, "PULSE_INTERVAL", 0.01)
    server, engine = FakeServer(jobs=[job()]), FakeEngine()
    relay = engine.relay

    def slow_relay(request):
        deadline = time.monotonic() + 5
        while not server.activities and time.monotonic() < deadline:
            time.sleep(0.005)
        engine.loaded = {"m:1"}  # loaded now
        while ("1", "running") not in {(str(j), p) for j, p in server.activities} and time.monotonic() < deadline:
            time.sleep(0.005)
        return relay(request)

    engine.relay = slow_relay
    worker(server, engine).run_once()
    assert server.activities[0] == (1, "loading") and server.activities[-1] == (1, "running")
    assert len(server.results) == 1
    n = len(server.activities)
    time.sleep(0.05)
    assert len(server.activities) == n  # no more signal once the job is done


def two(first, second, gpu=FREE, poll=30):
    return Worker(CONFIG, first, FakeEngine(), gpu, stop=NoWaitEvent(), others=[second])


def test_the_first_server_has_priority():
    first, second = FakeServer(jobs=[job(1)]), FakeServer(jobs=[job(2)])
    w = two(first, second)
    assert w.run_once() == 0.0
    assert [r[0] for r in first.results] == [1] and second.leases == [] and second.results == []
    w.run_once()  # nothing left on the first: the second gets the GPU, and its results go back to it
    assert [r[0] for r in second.results] == [2] and len(first.results) == 1
    assert len(first.heartbeats) == len(second.heartbeats) == 2  # both hear from the worker each round
    assert w.run_once() == CONFIG.poll_interval


def test_settings_come_from_the_first_server():
    first, second = FakeServer(), FakeServer()
    second.remote_config = {"max_gpu_use": 99}
    w = two(first, second)
    w.run_once()
    assert w.config.max_gpu_use == CONFIG.max_gpu_use
    first.remote_config = {"max_gpu_use": 50}
    w.run_once()
    assert w.config.max_gpu_use == 50


def test_one_server_down_does_not_stop_the_other(monkeypatch):
    clock = [1000.0]
    monkeypatch.setattr(main.time, "monotonic", lambda: clock[0])
    first, second = FakeServer(down=True), FakeServer(jobs=[job(2)])
    w = two(first, second)
    w.run_once()  # no exception: the first is skipped for a while
    assert [r[0] for r in second.results] == [2]
    first.down = False
    first.jobs = [job(1)]
    w.run_once()
    assert first.leases == []  # still waiting before trying again
    clock[0] += CONFIG.poll_interval + 1
    w.run_once()
    assert [r[0] for r in first.results] == [1]


def test_the_others_hear_the_worker_is_busy(monkeypatch):
    monkeypatch.setattr(main, "PULSE_INTERVAL", 0.001)
    monkeypatch.setattr(main, "BUSY_EVERY", 2)
    first, second = FakeServer(jobs=[job(1)]), FakeServer()
    w = two(first, second)
    engine = w.engine
    relay = engine.relay

    def slow_relay(request):
        deadline = time.monotonic() + 5
        while len(second.heartbeats) < 3 and time.monotonic() < deadline:
            time.sleep(0.002)
        return relay(request)

    engine.relay = slow_relay
    w.run_once()
    assert second.heartbeats[0][0] is True  # free at the start of the round
    assert second.gpu_states[-1].reason == main.BUSY_ELSEWHERE and second.heartbeats[-1][0] is False
    assert second.activities == [] and first.activities  # the job's signals go to its own server
    assert all(g.reason != main.BUSY_ELSEWHERE for g in first.gpu_states)
