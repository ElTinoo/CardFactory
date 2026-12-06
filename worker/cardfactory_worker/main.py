"""Worker loop: heartbeat → GPU check → lease → relay to the engine → report.

With several servers (CARDFACTORY_URL, CARDFACTORY_URL_2 …), work is asked of each in that order: the next one gets the
GPU only when the ones before have nothing to do. A job under way is never interrupted. While it runs, the other
servers are told the worker is busy elsewhere, so they do not show it as gone. One unreachable server does not stop
the others: it is skipped for a while.

Logs carry job ids, durations and errors only: never the token, prompts or answers.
"""

import logging
import signal
import sys
import threading
import time
from collections.abc import Callable
from typing import Any

from cardfactory_worker import __version__, gpu
from cardfactory_worker import config as config_mod
from cardfactory_worker.config import Config, ConfigError
from cardfactory_worker.engine import Engine, EngineError, RequestRejected
from cardfactory_worker.http import TransportError
from cardfactory_worker.server_api import ServerAPI, ServerError

log = logging.getLogger("cardfactory_worker")

MAX_BACKOFF = 300.0
# Delays between attempts to hand a finished result to the server.
REPORT_DELAYS = (5, 15, 30, 60, 120)
PULSE_INTERVAL = 5.0  # seconds between two activity signals while a job runs
BUSY_EVERY = 6  # pulses between two "busy elsewhere" heartbeats to the other servers (30 s)
BUSY_ELSEWHERE = "au travail pour un autre serveur"
# Right after a job the engine itself keeps the GPU busy for a few seconds: re-check soon
# rather than waiting a whole poll interval (at most this many quick checks, this far apart).
QUICK_CHECKS, QUICK_CHECK_DELAY = 6, 5.0

GpuCheck = Callable[[int], gpu.GpuState]


