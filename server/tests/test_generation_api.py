import pytest
from fastapi.testclient import TestClient

from app import profiles
from app.anki_bridge.bridge import Deck, Snapshot
from app.config import Settings
from app.main import create_app
from pydantic import SecretStr

from tests.conftest import AUTH, PASSWORD
from app.anki_bridge.bridge import READY_MARKER
from tests.gen_helpers import NOTE_TYPES, pretend_downloaded, raw
from tests.pdf_factory import PageSpec, build, to_bytes

PROFILE = """name: {name}
deck: "Test::{name}"
language: en
goal: A pilot who must fly carrier recoveries by the book.
strategy: {strategy}
tags: [test]
min_importance: 3
"""


@pytest.fixture
def app_client(settings, tmp_path, clock):
    pdir = tmp_path / "profiles"
    pdir.mkdir()
    for name, strategy in (("one", "single"), ("two", "two_pass")):
        (pdir / f"{name}.yaml").write_text(PROFILE.format(name=name, strategy=strategy), encoding="utf-8")
    s = Settings(**{**settings.model_dump(), "profiles_dir": pdir})
    with TestClient(create_app(s)) as c:
        c.app.state.clock = clock
        pretend_downloaded(c.app.state.anki, Snapshot([Deck(1, "Default")], list(NOTE_TYPES)))
        assert c.post("/api/auth/login", json={"password": PASSWORD}).status_code == 204
        yield c


def profile_id(client, name):
    return next(p["id"] for p in client.get("/api/profiles").json() if p["name"] == name)


def chunked_doc(client, sections=2, tag="A"):
    page = PageSpec()
    for i in range(sections):
        page.heading(f"{i + 1}. Recovery {tag}{i}", 16).paragraph(4, tag=f"{tag}P{i}")
    doc = client.post("/api/documents", files={"file": ("ops.pdf", to_bytes(build([page])), "application/pdf")}).json()
    client.app.state.extractor.process_next()
    return doc["id"]


def single_cards(n=2):
    return raw({"Basic": [{"Front": f"Question {i}?", "Back": "answer", "importance": 4,
                           "source_excerpt": "Carrier landings demand precise airspeed control"} for i in range(n)],
                "Cloze": [{"Text": "A {{c1::wave-off}} is mandatory when the deck is fouled.", "Back Extra": "",
                           "importance": 5, "source_excerpt": "A wave-off is mandatory when the deck is fouled."}]})


def facts_answer(importances=(5, 4, 2)):
    return raw({"facts": [{"fact": f"Fact {i}", "kind": "rule", "importance": imp,
                           "source_excerpt": "A wave-off is mandatory when the deck is fouled."}
                          for i, imp in enumerate(importances)]})


def cards_for_facts():
    return raw({"Basic": [{"Front": "Q for fact 1?", "Back": "a", "fact": 1},
                          {"Front": "Q for fact 2?", "Back": "b", "fact": 2}], "Cloze": []})


def stage_of(job):
    props = job["request"]["body"]["format"]["properties"]
    if "facts" in props:
        return "facts"
    return "cards" if "fact" in props["cards"]["items"]["anyOf"][0]["properties"] else "single"


def run_worker(client, answer_for):
    """Fake worker: lease every job and answer it through the worker API."""
    answered = []
    while True:
        jobs = client.post("/api/worker/lease?max=5", json={"worker_id": "fake"}, headers=AUTH).json()["jobs"]
        if not jobs:
            return answered
        for job in jobs:
            stage = stage_of(job)
            r = client.post(f"/api/worker/jobs/{job['id']}/result", json=answer_for(stage), headers=AUTH)
            answered.append((stage, r.json()["status"]))


def test_single_strategy(app_client):
    doc = chunked_doc(app_client)
    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert r.status_code == 200, r.text
    chunks = len(app_client.get(f"/api/documents/{doc}/chunks").json())
    assert r.json()["jobs"] == chunks
    assert app_client.get(f"/api/documents/{doc}").json()["status"] == "generating"

    answered = run_worker(app_client, lambda stage: single_cards())
    assert answered == [("single", "done")] * chunks
    prog = app_client.get(f"/api/documents/{doc}/generation").json()
    assert prog["status"] == "in_review" and prog["drafts"] == 3 * chunks

    drafts = app_client.get(f"/api/documents/{doc}/drafts").json()
    cloze = next(d for d in drafts if d["note_type"] == "Cloze")
    assert cloze["excerpt_found"] is True and cloze["importance"] == 5
    assert cloze["tags"].split() == ["test", "src::" + cloze["tags"].split("src::")[1]]
    assert all(d["status"] == "to_review" for d in drafts)
    doc_row = app_client.get(f"/api/documents/{doc}").json()
    assert doc_row["status"] == "in_review"


