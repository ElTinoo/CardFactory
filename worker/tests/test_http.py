"""The urllib helper and the engine relay against a real local HTTP server."""

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from cardfactory_worker.engine import Engine, RequestRejected
from cardfactory_worker.http import TransportError, request_json


class Handler(BaseHTTPRequestHandler):
    def log_message(self, *args):
        pass

    def _send(self, status, body):
        data = body.encode() if isinstance(body, str) else json.dumps(body).encode()
        self.send_response(status)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        if self.path == "/api/tags":
            self._send(200, {"models": [{"name": "qwen3.8:latest"}, {"name": "a:1"}]})
        elif self.path == "/api/ps":
            self._send(200, {"models": [{"name": "qwen3.8:latest", "size_vram": 17_000_000_000}]})
        else:
            self._send(404, "not found")

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        self.server.seen.append((self.path, body, self.headers.get("Authorization")))
        if body.get("status"):
            self._send(body["status"], {"error": "boom"})
        else:
            self._send(200, {"message": {"content": "{}"}, "echo": body})


@pytest.fixture
def server():
    srv = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    srv.seen = []
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield srv
    srv.shutdown()


def url(srv):
    return f"http://127.0.0.1:{srv.server_address[1]}"


def test_request_json_ok_and_error_statuses(server):
    r = request_json("POST", url(server) + "/x", {"a": 1}, headers={"Authorization": "Bearer t"}, timeout=5)
    assert r.ok and r.body["echo"] == {"a": 1}
    assert server.seen[-1][2] == "Bearer t"
    r = request_json("POST", url(server) + "/x", {"status": 503}, timeout=5)
    assert (r.ok, r.status, r.error_text()) == (False, 503, "HTTP 503: boom")
    r = request_json("GET", url(server) + "/nope", timeout=5)
    assert (r.status, r.body) == (404, "not found")


def test_request_json_unreachable():
    with pytest.raises(TransportError):
        request_json("GET", "http://127.0.0.1:9/", timeout=2)


def test_engine_probes(server):
    engine = Engine(url(server), timeout=5)
    assert engine.models() == ["a:1", "qwen3.8:latest"]
    assert engine.loaded_vram_bytes() == 17_000_000_000
    assert engine.loaded_models() == {"qwen3.8:latest"}


def test_engine_relays_body_unchanged(server):
    body = {"model": "m", "messages": [], "options": {"num_ctx": 4096}}
    r = Engine(url(server), timeout=5).relay({"method": "POST", "path": "/api/chat", "body": body})
    assert r.ok
    assert server.seen[-1][:2] == ("/api/chat", body)


@pytest.mark.parametrize(
    "request_",
    [
        {"method": "POST", "path": "/api/pull", "body": {"model": "x"}},
        {"method": "DELETE", "path": "/api/delete", "body": {"model": "x"}},
        {"method": "GET", "path": "/api/chat"},
        {"path": "/api/chat"},
    ],
)
def test_engine_refuses_non_inference_endpoints(server, request_):
    with pytest.raises(RequestRejected):
        Engine(url(server), timeout=5).relay(request_)
    assert server.seen == []
