import json
import time

import pytest
from fastapi.testclient import TestClient

from app import anki_export, documents
from app.anki_bridge import AnkiBridge
from app.anki_bridge.bridge import AnkiError, find_note_by_guid
from app.config import Settings
from app.db.connection import connect
from app.db.migrate import migrate
from app.main import create_app
from tests.anki_server import PASSWORD, USER, Desktop, SyncServer
from tests.conftest import PASSWORD as UI_PASSWORD

NOW = 1_800_000_000


# --- HTML ------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,html",
    [
        ("Plain answer", "Plain answer"),
        ("Line one\nLine two", "Line one<br>Line two"),
        ("- Joker\n- Bingo", "<ul><li>Joker</li><li>Bingo</li></ul>"),
        ("Two calls:\n- Joker\n- Bingo\nThat's all.", "Two calls:<ul><li>Joker</li><li>Bingo</li></ul>That's all."),
        ("<b>bold</b> & co", "&lt;b&gt;bold&lt;/b&gt; &amp; co"),
        ("A {{c1::wave-off}} is mandatory.", "A {{c1::wave-off}} is mandatory."),
        ("- {{c1::Joker}}\n- {{c2::Bingo::fuel}}", "<ul><li>{{c1::Joker}}</li><li>{{c2::Bingo::fuel}}</li></ul>"),
        ("Answer\n", "Answer"),
    ],
)
def test_to_html(text, html):
    assert anki_export.to_html(text) == html


def test_guid_and_instance(tmp_path):
    a, b = connect(tmp_path / "a.db"), connect(tmp_path / "b.db")
    migrate(a), migrate(b)
    ia = anki_export.instance_id(a)
    assert anki_export.instance_id(a) == ia  # stable
    assert anki_export.instance_id(b) != ia  # one per installation
    assert anki_export.guid_for(ia, 42) == f"cf-{ia}-42"


# --- against a real sync server ------------------------------------------------------------------


@pytest.fixture
def server(tmp_path):
    srv = SyncServer(tmp_path / "sync")
    yield srv
    srv.stop()


@pytest.fixture
def desktop(tmp_path, server):
    d = Desktop(tmp_path / "desktop" / "collection.anki2", server.endpoint)
    d.add("Seed")
    d.sync()
    yield d
    d.close()


@pytest.fixture
def anki_settings(settings, server):
    return Settings(**{**settings.model_dump(), "anki_sync_endpoint": server.endpoint,
                       "anki_sync_username": USER, "anki_sync_password": PASSWORD})


@pytest.fixture
def bridge(anki_settings, desktop):
    b = AnkiBridge(anki_settings)
    anki_export.install_hooks(b, anki_settings, lambda: NOW)
    b.sync()  # the app's copy
    yield b
    b.close()


def add_document(db, drafts, deck="Test::Deck", status="validated"):
    """A document with one chunk and the given drafts: [(status, note_type, fields)]."""
    doc = db.execute("INSERT INTO documents (filename, sha256, status, deck, created_at) VALUES (?, ?, ?, ?, 0)",
                     ("d.pdf", f"sha-{deck}-{len(drafts)}-{status}", status, deck)).lastrowid
    chunk = db.execute("INSERT INTO chunks (document_id, idx, text) VALUES (?, 0, 'text')", (doc,)).lastrowid
    ids = []
    for st, note_type, fields in drafts:
        ids.append(db.execute(
            "INSERT INTO card_drafts (chunk_id, note_type, fields_json, tags, status) VALUES (?, ?, ?, ?, ?)",
            (chunk, note_type, json.dumps(fields), "src::d test", st)).lastrowid)
    return doc, ids


BASIC = ("accepted", "Basic", {"Front": "Which calls? (2)", "Back": "- Joker\n- Bingo"})
EDITED = ("edited", "Cloze", {"Text": "A {{c1::wave-off}} is mandatory.", "Back Extra": ""})
REJECTED = ("rejected", "Basic", {"Front": "Useless?", "Back": "x"})
PENDING = ("to_review", "Basic", {"Front": "Not reviewed?", "Back": "x"})


def desktop_notes(desktop):
    desktop.sync()
    return {n.guid: n for n in (desktop.col.get_note(i) for i in desktop.col.find_notes("tag:src::d"))}