class Worker:
    def __init__(
        self,
        config: Config,
        server: ServerAPI,
        engine: Engine,
        gpu_check: GpuCheck,
        stop: threading.Event | None = None,
        others: list[ServerAPI] | tuple[ServerAPI, ...] = (),
    ):
        self.base_config = config  # the environment; self.config adds the server's settings
        self.config = config
        self.server = server  # the first server: its settings apply
        self.servers = [server, *others]  # by priority
        self._retry_at: dict[int, float] = {}  # an unreachable server (several only): skipped until then
        self._backoff: dict[int, float] = {}
        self._models: list[str] = []
        self._state = gpu.GpuState(False, "")
        self.engine = engine
        self.gpu_check = gpu_check
        self.stop = stop or threading.Event()
        self._last_gpu_reason: str | None = None
        self._quick_checks = 0

    # -- main loop ----------------------------------------------------------

    def run(self) -> None:
        log.info("worker %s started (v%s), %s %s", self.config.worker_id, __version__,
                 "server" if len(self.servers) == 1 else "servers, in this order:",
                 ", ".join(self._name(i) for i in range(len(self.servers))))
        backoff = 0.0
        while not self.stop.is_set():
            try:
                delay = self.run_once()
                backoff = 0.0
            except (TransportError, ServerError) as exc:
                backoff = min(MAX_BACKOFF, max(self.config.poll_interval, backoff * 2))
                log.warning("server unavailable (%s), retrying in %.0f s", exc, backoff)
                delay = backoff
            self.stop.wait(delay)
        log.info("worker stopped")

    def run_once(self) -> float:
        """One iteration; returns how long to wait before the next one."""
        try:
            models = self.engine.models()
            engine_vram = self.engine.loaded_vram_bytes()
        except (TransportError, EngineError) as exc:
            reason = f"moteur injoignable : {exc}"
            self._note_gpu(reason)
            self._heartbeat_all(models=[], state=gpu.GpuState(False, reason))
            return self.config.poll_interval

        state = self.gpu_check(engine_vram)
        self._note_gpu(None if state.free else state.reason)
        self._heartbeat_all(models=models, state=state)
        if not state.free and self._quick_checks > 0:
            self._quick_checks -= 1
            return min(QUICK_CHECK_DELAY, self.config.poll_interval)
        if not state.free or not models or self.stop.is_set():
            return self.config.poll_interval

        self._quick_checks = 0
        for i in self._reachable():  # by priority: the first one with work gets the GPU
            api = self.servers[i]
            jobs = self._guard(i, lambda api=api: api.lease(models))
            if not jobs:
                continue
            for job in jobs:
                if self.stop.is_set():
                    break  # remaining leases expire and are retried by the server
                self.process(job, api)
            self._quick_checks = QUICK_CHECKS
            return 0.0
        return self.config.poll_interval

    # -- servers ------------------------------------------------------------

    def _reachable(self) -> list[int]:
        now = time.monotonic()
        return [i for i in range(len(self.servers)) if self._retry_at.get(i, 0.0) <= now]

    def _guard(self, i: int, call: Callable[[], Any]) -> Any:
        """Call server i. With one server, errors go up (run() waits and retries); with several, the server is
        skipped for a while (doubling up to MAX_BACKOFF) and the others carry on; None is returned."""
        if len(self.servers) == 1:
            return call()
        try:
            answer = call()
        except (TransportError, ServerError) as exc:
            delay = min(MAX_BACKOFF, max(self.config.poll_interval, self._backoff.get(i, 0.0) * 2))
            if i not in self._backoff:
                log.warning("server %s unavailable (%s), retrying in %.0f s", self._name(i), exc, delay)
            self._backoff[i] = delay
            self._retry_at[i] = time.monotonic() + delay
            return None
        if self._backoff.pop(i, None) is not None:
            log.info("server %s reachable again", self._name(i))
            self._retry_at.pop(i, None)
        return answer

    def _name(self, i: int) -> str:
        return getattr(self.servers[i], "url", None) or (self.config.server_url if i == 0 else f"#{i + 1}")

    def _heartbeat_all(self, *, models: list[str], state: gpu.GpuState, skip: ServerAPI | None = None) -> None:
        """Tell each reachable server how the worker is; `skip`: the server of the job under way, which gets its
        activity signals instead (the others then hear that the worker is busy elsewhere)."""
        self._models, self._state = models, state
        for i in self._reachable():
            api = self.servers[i]
            if api is skip:
                continue
            answer = self._guard(i, lambda api=api: api.heartbeat(
                version=__version__, gpu_free=state.free, models=models, gpu=state, config=self.config.remote_view()))
            if i == 0 and answer is not None:
                self._apply(answer)

    def _apply(self, answer: Any) -> None:
        """The first server's settings (the settings page), except those pinned on this machine."""
        remote = answer.get("config") if isinstance(answer, dict) else None
        new = self.base_config.with_remote(remote or {})
        if new != self.config:
            changed = {k: getattr(new, k) for k in config_mod.REMOTE if getattr(new, k) != getattr(self.config, k)}
            log.info("settings from the server: %s", ", ".join(f"{k}={v}" for k, v in changed.items()))
            self.config = new

    # -- one job ------------------------------------------------------------

    def process(self, job: dict[str, Any], api: ServerAPI | None = None) -> None:
        """Relay one job leased from `api` (the first server by default) and report to it."""
        api = api or self.server
        job_id = job["id"]
        log.info("job %d: %s on %s (attempt %d)", job_id, job["kind"], job["model"], job["attempt"])
        started = time.monotonic()
        done = threading.Event()
        pulse = threading.Thread(target=self._pulse, args=(job, api, done), name=f"pulse-{job_id}", daemon=True)
        pulse.start()
        try:
            resp = self.engine.relay(job["request"])
        except RequestRejected as exc:
            self._report(job_id, "fail", str(exc), api, retryable=False)
            return
        except TransportError as exc:
            self._report(job_id, "fail", f"moteur : {exc}", api, retryable=True)
            return
        finally:
            done.set()
        elapsed = time.monotonic() - started

        if resp.ok and isinstance(resp.body, dict):
            log.info("job %d: answered in %.1f s", job_id, elapsed)
            self._report(job_id, "result", resp.body, api)
        elif 400 <= resp.status < 500:
            self._report(job_id, "fail", f"moteur : {resp.error_text()}", api, retryable=False)
        else:
            self._report(job_id, "fail", f"moteur : {resp.error_text()}", api, retryable=True)

    def _pulse(self, job: dict[str, Any], api: ServerAPI, done: threading.Event) -> None:
        """Tell the job's server, every few seconds, that the job runs and whether its model is still loading; and
        the other servers, every BUSY_EVERY pulses, that the worker is busy elsewhere."""
        n = 0
        while not done.is_set():
            try:
                phase = "running" if job["model"] in self.engine.loaded_models() else "loading"
                if not done.is_set():
                    api.activity(job["id"], phase)
            except Exception as exc:  # noqa: BLE001 - a status signal never stops a job
                log.debug("job %d: activity not sent (%s)", job["id"], exc)
            n += 1
            if len(self.servers) > 1 and n % BUSY_EVERY == 0 and not done.is_set():
                try:
                    busy = gpu.GpuState(False, BUSY_ELSEWHERE, self._state.vendor, self._state.card)
                    self._heartbeat_all(models=self._models, state=busy, skip=api)
                except Exception as exc:  # noqa: BLE001
                    log.debug("busy heartbeat not sent (%s)", exc)
            done.wait(PULSE_INTERVAL)

    def _report(self, job_id: int, kind: str, payload: Any, api: ServerAPI | None = None, *,
                retryable: bool = True) -> None:
        """Hand the outcome to the server, retrying a few times: a result may cost minutes of GPU."""
        if kind == "fail":
            log.warning("job %d: failed (%s)", job_id, payload)
        for delay in (*REPORT_DELAYS, None):
            try:
                if kind == "result":
                    outcome = (api or self.server).result(job_id, payload)
                else:
                    outcome = (api or self.server).fail(job_id, payload, retryable=retryable)
            except (TransportError, ServerError) as exc:
                if isinstance(exc, ServerError) and exc.status < 500:
                    log.error("job %d: server refused the %s: %s", job_id, kind, exc)
                    return
                if delay is None or self.stop.is_set():
                    log.error("job %d: could not report the %s: %s", job_id, kind, exc)
                    return
                log.warning("job %d: report failed (%s), retrying in %d s", job_id, exc, delay)
                self.stop.wait(delay)
                continue
            if not outcome.get("accepted", True):
                log.info("job %d: %s ignored by the server (status %s)", job_id, kind, outcome.get("status"))
            return

    def _note_gpu(self, reason: str | None) -> None:
        """Log GPU availability changes only, not every poll."""
        if self.stop.is_set():
            return  # the stop signal also reaches rocm-smi: not a real GPU state
        if reason != self._last_gpu_reason:
            if reason:
                log.info("not leasing: %s", reason)
            elif self._last_gpu_reason:
                log.info("GPU available again")
            self._last_gpu_reason = reason


