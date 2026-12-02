"""Similar cards: vectors computed through the queue, then compared (a fake engine: same words, same direction)."""

import json
import time
import zlib

import pytest

from app import anki_export, queue, similar
from app.config import Settings
from tests.conftest import AUTH
from tests.test_generation_api import app_client  # noqa: F401  (fixture)
from tests.test_anki_export import (  # noqa: F401  (fixtures)
    BASIC, NOW, add_document, anki_settings, bridge, desktop, server)

MODEL = "qwen3-embedding:4b"


def vector(text: str, size=similar.DIMENSIONS) -> list[float]:
    v = [0.0] * size
    for word in similar.re.findall(r"\w+", text.lower()):
        v[zlib.crc32(word.encode()) % size] += 1.0
    return v


def embed_all(conn, settings, rounds=20) -> int:
    """The worker's part: every batch until nothing is left; returns how many texts were embedded."""
    done = 0
    for _ in range(rounds):
        if not similar.next_batch(conn, settings, [MODEL], NOW):
            return done
        (job,) = queue.lease(conn, kinds=["embed"], models=[MODEL], max_jobs=5, now=NOW, lease_seconds=60, max_attempts=3)
        answer = {"embeddings": [vector(t) for t in job.request.inputs]}
        assert queue.complete(conn, job.id, answer, NOW, hooks={"embed": similar.handle_result}).status == "done"
        done += len(job.request.inputs)
    raise AssertionError("batches never end")


def card(front, back="answer", status="to_review", note_type="Basic"):
    names = ("Text", "Back Extra") if note_type == "Cloze" else ("Front", "Back")
    return (status, note_type, dict(zip(names, (front, back))))


def test_card_text():
    assert similar.card_text(["A {{c1::wave-off::hint}}  is\nmandatory", "", "Source — p. 3"]) == "A wave-off is mandatory"
    assert similar.card_text(["Q?", "- a\n- b", "Source"]) == "Q?\n- a - b"
    assert len(similar.card_text(["x" * 5000, "y"])) == similar.MAX_TEXT_CHARS
    assert " ".join(similar.strip_html("<style>.a{}</style>a<br>b <b>c</b>&amp;<img src=x>[sound:a.mp3]").split()) == "a b c&"


def test_close_cards_across_documents_whatever_their_state(db, settings):
    one, (a, b, c) = add_document(db, [card("When is a wave-off mandatory on deck?", "deck fouled", "rejected"),
                                       card("What is the pattern altitude?", "800 ft", "accepted"), card("Unrelated?", "nothing")])
    two, (d,) = add_document(db, [card("When is a wave-off {{c1::mandatory}} on deck?", "deck fouled", note_type="Cloze")],
                             deck="Two")
    assert similar.find_for_document(db, settings, two) == {}  # no vector yet
    assert embed_all(db, settings) == 3  # a and d have the same text once the cloze is filled in
    found = similar.find_for_document(db, settings, two)
    assert list(found) == [d]
    (match,) = found[d]
    assert (match["id"], match["state"], match["document_id"], match["score"]) == (a, "rejected", one, 1.0)
    assert match["text"].startswith("When is a wave-off mandatory") and match["document"] == "d.pdf"
    assert set(similar.find_for_document(db, settings, one)) == {a}
    off = settings.model_copy(update={"similar_cards": "off"})
    assert similar.find_for_document(db, off, two) == {} and not similar.next_batch(db, off, [MODEL], NOW)


def test_threshold(db, settings):
    _, (a, b) = add_document(db, [card("one two three four five six seven", "eight nine"), card("one two three four five six seven", "eight ten")])
    embed_all(db, settings)  # 8 words out of 9 in common: 0.889
    assert similar.find(db, settings, [a]) == {}
    assert a in similar.find(db, settings.model_copy(update={"similar_threshold": 85}), [a])


def test_an_edited_card_is_compared_again(app_client, db):
    from tests.test_anki_package import drafts, review
    from tests.test_generation_api import chunked_doc, profile_id, run_worker, single_cards

    doc = chunked_doc(app_client, sections=1)
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    run_worker(app_client, lambda stage: single_cards())
    settings = app_client.app.state.settings
    first, second = drafts(app_client, doc)[:2]
    embed_all(db, settings)
    assert app_client.get(f"/api/documents/{doc}/similar").json() == {}
    review(app_client, first)  # accepted as is: nothing to compute
    assert embed_all(db, settings) == 0
    name, other = list(first["fields"])[0], similar.card_text(list(second["fields"].values()))
    review(app_client, first, "edit", fields={name: other.split("\n")[0], list(first["fields"])[1]: (other + "\n").split("\n")[1] or "x"})
    assert db.execute("SELECT text_hash FROM card_drafts WHERE id = ?", (first["id"],)).fetchone()[0] is None
    embed_all(db, settings.model_copy(update={"similar_threshold": 50}))
    listed = app_client.get(f"/api/documents/{doc}/similar").json()
    assert str(first["id"]) in listed
    assert app_client.get(f"/api/drafts/{first['id']}").json()["similar"] == listed[str(first["id"])]
    assert app_client.get("/api/documents/99/similar").status_code == 404


# --- the queue --------------------------------------------------------------------------------------


def lease(client, kinds="generate,ocr,embed", models=(MODEL,)):
    r = client.post(f"/api/worker/lease?kinds={kinds}", json={"worker_id": "w", "models": list(models)}, headers=AUTH)
    assert r.status_code == 200
    return r.json()["jobs"]


