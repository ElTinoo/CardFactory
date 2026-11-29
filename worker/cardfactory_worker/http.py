"""Tiny JSON-over-HTTP helper on top of urllib (no third-party dependency)."""

import json
import ssl
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any


class TransportError(OSError):
    """The peer could not be reached, or did not answer in time."""


@dataclass(frozen=True)
class Response:
    status: int
    body: Any  # parsed JSON, or the raw text when the body is not JSON

    @property
    def ok(self) -> bool:
        return 200 <= self.status < 300

    def error_text(self, limit: int = 500) -> str:
        body = self.body
        if isinstance(body, dict):
            body = body.get("error") or body.get("detail") or body
        return f"HTTP {self.status}: {str(body)[:limit]}"


def request_json(
    method: str,
    url: str,
    body: Any = None,
    *,
    headers: dict[str, str] | None = None,
    timeout: float,
    ssl_context: ssl.SSLContext | None = None,
) -> Response:
    data = None if body is None else json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Accept", "application/json")
    if data is not None:
        req.add_header("Content-Type", "application/json")
    for name, value in (headers or {}).items():
        req.add_header(name, value)
    try:
        with urllib.request.urlopen(req, timeout=timeout, context=ssl_context) as resp:
            return Response(resp.status, _decode(resp.read()))
    except urllib.error.HTTPError as exc:
        return Response(exc.code, _decode(exc.read()))
    except (urllib.error.URLError, TimeoutError, ConnectionError, OSError) as exc:
        reason = getattr(exc, "reason", exc)
        raise TransportError(f"{method} {url.split('?')[0]}: {reason}") from None


def _decode(raw: bytes) -> Any:
    text = raw.decode("utf-8", errors="replace")
    try:
        return json.loads(text)
    except ValueError:
        return text