def state(db, draft_id):
    return db.execute("SELECT anki_state, anki_guid FROM card_drafts WHERE id = ?", (draft_id,)).fetchone()


def test_send_kept_cards_only(db, bridge, desktop):
    doc, (basic, edited, rejected, pending) = add_document(db, [BASIC, EDITED, REJECTED, PENDING], status="in_review")
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert (result.added, result.already_present, result.errors, result.second_sync_error) == (2, 0, [], None)
    assert state(db, basic)["anki_state"] == "synced" and state(db, edited)["anki_state"] == "synced"
    assert state(db, rejected)["anki_state"] == "none" and state(db, pending)["anki_state"] == "none"

    notes = desktop_notes(desktop)
    instance = anki_export.instance_id(db)
    note = notes[f"cf-{instance}-{basic}"]
    assert note["Back"] == "<ul><li>Joker</li><li>Bingo</li></ul>"
    assert set(note.tags) == {"src::d", "test"}
    assert desktop.col.decks.name(desktop.col.get_card(note.card_ids()[0]).did) == "Test::Deck"  # created
    cloze = notes[f"cf-{instance}-{edited}"]
    assert cloze["Text"] == "A {{c1::wave-off}} is mandatory." and len(cloze.card_ids()) == 1
    # still in review: not in_anki yet
    assert db.execute("SELECT status FROM documents WHERE id = ?", (doc,)).fetchone()[0] == "in_review"


def test_document_in_anki_and_second_send_adds_nothing(db, bridge, desktop):
    doc, _ = add_document(db, [BASIC, REJECTED])
    anki_export.send_document(db, bridge, doc, NOW)
    row = db.execute("SELECT status, purge_after FROM documents WHERE id = ?", (doc,)).fetchone()
    assert (row["status"], row["purge_after"]) == ("in_anki", NOW + 30 * 86400)
    again = anki_export.send_document(db, bridge, doc, NOW)
    assert (again.added, again.already_present) == (0, 0)
    assert len(desktop_notes(desktop)) == 1


def test_crash_between_add_and_database_is_safe(db, bridge, desktop):
    """The note reached the collection but the database was not updated: no duplicate."""
    doc, (basic,) = add_document(db, [BASIC])
    guid = anki_export.guid_for(anki_export.instance_id(db), basic)
    with bridge.session() as col:
        note = col.new_note(col.models.by_name("Basic"))
        note["Front"], note.guid = "Which calls? (2)", guid
        col.add_note(note, col.decks.id("Test::Deck"))
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert (result.added, result.already_present) == (0, 1)
    with bridge.session() as col:
        assert col.db.scalar("SELECT COUNT(*) FROM notes WHERE guid = ?", guid) == 1
    assert state(db, basic)["anki_state"] == "synced"


def failing_second_sync(monkeypatch, bridge):
    calls = {"n": 0}
    real = bridge._sync_checked

    def flaky(col):
        calls["n"] += 1
        if calls["n"] == 2:
            raise AnkiError("serveur de synchro injoignable : test")
        return real(col)

    monkeypatch.setattr(bridge, "_sync_checked", flaky)
    return lambda: monkeypatch.setattr(bridge, "_sync_checked", real)


def test_failed_second_sync_is_caught_up_later(db, bridge, desktop, monkeypatch):
    doc, (basic,) = add_document(db, [BASIC])
    restore = failing_second_sync(monkeypatch, bridge)
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 1 and "injoignable" in result.second_sync_error
    assert state(db, basic)["anki_state"] == "added_local"
    assert db.execute("SELECT status FROM documents WHERE id = ?", (doc,)).fetchone()[0] == "validated"
    restore()
    bridge.sync()  # any later sync pushes it and marks it
    assert state(db, basic)["anki_state"] == "synced"
    assert db.execute("SELECT status FROM documents WHERE id = ?", (doc,)).fetchone()[0] == "in_anki"
    assert len(desktop_notes(desktop)) == 1


