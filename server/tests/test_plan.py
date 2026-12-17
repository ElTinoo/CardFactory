"""The plan of the parts (docs/design.md §7): ranges of pages written by the user, the pages out of them kept aside."""

import pytest
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_generation_api import app_client, profile_id, run_worker, single_cards  # noqa: F401
from tests.test_independent_parts import Doc

pytestmark = pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0


def plan_doc(client):
    """8 pages, a level-1 heading on pages 1 and 5."""
    pages = [(PageSpec().heading(f"{n}. Chapitre", 16) if n in (1, 5) else PageSpec()).paragraph(6, tag=f"P{n}")
             for n in range(1, 9)]
    return Doc(client, pages)


# the plan "3-4 Météo, 5-6 Navigation": pages 1-2 and 7-8 are out of it
PLAN = {"auto_parts": False, "cuts": [
    {"page": 0, "y": 0, "name": "Hors plan, p. 1–2", "aside": True},
    {"page": 3, "y": 0, "cut": True, "name": "Météo"},
    {"page": 5, "y": 0, "cut": True, "name": "Navigation"},
    {"page": 7, "y": 0, "cut": True, "name": "Hors plan, p. 7–8", "aside": True}]}


def test_the_plan_of_the_parts(app_client):  # noqa: F811
    d = plan_doc(app_client)
    assert [p["pages"] for p in d.parts()] == [[1, 4], [5, 8]]  # the headings' parts
    assert d.rules(**PLAN).status_code == 200
    d.extract()
    layout = app_client.get(f"/api/documents/{d.id}/layout").json()
    assert layout["rules"]["auto_parts"] is False
    parts = d.parts()
    assert [(p["name"], p["pages"], p["aside"], p["state"]) for p in parts] == [
        ("Hors plan, p. 1–2", [1, 2], True, "aside"), ("Météo", [3, 4], False, "ready"),
        ("Navigation", [5, 6], False, "ready"), ("Hors plan, p. 7–8", [7, 8], True, "aside")]

    # "generate all" leaves the parts out of the plan alone; one of them is generated when asked for
    one = profile_id(app_client, "one")
    r = d.post("generate", profile_id=one)
    assert r.status_code == 200 and r.json()["jobs"] == 2 and r.json()["chunks_total"] == 2, r.text
    run_worker(app_client, lambda stage: single_cards())
    assert d.states() == ["aside", "review", "review", "aside"]
    listed = next(x for x in app_client.get("/api/documents").json() if x["id"] == d.id)
    assert listed["progress"] == {"prepare": 0, "ready": 0, "running": 0, "review": 2, "reviewed": 0, "anki": 0, "aside": 2}
    assert d.get("/generation")["changes"] is None  # nothing to update: the parts aside are not "changed"
    assert d.generate(3).status_code == 200
    run_worker(app_client, lambda stage: single_cards())
    assert d.states() == ["aside", "review", "review", "review"]  # generated: a part like the others now

    # back in the plan, the first part is generated with the next update
    assert d.rules(**{**PLAN, "cuts": [{**PLAN["cuts"][0], "aside": False}, *PLAN["cuts"][1:]]}).status_code == 200
    d.extract()
    assert d.get("/generation")["changes"]["chunks"] == 1
    assert d.states()[0] == "ready"  # never generated: to generate, like an update would


def test_auto_parts_kept_when_not_said(app_client):  # noqa: F811
    d = plan_doc(app_client)
    assert d.rules(auto_parts=False).status_code == 200
    d.extract()
    assert [p["pages"] for p in d.parts()] == [[1, 8]]
    assert d.rules(pages={"8": "exclude"}).status_code == 200  # auto_parts not sent: unchanged
    d.extract()
    assert [p["pages"] for p in d.parts()] == [[1, 8]]
    assert d.rules(auto_parts=True).status_code == 200
    d.extract()
    assert len(d.parts()) == 2
