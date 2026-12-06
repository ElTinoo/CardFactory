"""Relay to the local engine (Ollama).

The request comes fully prepared by the server; it is sent unchanged.
Only a small allowlist of inference endpoints can be called, so that the
server can never make the worker pull or delete models.
"""

from typing import Any

from cardfactory_worker.http import Response, request_json

ALLOWED = {("POST", "/api/chat"), ("POST", "/api/generate"), ("POST", "/api/embed")}


class RequestRejected(ValueError):
    """The leased request is not something this worker relays."""


class EngineError(Exception):
    """The engine answered a probe with an error status."""


class Engine:
    def __init__(self, url: str, timeout: float, probe_timeout: float = 10.0):
        self._url = url
        self._timeout = timeout
        self._probe_timeout = probe_timeout

    def models(self) -> list[str]:
        """Models present locally (`ollama list`)."""
        resp = request_json("GET", f"{self._url}/api/tags", timeout=self._probe_timeout)
        if not resp.ok:
            raise EngineError(resp.error_text())
        return sorted(m["name"] for m in resp.body.get("models", []))

    def loaded_vram_bytes(self) -> int:
        """VRAM already held by Ollama's loaded models (`ollama ps`)."""
        resp = request_json("GET", f"{self._url}/api/ps", timeout=self._probe_timeout)
        if not resp.ok:
            return 0
        return sum(int(m.get("size_vram") or 0) for m in resp.body.get("models", []))

    def loaded_models(self) -> set[str]:
        """Models in memory (`ollama ps`); one being loaded is not listed yet."""
        resp = request_json("GET", f"{self._url}/api/ps", timeout=self._probe_timeout)
        if not resp.ok:
            raise EngineError(resp.error_text())
        return {name for m in resp.body.get("models", []) for name in (m.get("name"), m.get("model")) if name}

    def relay(self, request: dict[str, Any]) -> Response:
        method = str(request.get("method", "")).upper()
        path = request.get("path")
        if (method, path) not in ALLOWED:
            raise RequestRejected(f"endpoint not allowed: {method} {path}")
        return request_json(method, self._url + path, request.get("body"), timeout=self._timeout)