def test_full_download_re_adds_local_notes_only(db, bridge, desktop, monkeypatch):
    # one card synced, then deleted by the user in Anki Desktop
    doc1, (gone,) = add_document(db, [BASIC], deck="Deck::One")
    anki_export.send_document(db, bridge, doc1, NOW)
    desktop.sync()
    desktop.col.remove_notes([find_note_by_guid(desktop.col, state(db, gone)["anki_guid"])])
    desktop.sync()
    # one card only local (second sync failed)
    doc2, (local,) = add_document(db, [EDITED], deck="Deck::Two")
    restore = failing_second_sync(monkeypatch, bridge)
    anki_export.send_document(db, bridge, doc2, NOW)
    restore()
    assert state(db, local)["anki_state"] == "added_local"

    # the desktop changes a note type → full sync → the app downloads.
    # One second apart: Anki skips a sync when both sides have the same modification time to the
    # second (schema included), see test_a_pending_note_is_not_marked_synced.
    time.sleep(1.1)
    nt = desktop.col.models.by_name("Basic")
    desktop.col.models.add_field(nt, desktop.col.models.new_field("Extra"))
    desktop.col.models.update_dict(nt)
    desktop.sync()
    assert bridge.sync().kind == "full_download"

    notes = desktop_notes(desktop)
    assert state(db, local)["anki_guid"] in notes  # re-added and pushed
    assert state(db, local)["anki_state"] == "synced"
    assert state(db, gone)["anki_guid"] not in notes  # deleted by the user: not resurrected


def test_missing_field_is_reported_and_others_still_go(db, bridge, desktop):
    doc, (bad, good) = add_document(db, [("accepted", "Basic", {"Front": "Q?", "Back": "a", "Nope": "x"}), BASIC])
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 1
    assert result.errors == [{"draft_id": bad, "reason": "champ « Nope » absent du type de note « Basic »"}]
    assert state(db, bad)["anki_state"] == "none" and state(db, good)["anki_state"] == "synced"


def test_unknown_note_type(db, bridge, desktop):
    doc, (bad,) = add_document(db, [("accepted", "Vanished", {"Front": "Q?"})])
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.errors[0]["reason"] == "type de note « Vanished » absent de la collection"


def test_api(anki_settings, desktop, db):
    s = Settings(**{**anki_settings.model_dump(), "anki_sync_on_startup": False})
    with TestClient(create_app(s)) as c:
        c.post("/api/auth/login", json={"password": UI_PASSWORD})
        doc, _ = add_document(db, [BASIC])
        assert c.post("/api/documents/999/send-to-anki").status_code == 404
        r = c.post(f"/api/documents/{doc}/send-to-anki")
        assert r.status_code == 200, r.text
        assert (r.json()["added"], r.json()["status"]) == (1, "in_anki")
        with c.app.state.anki.session():
            assert c.post(f"/api/documents/{doc}/send-to-anki").status_code == 409


def test_api_not_configured(settings):
    with TestClient(create_app(settings)) as c:
        c.post("/api/auth/login", json={"password": UI_PASSWORD})
        assert c.post("/api/documents/1/send-to-anki").status_code == 503


def test_a_pending_note_is_not_marked_synced(db, bridge, desktop):
    """A sync may report no changes while a note is still local (usn -1): it must stay added_local,
    so that it is re-added after the next full download instead of being lost."""
    doc, (draft,) = add_document(db, [BASIC])
    guid = anki_export.guid_for(anki_export.instance_id(db), draft)
    with bridge.session() as col:  # added locally, never pushed
        note = anki_export.build_note(col, db.execute("SELECT * FROM card_drafts WHERE id = ?", (draft,)).fetchone(), guid)
        col.add_note(note, col.decks.id("Test::Deck"))
        db.execute("UPDATE card_drafts SET anki_state = 'added_local', anki_guid = ? WHERE id = ?", (guid, draft))
        assert anki_export.mark_synced(db, col, NOW) == 0
    assert state(db, draft)["anki_state"] == "added_local"
    bridge.sync()  # a real push: now it is synced
    assert state(db, draft)["anki_state"] == "synced"


def generated_for(db, draft_id, name="Basic", stock_kind=1, fields=("Front", "Back")):
    """Attach a job whose context records the note type the card was generated for."""
    ctx = {"note_types": [{"id": 1, "name": name, "kind": "standard", "fields": list(fields), "sort_field": fields[0],
                           "stock_kind": stock_kind, "has_source_field": False}]}
    job = db.execute("INSERT INTO jobs (kind, model, payload_json, status, created_at, context_json)"
                     " VALUES ('generate', 'm', '{}', 'done', 0, ?)", (json.dumps(ctx),)).lastrowid
    db.execute("UPDATE card_drafts SET job_id = ? WHERE id = ?", (job, draft_id))