def test_batches_are_made_only_when_the_worker_can_and_has_nothing_else(client, db, settings):
    add_document(db, [card(f"Question number {i}?", f"answer {i}") for i in range(70)])
    assert lease(client, models=["qwen3.8:latest"]) == []  # the model is not installed
    assert lease(client, kinds="generate,ocr") == []  # a worker of version 0.2
    assert db.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 0
    (job,) = lease(client)
    assert job["request"]["path"] == "/api/embed" and job["request"]["body"]["dimensions"] == similar.DIMENSIONS
    assert job["request"]["body"]["options"]["num_ctx"] == similar.NUM_CTX and len(job["request"]["body"]["input"]) == 64
    assert lease(client) == []  # one batch at a time
    r = client.post(f"/api/worker/jobs/{job['id']}/result", headers=AUTH,
                    json={"embeddings": [vector(t) for t in job["request"]["body"]["input"]]})
    assert r.json() == {"accepted": True, "status": "done"}
    assert tuple(db.execute("SELECT payload_json, result_json FROM jobs").fetchone()) == ("{}", "{}")  # nothing heavy kept
    from tests.test_queue import add
    add(db)  # a generation goes before the remaining six texts
    assert [j["kind"] for j in lease(client, models=[MODEL, "qwen3.8:latest"])] == ["generate"]
    assert len(lease(client)[0]["request"]["body"]["input"]) == 6


@pytest.mark.parametrize("answer", [{}, {"embeddings": []}, {"embeddings": [[1.0, 2.0]]}, {"embeddings": [["a"] * 512]},
                                    {"embeddings": [[0.0] * 512]}])
def test_unusable_vectors_then_a_pause(db, settings, answer):
    add_document(db, [card("Q?")])
    assert similar.next_batch(db, settings, [MODEL], NOW)
    for status in ("pending", "pending", "failed"):
        (job,) = queue.lease(db, kinds=["embed"], models=None, max_jobs=1, now=NOW, lease_seconds=60, max_attempts=3)
        assert queue.complete(db, job.id, answer, NOW, hooks={"embed": similar.handle_result}).status == status
    assert db.execute("SELECT COUNT(*) FROM embeddings").fetchone()[0] == 0
    assert not similar.next_batch(db, settings, [MODEL], NOW + 60)  # not again at every poll
    assert similar.next_batch(db, settings, [MODEL], NOW + similar.RETRY_AFTER + 1)


def test_whole_vectors_are_shortened(db, settings):
    _, ids = add_document(db, [card("Q?")])
    similar.next_batch(db, settings, [MODEL], NOW)
    (job,) = queue.lease(db, kinds=["embed"], models=None, max_jobs=1, now=NOW, lease_seconds=60, max_attempts=3)
    queue.complete(db, job.id, {"embeddings": [[1.0] * 2560]}, NOW, hooks={"embed": similar.handle_result})
    assert db.execute("SELECT length(vector) FROM embeddings").fetchone()[0] == 2 * similar.DIMENSIONS


def test_prune(db, settings):
    doc, ids = add_document(db, [card("Q1?"), card("Q2?")])
    embed_all(db, settings)
    assert similar.prune(db, settings) == 0
    db.execute("UPDATE card_drafts SET fields_json = ?, text_hash = NULL WHERE id = ?", (json.dumps({"Front": "New?", "Back": "x"}), ids[0]))
    assert similar.prune(db, settings) == 1
    assert similar.prune(db, settings.model_copy(update={"embedding_model": "other"})) == 1


# --- the user's Anki collection ------------------------------------------------------------------------


def test_notes_of_the_collection(db, bridge, desktop):  # noqa: F811
    settings: Settings = bridge.settings
    similar.install_hooks(bridge, settings)
    note = desktop.col.new_note(desktop.col.models.by_name("Basic"))
    note["Front"], note["Back"] = "Which <b>calls</b>? (2)", "<ul><li>Joker</li><li>Bingo</li></ul>"
    desktop.col.add_note(note, desktop.col.decks.id("Mine::Radio"))
    desktop.sync()
    bridge.sync()
    doc, (mine,) = add_document(db, [BASIC])
    embed_all(db, settings)
    (match,) = similar.find(db, settings, [mine])[mine]
    assert (match["kind"], match["state"], match["deck"], match["document"]) == ("note", "anki", "Mine::Radio", None)
    assert match["text"] == "Which calls? (2)\nJoker Bingo"

    # the card itself, once in Anki, is not its own duplicate
    before = db.execute("SELECT COUNT(*) FROM anki_notes").fetchone()[0]
    anki_export.send_document(db, bridge, doc, NOW)
    embed_all(db, settings)
    assert db.execute("SELECT COUNT(*) FROM anki_notes").fetchone()[0] == before + 1
    assert [m["id"] for m in similar.find(db, settings, [mine])[mine]] == [match["id"]]

    # changed, then deleted in Anki
    desktop.sync()
    time.sleep(1.1)  # a change too close to the last sync is not pushed, and notes are dated to the second
    n = desktop.col.get_note(match["id"])
    n["Front"], n["Back"] = "Something else entirely", "indeed"
    desktop.col.update_note(n)
    desktop.sync(), bridge.sync()
    embed_all(db, settings)
    assert similar.find(db, settings, [mine]) == {}
    time.sleep(1.1)
    desktop.col.remove_notes([match["id"]])
    desktop.sync(), bridge.sync()
    assert db.execute("SELECT COUNT(*) FROM anki_notes WHERE note_id = ?", (match["id"],)).fetchone()[0] == 0


def test_a_failure_never_breaks_the_sync(db, bridge, monkeypatch):  # noqa: F811
    similar.install_hooks(bridge, bridge.settings)
    monkeypatch.setattr(similar, "refresh_notes", lambda *a: 1 / 0)
    assert bridge.sync().kind == "synced"
