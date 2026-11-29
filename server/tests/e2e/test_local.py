"""End-to-end test on the development machine: real server, real worker, real Ollama.

    cd server && .venv/bin/pytest -m e2e -s

Skipped (with the reason) when Ollama, the model or a free GPU is missing.
The real GPU check of the worker is used.
"""

import json
import os
import secrets
import signal
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

import pytest

from app.llm import ollama
from app.llm.request import LLMRequest, Message

pytestmark = pytest.mark.e2e

SERVER_DIR = Path(__file__).parents[2]
WORKER_DIR = SERVER_DIR.parent / "worker"
DEMO = SERVER_DIR / "examples" / "generate_demo.json"
OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("OLLAMA_TEST_MODEL", "qwen3.8:latest")
JOB_TIMEOUT = 300


# --- preconditions ---------------------------------------------------------


def _get(url, timeout=3):
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.loads(resp.read())


@pytest.fixture(scope="module", autouse=True)
def preconditions():
    try:
        names = {m["name"] for m in _get(OLLAMA_URL + "/api/tags")["models"]}
    except OSError:
        pytest.skip(f"Ollama not reachable at {OLLAMA_URL}")
    if MODEL not in names:
        pytest.skip(f"model {MODEL} not present in Ollama")

    sys.path.insert(0, str(WORKER_DIR))
    try:
        from cardfactory_worker import gpu
        from cardfactory_worker.config import Config
    finally:
        sys.path.remove(str(WORKER_DIR))
    defaults = Config(server_url="x", token="x", worker_id="x")
    engine_vram = sum(int(m.get("size_vram") or 0) for m in _get(OLLAMA_URL + "/api/ps")["models"])
    state = gpu.check(
        card_name=os.environ.get("GPU_CARD"),
        min_free_vram_mb=defaults.min_free_vram_mb,
        max_gpu_use=defaults.max_gpu_use,
        engine_vram=engine_vram,
    )
    if not state.free:
        pytest.skip(f"GPU not free: {state.reason}")


# --- processes -------------------------------------------------------------


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class Stack:
    """Server + worker subprocesses sharing a temporary database."""

    def __init__(self, tmp: Path, lease_seconds: int, extra_env: dict | None = None):
        self.tmp = tmp
        self.db_path = tmp / "app.db"
        self.port = _free_port()
        self.url = f"http://127.0.0.1:{self.port}"
        self.token = secrets.token_urlsafe(24)
        self.env = {
            **os.environ,
            "APP_DB_PATH": str(self.db_path),
            "WORKER_TOKEN": self.token,
            "LEASE_SECONDS": str(lease_seconds),
            **(extra_env or {}),
        }
        self.server = None
        self.worker = None
        self.worker_runs = 0

    def _spawn(self, args, cwd, env, log_name):
        log = open(self.tmp / log_name, "ab")
        # Own process group: stopping it also stops children such as rocm-smi.
        return subprocess.Popen(args, cwd=cwd, env=env, stdout=log, stderr=subprocess.STDOUT, start_new_session=True)

    def start_server(self):
        self.server = self._spawn(
            [sys.executable, "-m", "uvicorn", "app.main:create_app", "--factory", "--port", str(self.port)],
            SERVER_DIR,
            self.env,
            "server.log",
        )
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            try:
                urllib.request.urlopen(self.url + "/health", timeout=1)
                return
            except OSError:
                time.sleep(0.2)
        raise RuntimeError("server did not start\n" + self.logs())

    def start_worker(self):
        self.worker_runs += 1
        env = {
            **self.env,
            "PYTHONPATH": str(WORKER_DIR),
            "CARDFACTORY_URL": self.url,
            "WORKER_ID": "e2e",
            "POLL_INTERVAL": "1",
            "ENGINE_URL": OLLAMA_URL,
        }
        self.worker = self._spawn([sys.executable, "-m", "cardfactory_worker"], SERVER_DIR, env, "worker.log")

    @staticmethod
    def _stop(proc, sig=signal.SIGTERM):
        if proc is None or proc.poll() is not None:
            return
        os.killpg(proc.pid, sig)
        try:
            proc.wait(10)
        except subprocess.TimeoutExpired:
            os.killpg(proc.pid, signal.SIGKILL)
            proc.wait(10)

    def kill_worker(self):
        """Simulated crash: no chance to report anything."""
        self._stop(self.worker, signal.SIGKILL)

    def close(self):
        self._stop(self.worker)
        self._stop(self.server)

    def db(self):
        conn = sqlite3.connect(self.db_path)
        conn.row_factory = sqlite3.Row
        return conn

    def job(self, job_id):
        with self.db() as conn:
            return conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()

    def enqueue_cli(self, request_file: Path) -> int:
        out = subprocess.run(
            [sys.executable, "-m", "app.cli", "enqueue", "--model", MODEL, "--request", str(request_file)],
            cwd=SERVER_DIR,
            env=self.env,
            capture_output=True,
            text=True,
            check=True,
        )
        return int(out.stdout)

    def wait_for(self, job_id, predicate, timeout, what):
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            row = self.job(job_id)
            if predicate(row):
                return row
            time.sleep(0.2)
        row = self.job(job_id)
        raise AssertionError(f"job {job_id} never {what} (status {row['status']})\n{self.logs()}")

    def logs(self) -> str:
        parts = []
        for name in ("server.log", "worker.log"):
            path = self.tmp / name
            if path.exists():
                parts.append(f"--- {name}\n{path.read_text(errors='replace')[-4000:]}")
        return "\n".join(parts)


