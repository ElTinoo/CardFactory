""".apkg export: the file is imported into real Anki collections, with Anki's default options."""

import re

import pytest
from anki.collection import Collection, ImportAnkiPackageOptions, ImportAnkiPackageRequest

from app import anki_package
from app.anki_bridge.bridge import Snapshot
from tests.test_generation_api import app_client, chunked_doc, profile_id, run_worker, single_cards  # noqa: F401  (fixture)


@pytest.fixture
def user(tmp_path):
    col = Collection(str(tmp_path / "user.anki2"))
    yield col
    col.close()


@pytest.fixture
def doc(app_client):
    """A reviewed document, generated without any sync server nor collection."""
    app_client.app.state.anki._snapshot = Snapshot([], [])
    app_client.app.state.anki._marker.unlink()
    doc = chunked_doc(app_client, sections=1)
    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert r.status_code == 200, r.text
    run_worker(app_client, lambda stage: single_cards())
    return doc


def drafts(client, doc):
    return client.get(f"/api/documents/{doc}/review").json()["drafts"]


def review(client, draft, action="accept", **kw):
    r = client.patch(f"/api/drafts/{draft['id']}", json={"action": action, **kw})
    assert r.status_code == 200, r.text


def export(client, doc, tmp_path, name="a"):
    r = client.post(f"/api/documents/{doc}/apkg")
    assert r.status_code == 200, r.text
    assert re.search(r'filename="[\w-]+\.apkg"', r.headers["content-disposition"])
    path = tmp_path / f"{name}.apkg"
    path.write_bytes(r.content)
    return path, int(r.headers["x-card-count"])


def import_(col, path):
    log = col.import_anki_package(ImportAnkiPackageRequest(
        package_path=str(path), options=ImportAnkiPackageOptions())).log
    return len(log.new), len(log.updated)


def our_types(col):
    return sorted(n.name for n in col.models.all_names_and_ids() if n.name.startswith("CardFactory"))


def notes(col):
    return [col.get_note(i) for i in col.find_notes("")]


def test_export_import_and_again(app_client, doc, user, tmp_path, clock, db):
    assert app_client.post(f"/api/documents/{doc}/apkg").status_code == 409  # nothing kept yet
    first, *others = drafts(app_client, doc)
    review(app_client, first, "edit", fields={"Front": "Q <b> & co?", "Back": "- un\n- deux"})
    path, n = export(app_client, doc, tmp_path)
    assert n == 1 and import_(user, path) == (1, 0)
    note = notes(user)[0]
    assert (note["Front"], note["Back"]) == ("Q &lt;b&gt; &amp; co?", "<ul><li>un</li><li>deux</li></ul>")
    assert note.guid.startswith("cf-") and any(t.startswith("src::") for t in note.tags)
    assert user.decks.name(note.cards()[0].did) == db.execute("SELECT deck FROM documents").fetchone()[0]
    assert import_(user, path) == (0, 0)  # same file again

    # the other cards, Cloze included: same note types, no "CardFactory Basic+"
    clock.advance(60)
    for d in others:
        review(app_client, d)
    path, n = export(app_client, doc, tmp_path, "b")
    assert n == len(others) + 1 and import_(user, path) == (len(others), 0)
    assert our_types(user) == ["CardFactory Basic", "CardFactory Cloze"]
    cloze = next(x for x in notes(user) if "{{c1::" in x.fields[0])
    assert cloze.note_type()["name"] == "CardFactory Cloze" and len(cloze.cards()) >= 1
    assert user.fix_integrity()[1]


def test_the_latest_edit_wins(app_client, doc, user, tmp_path, clock):
    card = drafts(app_client, doc)[0]
    review(app_client, card)
    path, _ = export(app_client, doc, tmp_path)
    import_(user, path)
    note = notes(user)[0]
    model = note.note_type()
    model["css"] += "\n.card { color: red; }"
    user.models.update_dict(model)

    def anki_edit(text, when):
        n = user.get_note(note.id)
        n["Back"] = text
        user.update_note(n)
        user.db.execute("UPDATE notes SET mod = ? WHERE id = ?", when, note.id)

    anki_edit("corrigé dans Anki", clock() + 100)
    clock.advance(200)
    path, _ = export(app_client, doc, tmp_path, "later")  # a later file, but the card was reviewed before
    assert import_(user, path) == (0, 0) and user.get_note(note.id)["Back"] == "corrigé dans Anki"
    review(app_client, card, "edit", fields={"Back": "corrigé ici"})
    path, _ = export(app_client, doc, tmp_path, "edited")
    assert import_(user, path) == (0, 1) and user.get_note(note.id)["Back"] == "corrigé ici"
    assert "color: red" in user.get_note(note.id).note_type()["css"]  # the user's style is kept
    assert our_types(user) == ["CardFactory Basic"] or our_types(user) == ["CardFactory Basic", "CardFactory Cloze"]


def test_export_tracking(app_client, doc, tmp_path, clock):
    cards = drafts(app_client, doc)
    for d in cards:
        review(app_client, d)
    listed = lambda: app_client.get("/api/documents").json()[0]  # noqa: E731
    assert listed()["drafts_to_export"] == len(cards)
    export(app_client, doc, tmp_path)
    assert listed()["drafts_to_export"] == 0 and listed()["status"] == "validated"
    assert listed()["purge_after"] is None  # no proof of import: the PDF stays
    clock.advance(5)
    review(app_client, cards[0])  # nothing changed
    assert listed()["drafts_to_export"] == 0
    review(app_client, cards[0], "edit", fields={"Back": "autre"})
    assert listed()["drafts_to_export"] == 1
    review(app_client, cards[0], "reject")
    assert listed()["drafts_to_export"] == 0
    assert export(app_client, doc, tmp_path, "c")[1] == len(cards) - 1
    assert app_client.post("/api/documents/99/apkg").status_code == 404


def test_file_name_keeps_accented_letters(app_client, doc, db):
    review(app_client, drafts(app_client, doc)[0])
    for title, name in (("Les marées à Saint-Malo", "Les_marees_a_Saint-Malo.apkg"), ("潮汐", "document.apkg")):
        db.execute("UPDATE documents SET title = ?", (title,))
        r = app_client.post(f"/api/documents/{doc}/apkg")
        assert r.headers["content-disposition"] == f'attachment; filename="{name}"'


def test_other_note_types_fit_on_two_sides():
    assert anki_package.two_sides({"Mot": "chat", "Sens": "cat", "Note": "- a", "Vide": " "}) == (
        "chat", "cat<br><br>Note : <ul><li>a</li></ul>")
    assert anki_package.two_sides({"Text": "a"}) == ("a", "")


def test_one_sub_deck_per_part(app_client, doc, user, tmp_path, db):
    db.execute("UPDATE chunks SET part = 'Engines'")
    for d in drafts(app_client, doc):
        review(app_client, d)
    assert app_client.patch(f"/api/documents/{doc}", json={"subdecks": True}).json()["subdecks"] is True
    path, n = export(app_client, doc, tmp_path)
    import_(user, path)
    deck = db.execute("SELECT deck FROM documents").fetchone()[0]
    assert {user.decks.name(note.cards()[0].did) for note in notes(user)} == {f"{deck}::Engines"}
