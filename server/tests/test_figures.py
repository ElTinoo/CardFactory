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


# --- a figure described after the cards ------------------------------------------------------------


def is_match(job):
    return job["request"]["body"]["messages"][0]["content"].startswith("You link a figure")


def cards_then_figure(client, db):
    """A document generated without figures (3 cards on page 1, 1 on page 2), then a figure drawn on page 1 and described."""
    doc, _ = with_figures(client, 0)
    generate(client, doc)
    for job in jobs(client):
        user = job["request"]["body"]["messages"][-1]["content"]
        fronts = ["Holding entry?", "Holding speed?", "Fuel?"] if "TEXTE" in user else ["Page two?"]
        answer(client, job, {"cards": [{"note_type": "Basic", **card(f)} for f in fronts]})
    zone = client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 50, "y0": 300, "x1": 250, "y1": 350}).json()["id"]
    described(client, lease(client)[0], "A holding pattern: the racetrack and its entries.")
    return doc, zone


def ids(client, doc):
    return {d["fields"]["Front"]: d["id"] for d in drafts(client, doc)}


def test_a_figure_described_after_the_cards_is_proposed_to_them(app_client, db):
    doc, zone = cards_then_figure(app_client, db)
    by_front = ids(app_client, doc)
    app_client.patch(f"/api/drafts/{by_front['Fuel?']}", json={"action": "reject"})  # rejected: not asked about
    r = app_client.put(f"/api/documents/{doc}/zones/{zone}/text",
                       json={"text": "A holding pattern: the racetrack and its entries.", "validated": True})
    assert r.status_code == 200 and r.json() == {"proposed_to": 2}
    match = [j for j in jobs(app_client) if is_match(j)]
    assert len(match) == 1
    user = match[0]["request"]["body"]["messages"][-1]["content"]
    assert "<figure>\nA holding pattern" in user and "1. Holding entry?" in user and "2. Holding speed?" in user
    assert "Fuel?" not in user and "Page two?" not in user  # rejected; another page
    assert match[0]["request"]["body"]["options"]["temperature"] == 0
    answer(app_client, match[0], {"cards": [1, 9]})  # a number out of range is ignored
    got = {d["fields"]["Front"]: d["suggested_zone_id"] for d in drafts(app_client, doc)}
    assert got == {"Holding entry?": zone, "Holding speed?": None, "Fuel?": None, "Page two?": None}
    assert db.execute("SELECT error FROM jobs WHERE id = ?", (match[0]["id"],)).fetchone()[0] == "schéma proposé à 1 carte(s) sur 2"
    queue = app_client.get("/api/overview").json()
    assert "match" not in json.dumps(queue.get("queue", {}))  # done: no longer in the queue

    # Ignore it; or add it: either way the proposal is gone
    entry = by_front["Holding entry?"]
    assert app_client.delete(f"/api/drafts/{entry}/figure-suggestion").status_code == 204
    assert app_client.get(f"/api/drafts/{entry}").json()["suggested_zone_id"] is None
    db.execute("UPDATE card_drafts SET suggested_zone_id = ? WHERE id = ?", (zone, entry))
    got = app_client.put(f"/api/drafts/{entry}/figure", json={"zone_id": zone}).json()
    assert got["zone_id"] == zone and got["suggested_zone_id"] is None
    assert db.execute("SELECT suggested_zone_id FROM card_drafts WHERE id = ?", (entry,)).fetchone()[0] is None
    assert app_client.delete("/api/drafts/9999/figure-suggestion").status_code == 404


