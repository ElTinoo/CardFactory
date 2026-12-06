"""Figures on cards: the model says which described figure a card shows; it appears under the answer."""

import json

import pytest

from tests.gen_helpers import raw
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_documents_api import extract_all, upload
from tests.test_generation_api import AUTH, app_client, profile_id, stage_of  # noqa: F401  (fixture)
from tests.test_reading import described, lease


def card(front, figure=None):
    c = {"Front": front, "Back": "answer", "importance": 4, "source_excerpt": "x"}
    return c if figure is None else {**c, "figure": figure}


def with_figures(client, n=2):
    """A document whose page 1 has n described, validated figures."""
    doc = upload(client, to_bytes(build([PageSpec().heading("1. Zones").paragraph(6, tag="TEXTE"),
                                         PageSpec().heading("2. Suite").paragraph(6, tag="SUITE")]))).json()["id"]
    extract_all(client)
    zones = []
    for i in range(n):
        r = client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 50, "y0": 300 + 60 * i, "x1": 250, "y1": 350 + 60 * i})
        zones.append(r.json()["id"])
        described(client, lease(client)[0], f"Figure number {i}: a holding pattern.")
        client.put(f"/api/documents/{doc}/zones/{zones[-1]}/text",
                   json={"text": f"Figure number {i}: a holding pattern.", "validated": True})
    extract_all(client)
    return doc, zones


def generate(client, doc, profile="one"):
    r = client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(client, profile)})
    assert r.status_code == 200, r.text


def jobs(client):
    return client.post("/api/worker/lease?max=10", json={"worker_id": "fake"}, headers=AUTH).json()["jobs"]


def answer(client, job, data):
    r = client.post(f"/api/worker/jobs/{job['id']}/result", json=raw(json.dumps(data)), headers=AUTH)
    assert r.json()["status"] == "done", r.text


def drafts(client, doc):
    return client.get(f"/api/documents/{doc}/review").json()["drafts"]


def test_the_model_chooses_a_figure(app_client):
    doc, zones = with_figures(app_client)
    generate(app_client, doc)
    by_chunk = {}
    for job in jobs(app_client):
        user = job["request"]["body"]["messages"][-1]["content"]
        by_chunk["TEXTE" in user] = job
    job = by_chunk[True]
    user = job["request"]["body"]["messages"][-1]["content"]
    assert "[Figure 1] Figure number 0" in user and "[Figure 2] Figure number 1" in user and "[Figure]" not in user
    assert "set \"figure\" to the number" in user
    item = job["request"]["body"]["format"]["properties"]["cards"]["items"]["anyOf"][0]
    assert item["properties"]["figure"] == {"type": "integer", "minimum": 0, "maximum": 2}
    # a chunk without figures: the request does not change
    other = by_chunk[False]
    assert "figure" not in other["request"]["body"]["messages"][-1]["content"].lower()
    assert "figure" not in other["request"]["body"]["format"]["properties"]["cards"]["items"]["anyOf"][0]["properties"]

    answer(app_client, job, {"cards": [{"note_type": "Basic", **card("Shown?", 2)}, {"note_type": "Basic", **card("None?", 0)},
                                       {"note_type": "Basic", **card("Wrong number?", 7)}]})
    answer(app_client, other, {"cards": [{"note_type": "Basic", **card("Elsewhere?")}]})
    got = {d["fields"]["Front"]: d["zone_id"] for d in drafts(app_client, doc)}
    assert got == {"Shown?": zones[1], "None?": None, "Wrong number?": None, "Elsewhere?": None}

    r = app_client.get(f"/api/documents/{doc}/zones/{zones[1]}/image")
    assert r.status_code == 200 and r.content.startswith(b"\xff\xd8")
    assert app_client.get(f"/api/documents/{doc}/zones/999/image").status_code == 404


def test_two_passes_number_the_figures_for_the_cards_only(app_client):
    doc, zones = with_figures(app_client, 1)
    generate(app_client, doc, "two")
    facts = next(j for j in jobs(app_client) if "TEXTE" in j["request"]["body"]["messages"][-1]["content"])
    assert stage_of(facts) == "facts" and "[Figure 1]" not in facts["request"]["body"]["messages"][-1]["content"]
    answer(app_client, facts, {"facts": [{"fact": "Holding", "kind": "rule", "importance": 5, "source_excerpt": "x"}]})
    cards = jobs(app_client)[0]
    assert stage_of(cards) == "cards" and "[Figure 1] Figure number 0" in cards["request"]["body"]["messages"][-1]["content"]
    answer(app_client, cards, {"cards": [{"fact": 1, "note_type": "Basic", "Front": "Hold?", "Back": "yes", "figure": 1}]})
    assert [d["zone_id"] for d in drafts(app_client, doc)] == zones


def test_a_deleted_figure_leaves_the_card(app_client, db):
    doc, zones = with_figures(app_client, 1)
    generate(app_client, doc)
    for job in jobs(app_client):
        answer(app_client, job, {"cards": [{"note_type": "Basic", **card("Q?", 1)}]})
    assert app_client.delete(f"/api/documents/{doc}/zones/{zones[0]}").status_code == 204
    assert db.execute("SELECT COUNT(*) FROM card_drafts WHERE zone_id IS NOT NULL").fetchone()[0] == 0
    assert len(drafts(app_client, doc)) >= 1


def test_the_user_adds_changes_and_removes_the_figure(app_client, db):
    doc, zones = with_figures(app_client)
    generate(app_client, doc)
    for job in jobs(app_client):
        answer(app_client, job, {"cards": [{"note_type": "Basic", **card("Q?")}]})
    figs = app_client.get(f"/api/documents/{doc}/figures").json()
    assert [(f["id"], f["page"]) for f in figs] == [(zones[0], 1), (zones[1], 1)]
    d = drafts(app_client, doc)[0]
    app_client.patch(f"/api/drafts/{d['id']}", json={"action": "accept"})
    db.execute("UPDATE card_drafts SET exported_at = 5 WHERE id = ?", (d["id"],))
    put = lambda zone: app_client.put(f"/api/drafts/{d['id']}/figure", json={"zone_id": zone})  # noqa: E731
    got = put(zones[0]).json()
    assert got["zone_id"] == zones[0] and got["status"] == "accepted"  # the review state does not change
    assert got["exported_at"] is None  # changed since the .apkg file
    assert put(zones[1]).json()["zone_id"] == zones[1]
    assert put(None).json()["zone_id"] is None
    assert put(999).status_code == 422
    other, _ = with_figures(app_client, 1)
    other_zone = app_client.get(f"/api/documents/{other}/figures").json()[0]["id"]
    assert put(other_zone).status_code == 422  # another document's
    db.execute("UPDATE card_drafts SET anki_state = 'synced' WHERE id = ?", (d["id"],))
    assert put(zones[0]).status_code == 409
    assert app_client.put("/api/drafts/9999/figure", json={"zone_id": None}).status_code == 404
