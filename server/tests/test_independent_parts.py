"""Parts prepared, generated and reviewed one by one (app/parts.py): strict borders, a lock per part."""

import json

import pytest
from tests.conftest import AUTH
from tests.gen_helpers import raw
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_changes import Api
from tests.test_generation_api import app_client, profile_id, run_worker, single_cards  # noqa: F401

pytestmark = pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0


class Doc(Api):
    """A document of 3 parts, one per page (a level-1 heading each), not generated yet."""

    def __init__(self, client, pages=None):  # noqa: D107 - Api's set-up generates: not here
        self.client = client
        pages = pages or [PageSpec().heading(f"{i}. Part {'ABC'[i - 1]}", 16).paragraph(8, tag=f"P{i}") for i in (1, 2, 3)]
        self.id = client.post("/api/documents", files={"file": ("ops.pdf", to_bytes(build(pages)), "application/pdf")}).json()["id"]
        self.extract()

    def parts(self):
        return self.get("/parts")

    def states(self):
        return [p["state"] for p in self.parts()]

    def generate(self, no, **body):
        return self.post(f"parts/{no}/generate", **{"replace": 0, **body})

    def rules(self, **rules):
        return self.client.put(f"/api/documents/{self.id}/preparation", json=rules)

    def heading_y(self, page):
        layout = self.client.get(f"/api/documents/{self.id}/layout").json()
        return layout["pages"][page - 1]["parts"][0]["y"]


def test_a_new_document_has_strict_parts_ready_to_generate(app_client):  # noqa: F811
    d = Doc(app_client)
    layout = app_client.get(f"/api/documents/{d.id}/layout").json()
    assert layout["rules"]["strict_parts"] is True and layout["strict_parts"] is True
    assert [p["pages"] for p in layout["parts"]] == [[1, 1], [2, 2], [3, 3]]
    parts = d.parts()
    assert [(p["no"], p["name"], p["pages"], p["state"]) for p in parts] == [
        (0, "1. Part A", [1, 1], "ready"), (1, "2. Part B", [2, 2], "ready"), (2, "3. Part C", [3, 3], "ready")]


def test_generate_one_part_while_preparing_another(app_client):  # noqa: F811
    d = Doc(app_client)
    one = profile_id(app_client, "one")
    assert d.generate(0).status_code == 409  # the first generation needs a profile
    r = d.generate(0, profile_id=one, deck="Cours")
    assert r.status_code == 200 and r.json()["jobs"] == 1, r.text
    doc = d.get()
    assert (doc["status"], doc["deck"]) == ("generating", "Cours")
    assert d.states() == ["generating", "ready", "ready"]
    assert d.generate(0).status_code == 409  # already being generated
    first = d.chunks()[1]

    # part C changes meanwhile; part A's pages (and the page next to it) stay locked
    assert d.rules(pages={"3": "exclude"}).status_code == 200
    d.extract()
    assert d.get()["status"] == "generating" and d.chunks()[1] == first
    r = d.rules(pages={"3": "exclude", "1": "exclude"})
    assert r.status_code == 409 and "« 1. Part A »" in r.json()["detail"]
    layout = app_client.get(f"/api/documents/{d.id}/layout").json()
    assert layout["locked"] is None and set(layout["busy_pages"]) == {"0", "1", "2"}
    assert d.generate(1).status_code == 200  # another part, at the same time

    assert [s for s, _ in run_worker(app_client, lambda stage: single_cards())] == ["single", "single"]
    assert d.get()["status"] == "in_review"
    assert d.states() == ["review", "review"]  # page 3 excluded: part C (a heading's) is gone with its text


