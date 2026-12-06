"""Client for the server's worker API (/api/worker)."""

import ssl
from typing import Any

from cardfactory_worker.config import Config
from cardfactory_worker.http import Response, request_json


class ServerError(Exception):
    """The server answered with an error status."""

    def __init__(self, response: Response):
        super().__init__(response.error_text())
        self.status = response.status


class ServerAPI:
    def __init__(self, config: Config, server: tuple[str, str] | None = None):
        """`server`: (url, token) of one of `config.servers`; the first one by default."""
        url, token = server or config.servers[0]
        self.url = url
        self._base = f"{url}/api/worker"
        self._headers = {"Authorization": f"Bearer {token}"}
        self._timeout = config.server_timeout
        self._config = config
        self._ssl = ssl.create_default_context(cafile=config.ca_bundle) if config.ca_bundle else None

    def _post(self, path: str, body: Any) -> Any:
        resp = request_json(
            "POST",
            self._base + path,
            body,
            headers=self._headers,
            timeout=self._timeout,
            ssl_context=self._ssl,
        )
        if not resp.ok:
            raise ServerError(resp)
        return resp.body

    def heartbeat(self, *, version: str, gpu_free: bool, models: list[str], gpu=None, config=None) -> Any:
        """`gpu`: the GpuState of this round (vendor, card, and why the card is busy), shown in the UI.
        `config`: the worker's settings in force and its pinned keys. Answers {"ok", "config": server settings}."""
        body = {"worker_id": self._config.worker_id, "version": version, "gpu_free": gpu_free, "models": models}
        if config is not None:
            body["config"] = config
        if gpu is not None:
            body.update(gpu_vendor=gpu.vendor or None, gpu_card=gpu.card or None,
                        gpu_reason=None if gpu.free else gpu.reason[:300])
        return self._post("/heartbeat", body)

    def lease(self, models: list[str]) -> list[dict[str, Any]]:
        kinds = ",".join(self._config.lease_kinds)
        body = self._post(
            f"/lease?max={self._config.lease_max}&kinds={kinds}",
            {"worker_id": self._config.worker_id, "models": models},
        )
        return body["jobs"]

    def result(self, job_id: int, raw: Any) -> dict[str, Any]:
        return self._post(f"/jobs/{job_id}/result", raw)

    def activity(self, job_id: int, phase: str) -> Any:
        """While a job runs: alive, and the model loading ("loading") or answering ("running")."""
        return self._post("/activity", {"worker_id": self._config.worker_id, "job_id": job_id, "phase": phase})

    def fail(self, job_id: int, error: str, *, retryable: bool) -> dict[str, Any]:
        return self._post(f"/jobs/{job_id}/fail", {"error": error, "retryable": retryable})