def test_a_proposal_follows_its_figure(app_client, db):
    doc, zone = cards_then_figure(app_client, db)
    url = f"/api/documents/{doc}/zones/{zone}/text"
    assert app_client.put(url, json={"text": "A holding pattern.", "validated": True}).json()["proposed_to"] == 3
    first = next(j for j in jobs(app_client) if is_match(j))
    # corrected before the answer: the former question is dropped, a new one asked; the late answer is ignored
    assert app_client.put(url, json={"text": "A holding pattern, right turns.", "validated": True}).json()["proposed_to"] == 3
    late = app_client.post(f"/api/worker/jobs/{first['id']}/result", json=raw(json.dumps({"cards": [1]})), headers=AUTH)
    assert late.json()["status"] == "done"  # closed: the answer is ignored
    assert all(d["suggested_zone_id"] is None for d in drafts(app_client, doc))
    second = next(j for j in jobs(app_client) if is_match(j))
    assert "right turns" in second["request"]["body"]["messages"][-1]["content"]
    answer(app_client, second, {"cards": [1, 2]})
    assert sum(d["suggested_zone_id"] == zone for d in drafts(app_client, doc)) == 2
    # saved again without change: nothing asked
    assert app_client.put(url, json={"text": "A holding pattern, right turns.", "validated": True}).json()["proposed_to"] == 0
    # no longer validated: the proposals go
    assert app_client.put(url, json={"text": "A holding pattern, right turns.", "validated": False}).json()["proposed_to"] == 0
    assert all(d["suggested_zone_id"] is None for d in drafts(app_client, doc))


def test_cards_that_saw_the_figure_or_are_in_anki_are_not_asked(app_client, db):
    doc, zone = cards_then_figure(app_client, db)
    db.execute("UPDATE card_drafts SET anki_state = 'synced' WHERE id = ?", (ids(app_client, doc)["Holding entry?"],))
    r = app_client.post(f"/api/documents/{doc}/reading/validate")  # "Tout valider" proposes too
    assert r.json() == {"validated": 1, "proposed_to": 2}
    match = next(j for j in jobs(app_client) if is_match(j))
    answer(app_client, match, {"cards": []})  # none: a normal answer
    assert all(d["suggested_zone_id"] is None for d in drafts(app_client, doc))
    # generated again from the new passage, which has the figure: the model already chose, nothing more to ask
    extract_all(app_client)
    changes = app_client.get(f"/api/documents/{doc}/generation").json()["changes"]
    assert app_client.post(f"/api/documents/{doc}/generate-changes", json={"replace": changes["replaced"]}).status_code == 200
    for job in jobs(app_client):
        answer(app_client, job, {"cards": [{"note_type": "Basic", **card("New?")}]})
    db.execute("UPDATE card_drafts SET anki_state = 'synced'")
    db.execute("UPDATE card_drafts SET anki_state = 'none' WHERE json_extract(fields_json, '$.Front') = 'New?'")
    url = f"/api/documents/{doc}/zones/{zone}/text"
    app_client.put(url, json={"text": "A holding pattern: the racetrack and its entries.", "validated": False})
    assert app_client.put(url, json={"text": "A holding pattern: the racetrack and its entries.", "validated": True}).json() == {"proposed_to": 0}


def test_an_unusable_answer_is_retried(app_client, db):
    doc, zone = cards_then_figure(app_client, db)
    app_client.put(f"/api/documents/{doc}/zones/{zone}/text", json={"text": "A holding pattern.", "validated": True})
    match = next(j for j in jobs(app_client) if is_match(j))
    r = app_client.post(f"/api/worker/jobs/{match['id']}/result", json=raw(json.dumps({"cards": ["one"]})), headers=AUTH)
    assert r.json()["status"] == "pending"


# --- in Anki -------------------------------------------------------------------------------------

from app import anki_export, documents  # noqa: E402
from app.pipeline.extractor import file_path  # noqa: E402
from tests.test_anki_export import NOW, anki_settings, bridge, desktop, server  # noqa: E402, F401
from tests.test_anki_package import export, import_, notes, user  # noqa: E402, F401
from tests.test_occlusion import sync_media  # noqa: E402