def resolve_vendor(setting: str, detect: Callable[[], str | None] = gpu.detect) -> str | None:
    """off → "off"; amd / nvidia as set; auto → the vendor whose tool is installed, or None."""
    return detect() if setting == "auto" else setting


def build(config: Config, stop: threading.Event | None = None) -> Worker:
    vendors: dict[str, str | None] = {}  # GPU_CHECK setting → vendor, resolved once per value

    def vendor_for(setting: str) -> str | None:
        if setting not in vendors:
            vendors[setting] = resolve_vendor(setting)
            if vendors[setting] is None:
                log.error("GPU_CHECK=auto: neither rocm-smi nor nvidia-smi is installed; no job will be taken "
                          "(install one, or set GPU_CHECK=off)")
            else:
                log.info("GPU check: %s", vendors[setting])
        return vendors[setting]

    def gpu_check(engine_vram: int) -> gpu.GpuState:
        current = worker.config  # the settings in force, possibly changed by the server
        vendor = vendor_for(current.gpu_check)
        if vendor == "off":
            return gpu.GpuState(True, "contrôle GPU désactivé", "off")
        if vendor is None:
            return gpu.GpuState(False, "aucun outil de contrôle GPU (rocm-smi, nvidia-smi) : "
                                       "installez-en un ou réglez GPU_CHECK=off")
        return gpu.check(
            vendor=vendor,
            card_name=current.gpu_card,
            min_free_vram_mb=current.min_free_vram_mb,
            max_gpu_use=current.max_gpu_use,
            engine_vram=engine_vram,
        )

    apis = [ServerAPI(config, s) for s in config.servers]
    worker = Worker(config, apis[0], Engine(config.engine_url, config.engine_timeout), gpu_check, stop, apis[1:])
    vendor_for(config.gpu_check)
    return worker


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(message)s", stream=sys.stderr)
    try:
        config = Config.from_env()
    except ConfigError as exc:
        log.error("configuration: %s", exc)
        return 2
    stop = threading.Event()
    for sig in (signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, lambda *_: stop.set())
    build(config, stop).run()
    return 0