def test_two_pass_chains_the_second_pass(app_client):
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    answers = {"facts": facts_answer(), "cards": cards_for_facts()}
    answered = run_worker(app_client, answers.__getitem__)
    chunks = len(app_client.get(f"/api/documents/{doc}/chunks").json())
    assert answered.count(("facts", "done")) == chunks and answered.count(("cards", "done")) == chunks
    drafts = app_client.get(f"/api/documents/{doc}/drafts").json()
    assert [d["fields"]["Front"] for d in drafts][:2] == ["Q for fact 1?", "Q for fact 2?"]
    assert [d["importance"] for d in drafts][:2] == [5, 4]  # from the facts
    assert app_client.get(f"/api/documents/{doc}/generation").json()["status"] == "in_review"


def test_progress_is_reported_per_chunk(app_client):
    doc = chunked_doc(app_client, sections=2)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    prog = lambda: app_client.get(f"/api/documents/{doc}/generation").json()  # noqa: E731
    total = prog()["chunks_total"]
    assert total >= 1
    assert prog()["chunks"] == {"done": 0, "running": 0, "waiting": total, "failed": 0, "not_started": 0}
    assert {w["stage"] for w in prog()["waiting"]} == {"facts"}

    [job] = app_client.post("/api/worker/lease?max=1", json={"worker_id": "w"}, headers=AUTH).json()["jobs"]
    p = prog()
    assert p["running"] == [{"chunk": 1, "stage": "facts", "attempt": 1}] and p["chunks"]["waiting"] == total - 1

    app_client.post(f"/api/worker/jobs/{job['id']}/result", json=facts_answer(), headers=AUTH)
    p = prog()  # chunk 1 now waits for its second pass
    assert p["running"] == [] and {"chunk": 1, "stage": "cards"} in p["waiting"]

    run_worker(app_client, {"facts": facts_answer(), "cards": cards_for_facts()}.__getitem__)
    assert prog()["chunks"]["done"] == total


def test_no_fact_above_the_threshold_ends_without_cards(app_client):
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    answered = run_worker(app_client, lambda stage: facts_answer((2, 1)))
    assert {s for s, _ in answered} == {"facts"}
    prog = app_client.get(f"/api/documents/{doc}/generation").json()
    assert (prog["status"], prog["drafts"]) == ("validated", 0)  # nothing to review


def test_unusable_answers_are_retried_then_failed(app_client, db):
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    answered = run_worker(app_client, lambda stage: raw("not json"))
    chunks = len(app_client.get(f"/api/documents/{doc}/chunks").json())
    assert sorted(s for _, s in answered) == sorted(["pending", "pending", "failed"] * chunks)
    prog = app_client.get(f"/api/documents/{doc}/generation").json()
    assert (prog["status"], prog["jobs_failed"], prog["drafts"]) == ("in_review", chunks, 0)
    assert "JSON" in db.execute("SELECT error FROM jobs WHERE status = 'failed' LIMIT 1").fetchone()[0]

    # retry-failed runs the first stage again for those chunks
    r = app_client.post(f"/api/documents/{doc}/retry-failed")
    assert r.json()["jobs"] == chunks
    run_worker(app_client, lambda stage: single_cards(1))
    prog = app_client.get(f"/api/documents/{doc}/generation").json()
    assert (prog["status"], prog["drafts"]) == ("in_review", 2 * chunks)
    assert app_client.post(f"/api/documents/{doc}/retry-failed").json()["jobs"] == 0