@pytest.fixture
def stack_factory(tmp_path):
    stacks = []

    def make(lease_seconds=600, extra_env=None):
        stack = Stack(tmp_path, lease_seconds, extra_env)
        stacks.append(stack)
        stack.start_server()
        return stack

    yield make
    for s in stacks:
        s.close()


# --- checks ----------------------------------------------------------------


def check_cards(content: str) -> list[dict]:
    """The answer must follow the demo schema (checked by hand, no jsonschema dependency)."""
    data = json.loads(content)
    assert isinstance(data, dict) and isinstance(data.get("cards"), list) and data["cards"], data
    for card in data["cards"]:
        assert card["note_type"] in {"Basic", "Cloze"}, card
        for field in ("front", "back", "source_excerpt"):
            assert isinstance(card[field], str), card
        assert isinstance(card["importance"], int) and 1 <= card["importance"] <= 5, card
        if card["note_type"] == "Cloze":
            assert "{{c1::" in card["front"], card
    return data["cards"]


def report(label, raw):
    r = ollama.parse_response(raw)
    print(
        f"\n[e2e] {label}: {r.duration_ms} ms, prompt {r.prompt_tokens} tokens,"
        f" output {r.output_tokens} tokens, stop={r.done_reason}"
    )
    return r


# --- scenarios -------------------------------------------------------------


def test_generate_job_end_to_end(stack_factory):
    stack = stack_factory()
    job_id = stack.enqueue_cli(DEMO)
    stack.start_worker()

    row = stack.wait_for(job_id, lambda r: r["status"] in ("done", "failed"), JOB_TIMEOUT, "finished")
    assert row["status"] == "done", f"{row['error']}\n{stack.logs()}"
    assert row["attempts"] == 1

    r = report("demo generate", json.loads(row["result_json"]))
    cards = check_cards(r.content)
    print(f"[e2e] {len(cards)} cards: " + "; ".join(c["front"][:60] for c in cards))

    with stack.db() as conn:
        ws = conn.execute("SELECT * FROM worker_status WHERE worker_id = 'e2e'").fetchone()
    # The last heartbeat may follow the generation closely, while GPU use is still
    # high: it can rightly report the card as busy, so only its presence is checked.
    assert ws is not None and ws["gpu_free"] in (0, 1)
    assert MODEL in json.loads(ws["models_json"])


def test_job_survives_worker_crash(stack_factory, tmp_path):
    """Worker killed mid-generation → lease expires → second worker run finishes the job."""
    lease_seconds = 5
    stack = stack_factory(lease_seconds=lease_seconds)

    # A long answer, so the worker is still generating when it is killed.
    demo = LLMRequest.model_validate_json(DEMO.read_text())
    long_request = demo.model_copy(
        update={
            "messages": [
                demo.messages[0],
                Message(
                    role="user",
                    content="Rédige 40 cartes détaillées et variées sur la biologie cellulaire"
                    " (organites, membranes, division cellulaire, ADN).",
                ),
            ],
            "max_tokens": 4000,
        }
    )
    request_file = tmp_path / "long.json"
    request_file.write_text(long_request.model_dump_json())
    job_id = stack.enqueue_cli(request_file)

    stack.start_worker()
    stack.wait_for(job_id, lambda r: r["status"] == "leased", 60, "leased")
    time.sleep(3)  # let Ollama start generating
    assert stack.job(job_id)["status"] == "leased", "generation finished before the crash: make it longer"
    stack.kill_worker()

    # Requeuing is lazy (done at the next lease): the job stays leased, with an expired lease.
    time.sleep(lease_seconds + 1)
    row = stack.job(job_id)
    assert (row["status"], row["attempts"]) == ("leased", 1)
    assert row["lease_until"] < time.time()

    stack.start_worker()
    row = stack.wait_for(job_id, lambda r: r["status"] in ("done", "failed"), JOB_TIMEOUT, "finished")
    assert row["status"] == "done", f"{row['error']}\n{stack.logs()}"
    assert row["attempts"] == 2
    assert row["error"] is None  # cleared by the successful result
    check_cards(report("after crash", json.loads(row["result_json"])).content)


