"""Adapter test against the local Ollama (skipped when it is not running).

Run with:  pytest -m ollama   (OLLAMA_URL and OLLAMA_TEST_MODEL can override the defaults)
"""

import json
import os
import urllib.error
import urllib.request

import pytest

from app.llm import ollama
from app.llm.request import LLMRequest

OLLAMA_URL = os.environ.get("OLLAMA_URL", "http://127.0.0.1:11434")
MODEL = os.environ.get("OLLAMA_TEST_MODEL", "qwen3.8:latest")

pytestmark = pytest.mark.ollama


def call_raw(http, timeout=1200):
    req = urllib.request.Request(
        OLLAMA_URL + http["path"],
        data=json.dumps(http["body"]).encode(),
        method=http["method"],
        headers={"Content-Type": "application/json"},
    )
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read())


@pytest.fixture(scope="module", autouse=True)
def require_ollama():
    try:
        with urllib.request.urlopen(OLLAMA_URL + "/api/tags", timeout=2) as resp:
            names = {m["name"] for m in json.loads(resp.read())["models"]}
    except (urllib.error.URLError, OSError):
        pytest.skip(f"Ollama not reachable at {OLLAMA_URL}")
    if MODEL not in names:
        pytest.skip(f"model {MODEL} not present in Ollama")


def test_schema_constrained_answer():
    schema = {
        "type": "object",
        "properties": {
            "capital": {"type": "string"},
            "population_millions": {"type": "number"},
        },
        "required": ["capital", "population_millions"],
    }
    req = LLMRequest(
        messages=[{"role": "user", "content": "Quelle est la capitale de la France et sa population ?"}],
        output_schema=schema,
        num_ctx=4096,
        temperature=0.2,
        think=False,
        max_tokens=200,
    )
    raw = call_raw(ollama.to_http(MODEL, req))
    parsed = ollama.parse_response(raw)
    data = json.loads(parsed.content)
    assert set(data) >= {"capital", "population_millions"}
    assert "paris" in data["capital"].lower()
    assert parsed.output_tokens and parsed.output_tokens <= 200


@pytest.mark.parametrize("strategy", ["single", "two_pass"])
def test_generation_strategies_against_ollama(strategy):
    from app.pipeline import generation as g
    from tests.gen_helpers import NOTE_TYPES, spec

    text = (
        "Case I recovery is used when the ceiling is at least 3,000 ft and visibility at least 5 nm. "
        "Aircraft enter the overhead pattern at 800 ft and break over the ship at an interval of 15 to 20 seconds. "
        "A wave-off is mandatory when the deck is fouled. After a bolter, the pilot climbs straight ahead "
        "to 600 ft and turns downwind when directed."
    )
    chunk = g.ChunkInput(1, text, "Recovery › Case I", 1, 1, "Carrier Ops test")

    def call(request):
        return call_raw(ollama.to_http(MODEL, request))

    result = g.run_direct(chunk, spec(strategy=strategy), NOTE_TYPES, strategy, call,
                          g.GenParams(MODEL, 16384, 4096, 8192))
    drafts = result.outcome.drafts
    print(f"\n[{strategy}] {len(drafts)} cards in {result.seconds}s, dropped: {result.outcome.summary()}")
    assert drafts, "no card generated"
    assert sum(d.excerpt_found for d in drafts) >= len(drafts) // 2