def localize_basic(desktop, bridge):
    """The desktop's Basic becomes a French "Basique" (Recto, Verso); the app downloads it."""
    nt = desktop.col.models.by_name("Basic")
    nt["name"] = "Basique"
    desktop.col.models.rename_field(nt, nt["flds"][0], "Recto")
    desktop.col.models.rename_field(nt, nt["flds"][1], "Verso")
    desktop.col.models.update_dict(nt)
    desktop.sync()
    bridge.reset()  # a fresh download of the localized collection
    names = {n.name for n in bridge.snapshot().notetypes}
    assert "Basique" in names and "Basic" not in names


def test_note_type_found_again_by_stock_kind(db, bridge, desktop):
    """Reported case: cards generated for "Basic" while the collection names it "Basique"."""
    localize_basic(desktop, bridge)
    doc, (basic,) = add_document(db, [BASIC])
    generated_for(db, basic)
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert (result.added, result.errors) == (1, [])
    note = desktop_notes(desktop)[state(db, basic)["anki_guid"]]
    assert note.note_type()["name"] == "Basique"
    assert (note["Recto"], note["Verso"]) == ("Which calls? (2)", "<ul><li>Joker</li><li>Bingo</li></ul>")


def test_note_type_without_generation_context_is_not_guessed(db, bridge, desktop):
    localize_basic(desktop, bridge)
    doc, (basic,) = add_document(db, [BASIC])
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 0 and "Basic" in result.errors[0]["reason"]


def test_unpushed_card_missing_from_the_copy_is_re_added(db, bridge, desktop):
    """added_local but absent from the collection (it never reached the server): the next send adds it."""
    doc, (basic,) = add_document(db, [BASIC])
    guid = anki_export.guid_for(anki_export.instance_id(db), basic)
    db.execute("UPDATE card_drafts SET anki_state = 'added_local', anki_guid = ? WHERE id = ?", (guid, basic))
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 1
    assert state(db, basic)["anki_state"] == "synced"
    assert guid in desktop_notes(desktop)


def test_remove_document_notes_only_touches_that_document(db, bridge, desktop):
    doc1, (a,) = add_document(db, [BASIC], deck="Deck::One")
    doc2, (b,) = add_document(db, [EDITED], deck="Deck::Two")
    anki_export.send_document(db, bridge, doc1, NOW)
    anki_export.send_document(db, bridge, doc2, NOW)
    guid_a, guid_b = state(db, a)["anki_guid"], state(db, b)["anki_guid"]
    assert {guid_a, guid_b} <= set(desktop_notes(desktop))

    assert anki_export.remove_document_notes(db, bridge, doc1) == 1
    desktop.sync()
    assert find_note_by_guid(desktop.col, guid_a) is None
    assert find_note_by_guid(desktop.col, guid_b) is not None
    assert desktop.col.find_notes("\"Front:Seed\"")  # the user's own notes untouched
    assert anki_export.remove_document_notes(db, bridge, doc1) == 0  # already gone: nothing to do


def test_delete_api_with_anki(anki_settings, desktop, db):
    with TestClient(create_app(anki_settings)) as client:
        client.post("/api/auth/login", json={"password": UI_PASSWORD})
        doc, (a,) = add_document(db, [BASIC])
        client.post(f"/api/documents/{doc}/send-to-anki")
        guid = state(db, a)["anki_guid"]
        assert client.delete(f"/api/documents/{doc}?anki=true").status_code == 204
        assert client.get(f"/api/documents/{doc}").status_code == 404
    desktop.sync()
    assert find_note_by_guid(desktop.col, guid) is None


def test_delete_api_with_anki_not_configured_deletes_nothing(settings, db):
    with TestClient(create_app(settings)) as client:
        client.post("/api/auth/login", json={"password": UI_PASSWORD})
        doc, _ = add_document(db, [BASIC])
        assert client.delete(f"/api/documents/{doc}?anki=true").status_code == 503
        assert client.get(f"/api/documents/{doc}").status_code == 200


