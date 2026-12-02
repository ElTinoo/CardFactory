"""Laboratory: drafts, test sets, trials through the queue, blind rating and scores."""

from tests.gen_helpers import raw
from tests.test_generation_api import (  # noqa: F401  (fixture)
    app_client,
    cards_for_facts,
    chunked_doc,
    facts_answer,
    profile_id,
    run_worker,
    single_cards,
)

ANSWERS = {"single": single_cards(), "facts": facts_answer(), "cards": cards_for_facts()}


def chunk_ids(client, doc):
    return [c["id"] for c in client.get(f"/api/documents/{doc}/chunks").json()]


def test_test_sets(app_client):
    doc = chunked_doc(app_client, sections=2)
    r = app_client.post("/api/lab/sets", json={"name": "Essai 1", "mode": "random", "size": 5, "document_ids": [doc]})
    assert r.status_code == 201, r.text
    s = r.json()
    assert s["size"] == len(chunk_ids(app_client, doc)) and s["items"][0]["text"]  # fewer chunks than asked: all
    assert app_client.post("/api/lab/sets", json={"name": "Essai 1", "mode": "random", "size": 1, "document_ids": [doc]}).status_code == 409
    m = app_client.post("/api/lab/sets", json={"name": "Main", "mode": "manual", "chunk_ids": chunk_ids(app_client, doc)[:1]}).json()
    assert m["size"] == 1 and m["mode"] == "manual"
    assert app_client.post("/api/lab/sets", json={"name": "Vide", "mode": "manual", "chunk_ids": []}).status_code == 422
    assert [x["name"] for x in app_client.get("/api/lab/sets").json()] == ["Main", "Essai 1"]

    # the set keeps its text when the document goes
    assert app_client.delete(f"/api/documents/{doc}").status_code == 204
    kept = app_client.get(f"/api/lab/sets/{m['id']}").json()
    assert kept["items"][0]["document_id"] is None and kept["items"][0]["text"]


def test_drafts_and_adoption(app_client):
    two = profile_id(app_client, "two")
    d = app_client.post("/api/lab/drafts", json={"profile_id": two}).json()
    assert d["label"] == "two — brouillon 1" and d["spec"]["name"] == "two"
    spec = {**d["spec"], "instructions": "Préférer les chiffres.", "min_importance": 4}
    d = app_client.put(f"/api/lab/drafts/{d['id']}", json={"label": "Chiffres", "spec": spec}).json()
    assert (d["label"], d["spec"]["min_importance"]) == ("Chiffres", 4)
    bad = app_client.put(f"/api/lab/drafts/{d['id']}", json={"spec": {**spec, "min_importance": 9}})
    assert bad.status_code == 422 and "min_importance" in bad.json()["detail"]
    # the profile is untouched until adoption
    assert app_client.get(f"/api/profiles/{two}").json()["min_importance"] == 3
    assert app_client.post(f"/api/lab/drafts/{d['id']}/adopt").json() == {"profile_id": two}
    p = app_client.get(f"/api/profiles/{two}").json()
    assert (p["min_importance"], p["instructions"], p["origin"]) == (4, "Préférer les chiffres.", "ui")


def test_blind_ab_trial(app_client, db):
    doc = chunked_doc(app_client, sections=2)
    test_set = app_client.post("/api/lab/sets", json={"name": "S", "mode": "random", "size": 3, "document_ids": [doc]}).json()
    draft = app_client.post("/api/lab/drafts", json={"profile_id": profile_id(app_client, "two")}).json()
    r = app_client.post("/api/lab/trials", json={"name": "Une passe ou deux", "test_set_id": test_set["id"], "variants": [
        {"kind": "profile", "id": profile_id(app_client, "one")}, {"kind": "draft", "id": draft["id"]}]})
    assert r.status_code == 201, r.text
    trial = r.json()
    assert trial["blind"] and trial["variants"] is None and trial["progress"]["finished"] is False
    assert "scores" not in trial

    answered = run_worker(app_client, ANSWERS.__getitem__)
    n = test_set["size"]
    assert sorted(s for s, _ in answered) == sorted(["single"] * n + ["facts"] * n + ["cards"] * n)
    trial = app_client.get(f"/api/lab/trials/{trial['id']}").json()
    assert trial["progress"]["finished"] and trial["progress"]["done"] == 2 * n
    # nothing reached the documents
    assert db.execute("SELECT COUNT(*) FROM card_drafts").fetchone()[0] == 0
    assert app_client.get(f"/api/documents/{doc}").json()["status"] == "chunked"

    # rate: keep everything of variant 0 (one pass), reject variant 1; prefer variant 0
    for it in trial["items"]:
        for o in it["outputs"]:
            for j in range(len(o["cards"])):
                rating = "keep" if o["variant"] == 0 else "reject"
                assert app_client.put(f"/api/lab/trials/{trial['id']}/rating",
                                      json={"item_id": it["id"], "variant": o["variant"], "card": j, "rating": rating}).status_code == 204
        app_client.put(f"/api/lab/trials/{trial['id']}/preference", json={"item_id": it["id"], "preference": "0", "note": "plus clair"})
    listed = app_client.get("/api/lab/trials").json()[0]
    assert (listed["preferences"], listed["labels"]) == (n, None)  # still blind

    revealed = app_client.post(f"/api/lab/trials/{trial['id']}/reveal").json()
    assert not revealed["blind"] and revealed["variants"][1]["label"].startswith("Brouillon")
    one, two = revealed["scores"]
    assert one["label"] == "Profil one" and one["keep_per_item"] == 3.0 and one["preferred"] == n
    assert two["rated"]["reject"] == 2 * n and two["keep_per_item"] == 0
    assert "preamble" in one["form"] and one["excerpt_found"] is not None