@pytest.fixture
def card_with_figure(db, anki_settings):  # noqa: F811
    """A validated document (its PDF on disk) with a kept Basic card showing a described figure."""
    pdf = to_bytes(build([PageSpec().heading("Holding", 16).paragraph(3)]))
    sha = "f" * 64
    doc = documents.create(db, filename="Hold.pdf", sha256=sha, size_bytes=len(pdf), now=NOW)
    path = file_path(anki_settings, sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(pdf)
    db.execute("UPDATE documents SET status = 'validated', pages = 1, deck = 'Holds' WHERE id = ?", (doc,))
    zone = db.execute("INSERT INTO page_zones (document_id, page_no, x0, y0, x1, y1, text, validated, updated_at)"
                      " VALUES (?, 1, 50, 50, 300, 200, 'A racetrack.', 1, 0)", (doc,)).lastrowid
    chunk = db.execute("INSERT INTO chunks (document_id, idx, text) VALUES (?, 0, 'text')", (doc,)).lastrowid
    draft = db.execute("INSERT INTO card_drafts (chunk_id, note_type, fields_json, tags, status, zone_id)"
                       " VALUES (?, 'Basic', ?, 'src::hold', 'accepted', ?)",
                       (chunk, json.dumps({"Front": "Which way <in> the hold?", "Back": "Left"}), zone)).lastrowid
    return doc, draft, zone


def test_the_figure_reaches_anki_under_the_answer(db, bridge, desktop, card_with_figure):  # noqa: F811
    doc, draft, zone = card_with_figure
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert (result.added, result.errors, result.second_sync_error) == (1, [], None)
    row = db.execute("SELECT anki_state, figure_media_synced FROM card_drafts WHERE id = ?", (draft,)).fetchone()
    assert tuple(row) == ("synced", 1) and documents.get(db, doc)["status"] == "in_anki"
    desktop.sync()
    sync_media(desktop)
    note = desktop.col.get_note(desktop.col.find_notes("tag:src::hold")[0])
    name = f"cf-{anki_export.instance_id(db)}-z{zone}.jpg"
    assert note["Front"] == "Which way &lt;in&gt; the hold?"  # the question has no image
    assert note["Back"] == f'Left<br><img src="{name}">'
    assert desktop.col.media.have(name)


def test_a_figure_waits_for_the_media_sync(db, bridge, desktop, card_with_figure, monkeypatch):  # noqa: F811
    from app.anki_bridge.bridge import AnkiError
    doc, draft, zone = card_with_figure

    def down(col):
        raise AnkiError("synchro des images impossible : test")
    monkeypatch.setattr(bridge, "sync_media", down)
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 1 and "images" in result.second_sync_error
    assert documents.get(db, doc)["status"] == "validated"  # so the PDF, hence the image, is not purged
    monkeypatch.undo()
    bridge.reset()
    assert db.execute("SELECT figure_media_synced FROM card_drafts WHERE id = ?", (draft,)).fetchone()[0] == 1
    assert documents.get(db, doc)["status"] == "in_anki"


def test_a_figure_that_cannot_be_drawn_stops_its_card(db, bridge, desktop, card_with_figure, anki_settings):  # noqa: F811
    doc, draft, zone = card_with_figure
    file_path(anki_settings, "f" * 64).unlink()
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 0 and "retirez le schéma" in result.errors[0]["reason"]


def test_the_figure_in_the_apkg_file(app_client, user, tmp_path):  # noqa: F811
    doc, zones = with_figures(app_client, 1)
    generate(app_client, doc)
    for job in jobs(app_client):
        answer(app_client, job, {"cards": [{"note_type": "Basic", **card("Q?", 1)}]})
    shown = next(d for d in drafts(app_client, doc) if d["zone_id"])
    app_client.patch(f"/api/drafts/{shown['id']}", json={"action": "accept"})
    path, n = export(app_client, doc, tmp_path)
    assert n == 1 and import_(user, path) == (1, 0)
    note = notes(user)[0]
    assert note["Front"] == "Q?" and note["Back"].startswith("answer<br><img src=\"cf-") and f"-z{zones[0]}.jpg" in note["Back"]
    name = note["Back"].split('src="')[1].split('"')[0]
    assert user.media.have(name)


# --- what a figure is for: learnt from, or only illustrating the text (0.10.0) ---------------------------------------------

def with_caption(client, purpose="illustrate", text="Circuit de piste main gauche"):
    """A document whose page 1 has a figure with the user's caption: validated at once, no job for the model."""
    doc = upload(client, to_bytes(build([PageSpec().heading("1. Zones").paragraph(6, tag="TEXTE"),
                                         PageSpec().heading("2. Suite").paragraph(6, tag="SUITE")]))).json()["id"]
    extract_all(client)
    r = client.post(f"/api/documents/{doc}/zones",
                    json={"page": 1, "x0": 50, "y0": 300, "x1": 250, "y1": 350, "purpose": purpose, "text": f"  {text}\n"})
    assert r.status_code == 201, r.text
    assert jobs(client) == []  # nothing asked to the model
    extract_all(client)
    return doc, r.json()["id"]


def test_a_caption_illustrates_the_text_without_cards_of_its_own(app_client):
    doc, zone = with_caption(app_client)
    z = next(z for z in app_client.get(f"/api/documents/{doc}/reading").json()["zones"] if z["id"] == zone)
    assert (z["purpose"], z["text"], z["validated"]) == ("illustrate", "Circuit de piste main gauche", True)

    generate(app_client, doc, "two")
    facts = next(j for j in jobs(app_client) if "TEXTE" in j["request"]["body"]["messages"][-1]["content"])
    user = facts["request"]["body"]["messages"][-1]["content"]
    assert "Circuit de piste" not in user and "Illustration" not in user  # nothing learnt from it
    assert "TEXTE" in user
    answer(app_client, facts, {"facts": [{"fact": "Pattern", "kind": "rule", "importance": 5, "source_excerpt": "x"}]})
    cards = jobs(app_client)[0]
    user = cards["request"]["body"]["messages"][-1]["content"]
    assert "[Illustration 1] Circuit de piste main gauche" in user
    assert "never write a card about the illustration itself" in user
    answer(app_client, cards, {"cards": [{"fact": 1, "note_type": "Basic", "Front": "Pattern?", "Back": "left", "figure": 1}]})
    assert [d["zone_id"] for d in drafts(app_client, doc)] == [zone]


def test_one_numbering_for_figures_and_illustrations(app_client):
    doc, zones = with_figures(app_client, 1)
    r = app_client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 300, "y0": 100, "x1": 400, "y1": 200,
                                                              "purpose": "illustrate", "text": "Une photo du tableau de bord"})
    illustration = r.json()["id"]
    extract_all(app_client)
    generate(app_client, doc)
    job = next(j for j in jobs(app_client) if "TEXTE" in j["request"]["body"]["messages"][-1]["content"])
    user = job["request"]["body"]["messages"][-1]["content"]
    assert "[Figure 1] Figure number 0" in user and "[Illustration 2] Une photo du tableau de bord" in user
    answer(app_client, job, {"cards": [{"note_type": "Basic", **card("Panel?", 2)}, {"note_type": "Basic", **card("Hold?", 1)}]})
    assert {d["fields"]["Front"]: d["zone_id"] for d in drafts(app_client, doc)} == {"Panel?": illustration, "Hold?": zones[0]}