PIPELINE_PROFILE = """name: e2e
deck: E2E
language: en
goal: A pilot who must fly carrier recoveries by the book.
strategy: two_pass
tags: [e2e]
min_importance: 3
max_cards_per_chunk: 8
"""


def test_pdf_to_card_drafts(stack_factory, tmp_path):
    """Whole pipeline: PDF upload → extraction → generation (two passes, real worker, real Ollama) → drafts."""
    import http.cookiejar

    from app.auth.passwords import hash_password
    from tests.anki_server import PASSWORD as SYNC_PASSWORD
    from tests.anki_server import USER as SYNC_USER
    from tests.anki_server import Desktop, SyncServer
    from tests.pdf_factory import PageSpec, build, to_bytes

    sync = SyncServer(tmp_path / "anki-sync")
    desktop = Desktop(tmp_path / "desktop" / "collection.anki2", sync.endpoint)
    desktop.add("Seed")
    desktop.sync()
    desktop.close()
    profiles_dir = tmp_path / "profiles"
    profiles_dir.mkdir()
    (profiles_dir / "e2e.yaml").write_text(PIPELINE_PROFILE, encoding="utf-8")
    password = "e2e-password-123"
    stack = stack_factory(extra_env={
        "APP_PASSWORD_HASH": hash_password(password, n=2**12),
        "SESSION_COOKIE_SECURE": "false",
        "FILES_DIR": str(tmp_path / "files"),
        "APP_COLLECTION_DIR": str(tmp_path / "app-collection"),
        "PROFILES_DIR": str(profiles_dir),
        "ANKI_SYNC_ENDPOINT": sync.endpoint,
        "ANKI_SYNC_USERNAME": SYNC_USER,
        "ANKI_SYNC_PASSWORD": SYNC_PASSWORD,
    })
    try:
        opener = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(http.cookiejar.CookieJar()))

        def api(method, path, body=None, raw_body=None, headers=None):
            data = raw_body if raw_body is not None else (None if body is None else json.dumps(body).encode())
            req = urllib.request.Request(stack.url + path, data=data, method=method,
                                         headers=headers or ({"Content-Type": "application/json"} if body else {}))
            with opener.open(req, timeout=30) as resp:
                text = resp.read()
                return json.loads(text) if text else None

        api("POST", "/api/auth/login", {"password": password})
        deadline = time.monotonic() + 60
        while api("GET", "/api/anki/status")["last_result"] is None:  # startup sync downloads the collection
            assert time.monotonic() < deadline, stack.logs()
            time.sleep(0.5)

        page = PageSpec()
        page.heading("1. Case I recovery", 18)
        page.text("Case I recovery is used when the ceiling is at least 3,000 ft and visibility at least 5 nm.")
        page.text("Aircraft enter the overhead pattern at 800 ft and break over the ship.")
        page.text("A wave-off is mandatory when the deck is fouled.", gap=8)
        boundary = "e2eboundary"
        pdf_bytes = to_bytes(build([page]))
        multipart = (f"--{boundary}\r\nContent-Disposition: form-data; name=\"file\"; filename=\"ops.pdf\"\r\n"
                     f"Content-Type: application/pdf\r\n\r\n").encode() + pdf_bytes + f"\r\n--{boundary}--\r\n".encode()
        doc = api("POST", "/api/documents", raw_body=multipart,
                  headers={"Content-Type": f"multipart/form-data; boundary={boundary}"})
        deadline = time.monotonic() + 60
        while api("GET", f"/api/documents/{doc['id']}")["status"] != "chunked":
            assert time.monotonic() < deadline, stack.logs()
            time.sleep(0.3)

        profile = next(p for p in api("GET", "/api/profiles") if p["name"] == "e2e")
        api("POST", f"/api/documents/{doc['id']}/generate", {"profile_id": profile["id"]})
        stack.start_worker()
        deadline = time.monotonic() + JOB_TIMEOUT * 2
        while (prog := api("GET", f"/api/documents/{doc['id']}/generation"))["status"] != "in_review":
            assert time.monotonic() < deadline, stack.logs()
            time.sleep(1)
        drafts = api("GET", f"/api/documents/{doc['id']}/drafts")
        print(f"\n[e2e] pipeline: {len(drafts)} drafts, jobs done {prog['jobs_done']}, failed {prog['jobs_failed']}")
        for d in drafts:
            print(f"[e2e]   [{d['importance']}] {d['note_type']}: {' | '.join(v for v in d['fields'].values() if v)}")
        assert prog["jobs_failed"] == 0 and drafts
        assert all(d["status"] == "to_review" and "e2e" in d["tags"].split() for d in drafts)
    finally:
        sync.stop()