def test_deck_changed_between_two_sends(db, bridge, desktop):
    doc, (first, second) = add_document(db, [BASIC, ("to_review", "Basic", {"Front": "Later?", "Back": "yes"})])
    anki_export.send_document(db, bridge, doc, NOW)
    db.execute("UPDATE documents SET deck = 'New::Place' WHERE id = ?", (doc,))
    db.execute("UPDATE card_drafts SET status = 'accepted' WHERE id = ?", (second,))
    anki_export.send_document(db, bridge, doc, NOW)
    decks = {n["Front"]: desktop.col.decks.name(n.cards()[0].did) for n in desktop_notes(desktop).values()}
    assert decks == {"Which calls? (2)": "Test::Deck", "Later?": "New::Place"}  # cards in Anki are never moved


def test_filtered_deck_is_refused(db, bridge, desktop):
    desktop.col.decks.new_filtered("Filtered")
    desktop.sync()
    doc, (card,) = add_document(db, [BASIC], deck="Filtered")
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 0 and "paquet filtré" in result.errors[0]["reason"]
    assert state(db, card)["anki_state"] == "none"
    assert "Filtered" not in [d.name for d in bridge.snapshot().decks]


def test_a_deleted_document_never_lends_its_identity(db, desktop, bridge):
    """The notes of a deleted document stay in Anki: the next cards must not take their guid, hence their id."""
    from app.pipeline import generation

    old, _ = add_document(db, [BASIC], deck="Old")
    anki_export.send_document(db, bridge, old, NOW)
    documents.delete(db, old)

    new, _ = add_document(db, [], deck="New")
    chunk = generation.ChunkInput(id=db.execute("SELECT id FROM chunks WHERE document_id = ?", (new,)).fetchone()[0],
                                  doc_title="d", heading_path="", page_start=1, page_end=1, text="text")
    ctx = {"profile": {"name": "p", "deck": "New", "goal": "Pass the exam."}, "note_types": []}
    draft = generation.Draft(note_type="Basic", fields={"Front": "Another question?", "Back": "x"}, importance=3,
                             source_excerpt="", excerpt_found=True)
    generation.insert_drafts(db, None, chunk, ctx, [draft])
    db.execute("UPDATE card_drafts SET status = 'accepted'")
    result = anki_export.send_document(db, bridge, new, NOW)
    assert (result.added, result.already_present) == (1, 0)
    assert len(desktop_notes(desktop)) == 2


def test_new_ids_also_go_past_the_notes_seen_in_anki(db):
    """Documents deleted before the ids were remembered: the copy of the collection still knows their notes."""
    instance = anki_export.instance_id(db)
    for n, guid in enumerate([f"cf-{instance}-41", "cf-00000000-900", "someone-else"]):
        db.execute("INSERT INTO anki_notes VALUES (?, ?, 0, '', '', '')", (n, guid))
    assert documents.next_draft_id(db) == 42


def test_one_sub_deck_per_part(db, bridge, desktop):
    doc, (first, second) = add_document(db, [BASIC, ("to_review", "Basic", {"Front": "Later?", "Back": "yes"})])
    other = db.execute("INSERT INTO chunks (document_id, idx, text, part_no, part) VALUES (?, 1, 'more', 1, 'Radio')",
                       (doc,)).lastrowid
    db.execute("UPDATE chunks SET part = 'Engines' WHERE idx = 0 AND document_id = ?", (doc,))
    db.execute("UPDATE documents SET subdecks = 1 WHERE id = ?", (doc,))
    db.execute("UPDATE card_drafts SET chunk_id = ? WHERE id = ?", (other, second))
    anki_export.send_document(db, bridge, doc, NOW)
    db.execute("UPDATE documents SET subdecks = 0 WHERE id = ?", (doc,))
    db.execute("UPDATE card_drafts SET status = 'accepted' WHERE id = ?", (second,))
    anki_export.send_document(db, bridge, doc, NOW)
    decks = {n["Front"]: desktop.col.decks.name(n.cards()[0].did) for n in desktop_notes(desktop).values()}
    assert decks == {"Which calls? (2)": "Test::Deck::Engines", "Later?": "Test::Deck"}  # never moved once there
