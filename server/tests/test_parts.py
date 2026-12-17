"""Parts of a document: reviewed and generated again one by one."""

import pytest
from tests.test_changes import Api, api  # noqa: F401
from tests.test_generation_api import (app_client, cards_for_facts, facts_answer, profile_id,  # noqa: F401
                                       run_worker, single_cards)

pytestmark = pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0


def test_parts_are_listed_with_their_cards(api):  # noqa: F811
    parts = api.get("/parts")
    assert [(p["no"], p["name"], p["pages"], p["chunks"]) for p in parts] == [
        (0, "1. Part A", [1, 1], 1), (1, "2. Part B", [2, 2], 1), (2, "3. Part C", [3, 3], 1)]
    assert parts[0]["cards"] == {"to_review": 3} and parts[0]["replace"] == 3 and parts[0]["busy"] == 0

    r = api.get("/review?status=to_review&part=1")
    assert r["part"] == "2. Part B" and len(r["drafts"]) == 3 and r["counts"] == {"to_review": 3}
    assert {d["part_no"] for d in r["drafts"]} == {1} and {d["part"] for d in r["drafts"]} == {"2. Part B"}


def test_generating_a_part_again(api, db):  # noqa: F811
    kept, rejected, waiting = api.cards(2)
    api.decide(kept, "accept")
    api.decide(rejected, "reject")
    others = api.cards(1) + api.cards(3)
    path = "parts/1/regenerate"
    assert api.post(path, replace=3).status_code == 409  # the user saw another number
    assert api.post(path, replace=1, profile_id=999).status_code == 409
    r = api.post(path, replace=1, profile_id=profile_id(api.client, "two"))
    assert r.status_code == 200 and (r.json()["jobs"], r.json()["deleted"]) == (1, 1)
    assert api.get()["status"] == "generating" and api.get("/parts")[1]["busy"] == 1
    assert api.post("parts/1/regenerate", replace=0).status_code == 409  # this part is already being generated

    answers = {"facts": facts_answer(), "cards": cards_for_facts()}
    assert [s for s, _ in run_worker(api.client, answers.__getitem__)] == ["facts", "cards"]  # the other profile
    assert api.get()["status"] == "in_review"
    assert api.cards(1) + api.cards(3) == others
    part = api.cards(2)
    assert [d["id"] for d in part[:2]] == [kept["id"], rejected["id"]] and len(part) == 4
    assert min(d["id"] for d in part[2:]) > max(d["id"] for d in others + [waiting])
    assert waiting["id"] not in {d["id"] for d in api.cards()}
    assert db.execute("SELECT profile_id FROM documents").fetchone()[0] == profile_id(api.client, "one")


def test_an_unknown_part(api):  # noqa: F811
    assert api.post("parts/7/regenerate", replace=0).status_code == 409