def test_single_variant_trial_shows_scores_without_blind(app_client):
    doc = chunked_doc(app_client, sections=1)
    s = app_client.post("/api/lab/sets", json={"name": "S1", "mode": "random", "size": 1, "document_ids": [doc]}).json()
    t = app_client.post("/api/lab/trials", json={"name": "Seul", "test_set_id": s["id"],
                                                 "variants": [{"kind": "profile", "id": profile_id(app_client, "one")}]}).json()
    assert not t["blind"] and t["variants"][0]["label"] == "Profil one"
    run_worker(app_client, ANSWERS.__getitem__)
    t = app_client.get(f"/api/lab/trials/{t['id']}").json()
    assert t["scores"][0]["cards"] == 3


def test_failed_outputs_are_counted_and_deleting_a_trial_drops_its_jobs(app_client, db):
    doc = chunked_doc(app_client, sections=1)
    s = app_client.post("/api/lab/sets", json={"name": "S2", "mode": "random", "size": 1, "document_ids": [doc]}).json()
    one = {"kind": "profile", "id": profile_id(app_client, "one")}
    t = app_client.post("/api/lab/trials", json={"name": "Raté", "test_set_id": s["id"], "variants": [one]}).json()
    run_worker(app_client, lambda stage: raw("not json"))
    p = app_client.get(f"/api/lab/trials/{t['id']}").json()["progress"]
    assert (p["failed"], p["done"], p["finished"]) == (1, 0, True)

    t2 = app_client.post("/api/lab/trials", json={"name": "Abandon", "test_set_id": s["id"], "variants": [one]}).json()
    assert app_client.delete(f"/api/lab/sets/{s['id']}").status_code == 409  # used by trials
    assert app_client.delete(f"/api/lab/trials/{t2['id']}").status_code == 204
    assert db.execute("SELECT COUNT(*) FROM jobs WHERE status = 'pending'").fetchone()[0] == 0


def test_trial_refusals(app_client):
    doc = chunked_doc(app_client, sections=1)
    s = app_client.post("/api/lab/sets", json={"name": "S3", "mode": "random", "size": 1, "document_ids": [doc]}).json()
    one = {"kind": "profile", "id": profile_id(app_client, "one")}
    r = app_client.post("/api/lab/trials", json={"name": "Trois", "test_set_id": s["id"], "variants": [one, one, one]})
    assert r.status_code == 422
    r = app_client.post("/api/lab/trials", json={"name": "X", "test_set_id": 999, "variants": [one]})
    assert r.status_code == 404
    r = app_client.post("/api/lab/trials", json={"name": "X", "test_set_id": s["id"], "variants": [{"kind": "draft", "id": 999}]})
    assert r.status_code == 404


def test_scores_ignore_items_that_were_not_reviewed_or_failed():
    from app import lab

    card = {"fields": {"Front": "Q?", "Back": "a"}, "excerpt_found": True}

    def item(i, pref, ratings, second=True):
        return {"id": i, "preference": pref, "outputs": [
            {"variant": 0, "cards": [card], "dropped": {}, "ratings": [ratings[0]]},
            {"variant": 1, "cards": [card] if second else None, "dropped": {}, "ratings": [ratings[1]] if second else []}]}

    items = [item(1, "0", ("keep", "reject")), item(2, None, (None, None)),  # never looked at
             item(3, None, ("keep", None), second=False)]  # variant 1 failed
    a, b = lab.scores([{"label": "A"}, {"label": "B"}], items)
    assert (a["reviewed"], a["keep_per_item"], b["keep_per_item"]) == (1, 1.0, 0.0)
    assert (a["items"], b["items"], a["preferred"]) == (3, 2, 1)
    assert lab.scores([{"label": "A"}, {"label": "B"}], [item(1, None, (None, None))])[0]["keep_per_item"] is None
