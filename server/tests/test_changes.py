"""The preparation changed after the generation: which cards stay, which chunks are generated."""

import pytest

from tests.gen_helpers import raw
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_generation_api import app_client, profile_id, run_worker, single_cards  # noqa: F401

pytestmark = pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0


@pytest.fixture
def api(app_client):  # noqa: F811
    return Api(app_client)


class Api:
    """A document of 3 chunks, one per page, with 3 cards each."""

    def __init__(self, client):
        self.client = client
        pages = [PageSpec().heading(f"{i}. Part {'ABC'[i - 1]}", 16).paragraph(8, tag=f"P{i}") for i in (1, 2, 3)]
        self.id = client.post("/api/documents", files={"file": ("ops.pdf", to_bytes(build(pages)), "application/pdf")}).json()["id"]
        self.extract()
        self.post("reextract", target_tokens=400)
        self.extract()
        self.generated = self.chunks()
        assert list(self.generated) == [1, 2, 3] and len(self.get("/chunks")) == 3
        assert self.post("generate", profile_id=profile_id(client, "one")).status_code == 200
        run_worker(client, lambda stage: single_cards())

    def extract(self):
        while self.client.app.state.extractor.process_next() is not None:
            pass

    def get(self, path=""):
        return self.client.get(f"/api/documents/{self.id}{path}").json()

    def post(self, path, **body):
        return self.client.post(f"/api/documents/{self.id}/{path}", json=body)

    def prepare(self, **pages):
        r = self.client.put(f"/api/documents/{self.id}/preparation", json={"pages": {k[1:]: v for k, v in pages.items()}})
        assert r.status_code == 200, r.text
        self.extract()

    def chunks(self):
        return {c["page_start"]: c["id"] for c in self.get("/chunks")}

    def cards(self, page=None):
        return [d for d in self.get("/review")["drafts"] if page in (None, d["pages"][0])]

    def decide(self, card, action):
        assert self.client.patch(f"/api/drafts/{card['id']}", json={"action": action}).status_code == 200

    def changes(self):
        return self.get("/generation")["changes"]


def test_chunking_again_without_change_keeps_everything(api):
    before = api.cards()
    assert len(before) == 9 and api.changes() is None
    api.post("reextract")
    api.extract()
    assert api.chunks() == api.generated and api.cards() == before
    assert api.get()["status"] == "in_review" and api.changes() is None
    assert api.post("generate-changes", replace=0).status_code == 409  # nothing to do


def test_an_excluded_page_loses_nothing_before_the_confirmation(api):
    kept, rejected, waiting = api.cards(2)
    api.decide(kept, "accept")
    api.decide(rejected, "reject")
    api.prepare(p2="exclude")
    assert api.chunks() == {1: api.generated[1], 3: api.generated[3]}
    assert len(api.cards()) == 9 and [d["passage_gone"] for d in api.cards(2)] == [True] * 3
    assert api.changes() == {"chunks": 0, "replaced": 1, "kept": 2}
    assert api.get("/chunks") and [d["chunk_count"] for d in api.client.get("/api/documents").json()] == [2]

    # changed one's mind: the same chunk is back, with its cards
    api.prepare()
    assert api.chunks() == api.generated and api.changes() is None
    assert [d["status"] for d in api.cards(2)] == ["accepted", "rejected", "to_review"]

    api.prepare(p2="exclude")
    assert api.post("generate-changes", replace=0).status_code == 409  # not the number the user was shown
    assert len(api.cards()) == 9
    r = api.post("generate-changes", replace=1)
    assert r.status_code == 200 and (r.json()["jobs"], r.json()["deleted"]) == (0, 1)
    assert [d["id"] for d in api.cards(2)] == [kept["id"], rejected["id"]]
    assert len(api.cards()) == 8 and api.changes() is None

    # its cards were deleted: the same text is now to generate again, and no id is given twice
    api.prepare()
    assert api.chunks()[2] != api.generated[2] and api.changes() == {"chunks": 1, "replaced": 0, "kept": 2}
    assert api.post("generate-changes", replace=0).json()["jobs"] == 1
    run_worker(api.client, lambda stage: single_cards())
    assert len(api.cards(2)) == 5 and waiting["id"] not in {d["id"] for d in api.cards()}