def test_merging_and_cutting_again_after_the_generation(app_client):  # noqa: F811
    d = Doc(app_client)
    for no in (0, 1, 2):
        assert d.generate(no, profile_id=profile_id(app_client, "one")).status_code == 200
    run_worker(app_client, lambda stage: single_cards())
    kept = d.cards(2)[0]
    d.decide(kept, "accept")
    before = d.chunks()
    # merged: the chunks were already apart (two headings), they only change part
    merge = [{"page": 2, "y": d.heading_y(2), "cut": False}]
    assert d.rules(cuts=merge).status_code == 200
    d.extract()
    parts = d.parts()
    assert [(p["name"], p["pages"], p["state"]) for p in parts] == [("1. Part A", [1, 2], "review"), ("3. Part C", [3, 3], "review")]
    assert d.chunks() == before and len(d.cards()) == 9
    assert d.generate(0).status_code == 409  # nothing to generate
    # cut in the middle of page 2: its chunk is cut in two; its cards not reviewed go at the next generation, not the kept one
    layout = app_client.get(f"/api/documents/{d.id}/layout").json()
    lines = [x for x in layout["pages"][1]["lines"] if x["decision"] == "kept"]
    middle = (lines[len(lines) // 2]["y0"] + lines[len(lines) // 2]["y1"]) / 2
    assert d.rules(cuts=[*merge, {"page": 2, "y": middle, "cut": True, "name": "B, suite"}]).status_code == 200
    d.extract()
    parts = d.parts()
    assert [p["name"] for p in parts] == ["1. Part A", "B, suite", "3. Part C"]
    # page 2 is shared: the 2 cards not reviewed of its old chunk count for both parts; part A loses page 1's too (its
    # chunk took the top of page 2)
    assert [(p["state"], p["replace_gone"]) for p in parts][:2] == [("changed", 5), ("changed", 2)]
    assert d.generate(0, replace=2).status_code == 409  # the user saw another number
    r = d.generate(0, replace=5)
    assert r.status_code == 200 and r.json()["deleted"] == 5
    assert d.generate(1, replace=0).status_code == 200  # the same cards: already deleted
    run_worker(app_client, lambda stage: single_cards())
    assert kept["id"] in [c["id"] for c in d.cards()]  # reviewed: never lost
    assert [p["state"] for p in d.parts()] == ["review", "review", "review"]


def test_a_scan_is_cut_before_its_pages_are_read(app_client):  # noqa: F811
    from tests.test_reading import scanned

    doc = scanned(app_client, 6)
    d = Doc.__new__(Doc)
    d.client, d.id = app_client, doc
    cuts = [{"page": 3, "y": 0, "cut": True, "name": "B"}, {"page": 5, "y": 0, "cut": True, "name": "C"}]
    assert d.rules(cuts=cuts, strict_parts=True).status_code == 200
    d.extract()
    parts = d.parts()
    assert [(p["name"], p["pages"], p["to_read"], p["state"]) for p in parts][1:] == [
        ("B", [3, 4], 2, "prepare"), ("C", [5, 6], 2, "prepare")]
    assert parts[0]["pages"] == [1, 2] and parts[0]["to_read"] == 2

    # a reading that failed: its part says where (the card leads to it)
    from tests.test_reading import answer, lease
    app_client.post(f"/api/documents/{doc}/reading", json={"pages": [4]})
    for _ in range(3):
        answer(app_client, lease(app_client)[0], "not json")
    assert [p["read_failed"] for p in d.parts()] == [[], [4], []]


def test_validating_the_texts_of_one_part(app_client, db):  # noqa: F811
    from tests.test_reading import answer, lease, scanned

    doc = scanned(app_client, 4)
    app_client.post(f"/api/documents/{doc}/reading", json={})
    for job in lease(app_client):
        answer(app_client, job, {"blocks": [{"type": "paragraph", "level": 0, "text": f"Page {job['id']}."}]})
    r = app_client.post(f"/api/documents/{doc}/reading/validate?first=2&last=3")
    assert r.json()["validated"] == 2
    assert [v for (v,) in db.execute("SELECT validated FROM page_texts ORDER BY page_no")] == [0, 1, 1, 0]


def test_a_document_from_before_keeps_one_generation_at_a_time(app_client, db):  # noqa: F811
    d = Doc(app_client)
    db.execute("UPDATE documents SET prep_rules_json = NULL WHERE id = ?", (d.id,))
    assert d.generate(0, profile_id=profile_id(app_client, "one")).status_code == 200
    r = d.generate(1)
    assert r.status_code == 409 and "en cours" in r.json()["detail"]
    assert d.rules(pages={"3": "exclude"}).status_code == 409  # the whole preparation is locked, as before


def test_a_chunk_gone_while_being_generated_has_its_jobs_closed(app_client, db):  # noqa: F811
    """Never expected through the API (its pages are locked): the defence of documents._replace_chunks."""
    d = Doc(app_client)
    d.generate(0, profile_id=profile_id(app_client, "one"))
    job = db.execute("SELECT id FROM jobs WHERE status = 'pending'").fetchone()[0]
    rules = {"pages": {"1": "exclude"}, "zones": [], "strict_parts": True}
    db.execute("UPDATE documents SET prep_rules_json = ?, status = 'uploaded' WHERE id = ?", (json.dumps(rules), d.id))
    d.extract()
    assert tuple(db.execute("SELECT status, error FROM jobs WHERE id = ?", (job,)).fetchone()) == (
        "done", "texte modifié pendant la génération")
    assert d.get()["status"] != "generating"
    late = app_client.post(f"/api/worker/jobs/{job}/result", json=raw("{}"), headers=AUTH)
    assert late.status_code in (200, 404, 409)


def test_the_documents_list_counts_the_parts(app_client, db):  # noqa: F811
    d = Doc(app_client)
    d.generate(0, profile_id=profile_id(app_client, "one"))
    run_worker(app_client, lambda stage: single_cards())
    for card in d.cards(1):
        d.decide(card, "accept")
    db.execute("UPDATE card_drafts SET anki_state = 'synced' WHERE status = 'accepted'")
    db.execute("DELETE FROM card_drafts WHERE status = 'to_review'")
    doc = app_client.get("/api/documents").json()[0]
    assert (doc["part_count"], doc["parts_in_anki"], doc["strict_parts"]) == (3, 1, True)
