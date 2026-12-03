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
from tests.test_generation_api import app_client  # noqa: F401  (fixture)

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


@pytest.mark.parametrize("scanned", [False, True])
def test_the_labels_of_a_drawn_figure_are_covered(app_client, scanned):
    """Every label found and entirely hidden, with the PDF's text and on a photo; a title and graduations are left visible."""
    import pymupdf

    from tests.test_documents_api import extract_all
    from tests.test_reading import answer, lease, upload_images

    pdf = pymupdf.open()
    page = pdf.new_page(width=600, height=400)
    page.draw_polyline([(120, 290), (300, 60), (300, 290), (120, 290)], width=2)
    page.draw_polyline([(312, 70), (312, 290), (480, 290), (312, 70)], width=2)
    page.draw_line((306, 40), (306, 320), width=5)
    page.draw_bezier((80, 320), (160, 380), (450, 380), (530, 320), width=2)
    page.draw_line((80, 320), (530, 320), width=2)
    names = {"Foc": (200, 240), "Grand-voile": (335, 240), "Mât": (320, 50), "Bôme": (400, 310), "Coque": (270, 350), "Gouvernail": (500, 375)}
    for name, at in names.items():
        page.insert_text(at, name, fontsize=13)
    page.insert_text((20, 25), "Figure 3 : le voilier", fontsize=13)
    truth = {n: page.search_for(n)[0] for n in names}
    if scanned:
        doc = upload_images(app_client, page.get_pixmap(dpi=150).tobytes("png")).json()["id"]
    else:
        doc = app_client.post("/api/documents", files={"file": ("f.pdf", pdf.tobytes(), "application/pdf")}).json()["id"]
    extract_all(app_client)
    size = app_client.get(f"/api/documents/{doc}/layout").json()["pages"][0]
    app_client.post(f"/api/documents/{doc}/occlusions", json={"page": 1, "x0": 0, "y0": 0, "x1": size["width"], "y1": size["height"]})
    job, = lease(app_client)
    job["request"]["body"]["model"] = MODEL
    assert answer_raw(app_client, job).json()["status"] == "done"
    figure = app_client.get(f"/api/documents/{doc}/reading").json()["occlusions"][0]
    print(figure["title"], figure["masks"])
    masks = {m["label"]: m for m in figure["masks"]}
    assert set(masks) == set(names)
    for name, box in truth.items():
        m = masks[name]
        assert m["x0"] * 600 <= box.x0 + 1 and m["x1"] * 600 >= box.x1 - 1, name
        assert m["y0"] * 400 <= box.y0 + 5 and m["y1"] * 400 >= box.y1 - 5, name  # the box includes the line spacing


def answer_raw(client, job):
    from tests.test_generation_api import AUTH
    return client.post(f"/api/worker/jobs/{job['id']}/result", json=call_raw(job["request"]), headers=AUTH)