def test_refusals(app_client):
    one = profile_id(app_client, "one")
    assert app_client.post("/api/documents/99/generate", json={"profile_id": one}).status_code == 404
    doc = chunked_doc(app_client, sections=1)
    assert app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": 999}).status_code == 409
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": one})
    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": one})
    assert r.status_code == 409  # already generating

    other = chunked_doc(app_client, sections=1, tag="B")
    app_client.app.state.anki._snapshot = Snapshot([], [NOTE_TYPES[0]])  # no Cloze in the collection
    r = app_client.post(f"/api/documents/{other}/generate", json={"profile_id": one})
    assert r.status_code == 409 and "Cloze" in r.json()["detail"]
    bridge = app_client.app.state.anki
    bridge.settings = bridge.settings.model_copy(update={
        "anki_sync_endpoint": "http://127.0.0.1:9/", "anki_sync_username": "u", "anki_sync_password": SecretStr("p")})
    app_client.app.state.anki._snapshot = Snapshot([], [])
    r = app_client.post(f"/api/documents/{other}/generate", json={"profile_id": one})
    assert r.status_code == 409 and "synchro" in r.json()["detail"]
    # a copy that was never downloaded offers nothing, even with note types in it
    app_client.app.state.anki._snapshot = Snapshot([], list(NOTE_TYPES))
    (app_client.app.state.settings.app_collection_dir / READY_MARKER).unlink()
    r = app_client.post(f"/api/documents/{other}/generate", json={"profile_id": one})
    assert r.status_code == 409 and "téléchargée" in r.json()["detail"]


def test_document_not_chunked(app_client):
    doc = app_client.post("/api/documents", files={"file": ("x.pdf", b"%PDF-1.7 broken", "application/pdf")}).json()
    r = app_client.post(f"/api/documents/{doc['id']}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert r.status_code == 409


def test_lease_expiry_failure_is_seen_on_read(app_client, clock):
    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    for _ in range(3):  # three leases that expire
        app_client.post("/api/worker/lease?max=10", json={"worker_id": "w"}, headers=AUTH)
        clock.advance(601)
    app_client.post("/api/worker/lease?max=10", json={"worker_id": "w"}, headers=AUTH)  # requeue → failed
    assert app_client.get(f"/api/documents/{doc}/generation").json()["status"] == "in_review"


def test_profiles_listed(app_client):
    names = {p["name"]: p for p in app_client.get("/api/profiles").json()}
    assert names["one"]["strategy"] == "single" and names["two"]["deck"] == "Test::two"


# --- the deck -------------------------------------------------------------------------------


@pytest.mark.parametrize("template,title,path", [
    ("CardFactory", "Doc", "CardFactory"),
    ("Cours::{document}", "Les marées", "Cours::Les marées"),
    ("Cours::{document}", "Partie 1::Vent", "Cours::Partie 1 - Vent"),  # a title never adds levels
    (" Cours ::  :: Mer\x01 haute", "Doc", "Cours::Mer haute"),
])
def test_deck_path(template, title, path):
    assert profiles.deck_path(template, title) == path


def test_deck_path_refusals():
    for bad in ("", " :: ", "x" * 301):
        with pytest.raises(profiles.ProfileError):
            profiles.deck_path(bad, "Doc")


def test_deck_of_a_document(app_client):
    one = profile_id(app_client, "one")
    doc = chunked_doc(app_client, sections=1)
    patch = lambda **body: app_client.patch(f"/api/documents/{doc}", json=body)  # noqa: E731
    assert patch(deck="Trop tôt").status_code == 409
    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": one, "deck": "Mer:: {document}"})
    assert r.status_code == 200
    title = app_client.get(f"/api/documents/{doc}").json()["title"]
    assert app_client.get(f"/api/documents/{doc}").json()["deck"] == f"Mer::{title}"
    assert patch(deck=" Mer :: Marées ").json()["deck"] == "Mer::Marées"
    assert patch(title="Autre nom").json()["deck"] == "Mer::Marées"  # renaming does not move the cards
    assert patch(deck=" :: ").status_code == 422
    assert app_client.get("/api/documents").json()[0]["deck"] == "Mer::Marées"

    other = chunked_doc(app_client, sections=1, tag="B")  # nothing chosen: the profile's deck
    app_client.post(f"/api/documents/{other}/generate", json={"profile_id": one, "deck": " "})
    spec = next(p for p in app_client.get("/api/profiles").json() if p["id"] == one)
    assert app_client.get(f"/api/documents/{other}").json()["deck"] == spec["deck"]