def test_the_purpose_of_a_figure_changes_the_text(app_client):
    doc, zone = with_caption(app_client, "learn", "Un circuit d'attente")
    text = lambda: " ".join(c["text"] for c in app_client.get(f"/api/documents/{doc}/chunks").json())  # noqa: E731
    assert "[Figure] Un circuit d'attente" in text()
    r = app_client.put(f"/api/documents/{doc}/zones/{zone}/purpose", json={"purpose": "illustrate"})
    assert r.json() == {"changed": True}
    extract_all(app_client)
    assert "[Illustration] Un circuit d'attente" in text() and "[Figure]" not in text()
    assert app_client.put(f"/api/documents/{doc}/zones/{zone}/purpose", json={"purpose": "illustrate"}).json() == {"changed": False}
    assert app_client.put(f"/api/documents/{doc}/zones/{zone}/purpose", json={"purpose": "other"}).status_code == 422
    kept = app_client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 50, "y0": 400, "x1": 250, "y1": 450, "kind": "keep"})
    assert app_client.put(f"/api/documents/{doc}/zones/{kept.json()['id']}/purpose", json={"purpose": "learn"}).status_code == 404


def test_a_figure_without_caption_is_still_described_by_the_model(app_client):
    doc = upload(app_client, to_bytes(build([PageSpec().paragraph(6, tag="TEXTE")]))).json()["id"]
    extract_all(app_client)
    r = app_client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 50, "y0": 300, "x1": 250, "y1": 350,
                                                              "purpose": "illustrate", "text": "   "})
    assert r.status_code == 201 and "proposed_to" not in r.json()
    assert len(lease(app_client)) == 1  # the description, asked to the model