def test_the_id_of_a_deleted_card_is_not_given_again(api):
    last = api.cards(3)[-1]["id"]
    api.prepare(p3="exclude")
    api.post("generate-changes", replace=3)
    api.prepare()
    api.post("generate-changes", replace=0)
    run_worker(api.client, lambda stage: single_cards())
    assert min(d["id"] for d in api.cards(3)) > last


def test_only_the_changed_chunk_is_generated(api):
    others = api.cards(1) + api.cards(3)
    line = next(x for x in api.get("/layout")["pages"][1]["lines"][3:] if x["decision"] == "kept")
    zone = {"page": 2, "mode": "exclude", **{k: line[k] for k in ("x0", "y0", "x1", "y1")}}
    api.client.put(f"/api/documents/{api.id}/preparation", json={"zones": [zone]})
    assert api.post("generate-changes", replace=3).status_code == 409  # being chunked
    api.extract()
    assert api.changes() == {"chunks": 1, "replaced": 3, "kept": 0}
    r = api.post("generate-changes", replace=3).json()
    assert (r["jobs"], r["deleted"]) == (1, 3) and api.get()["status"] == "generating"

    # meanwhile the text of its part cannot change (strict parts: only its pages, and the pages next to them, are locked)
    layout = api.get("/layout")
    assert layout["locked"] is None and set(layout["busy_pages"]) == {"1", "2", "3"}
    assert api.client.put(f"/api/documents/{api.id}/preparation", json={"pages": {}}).status_code == 409
    assert api.post("reextract").status_code == 409  # the chunk size: the whole document

    assert run_worker(api.client, lambda stage: single_cards(1)) == [("single", "done")]
    assert api.get()["status"] == "in_review" and api.changes() is None
    assert api.cards(1) + api.cards(3) == others and len(api.cards(2)) == 2


def test_cards_in_anki_do_not_move(api, db):
    for d in api.cards():
        api.decide(d, "accept")
    db.execute("UPDATE card_drafts SET anki_state = 'synced', anki_guid = 'g' || id")
    api.post("reextract")
    api.extract()
    assert api.get()["status"] == "in_anki"  # not "to review" again
    before = [tuple(r) for r in db.execute("SELECT id, anki_guid, fields_json, status FROM card_drafts ORDER BY id")]
    api.prepare(p1="exclude", p2="exclude")
    assert api.get()["status"] == "in_anki" and api.changes() is None
    assert [tuple(r) for r in db.execute("SELECT id, anki_guid, fields_json, status FROM card_drafts ORDER BY id")] == before


def test_a_failed_chunk_that_is_gone_is_forgotten(api, db):
    db.execute("DELETE FROM card_drafts WHERE chunk_id = ?", (api.generated[2],))
    db.execute("UPDATE jobs SET status = 'failed' WHERE chunk_id = ?", (api.generated[2],))
    for d in api.cards():
        api.decide(d, "accept")
    assert api.get()["status"] == "in_review"  # a chunk to retry
    api.prepare(p2="exclude")
    assert api.get()["status"] == "validated" and api.get("/generation")["chunks"]["failed"] == 0
    assert api.post("retry-failed").json()["jobs"] == 0


def test_a_document_that_gave_no_card_can_be_prepared_again(app_client):  # noqa: F811
    pages = [PageSpec().heading("1. Part", 16).paragraph(6, tag="X")]
    doc = app_client.post("/api/documents", files={"file": ("o.pdf", to_bytes(build(pages)), "application/pdf")}).json()["id"]
    app_client.app.state.extractor.process_next()
    app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "two")})
    run_worker(app_client, lambda stage: raw({"facts": []}))
    app_client.post(f"/api/documents/{doc}/reextract", json={"target_tokens": 300})
    app_client.app.state.extractor.process_next()
    assert app_client.get(f"/api/documents/{doc}").json()["status"] in ("validated", "in_review")


def test_deleting_a_document_with_retired_chunks(api, db):
    api.prepare(p1="exclude")
    assert api.client.delete(f"/api/documents/{api.id}").status_code == 204
    for table in ("chunks", "card_drafts", "jobs"):
        assert db.execute(f"SELECT COUNT(*) FROM {table} WHERE {'kind = ' + repr('generate') if table == 'jobs' else '1'}").fetchone()[0] == 0
