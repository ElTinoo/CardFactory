"""A collection where our .apkg files were imported: the user's own note types win over "CardFactory …"."""

import time

import pytest

from app import anki_export, anki_package, profiles
from app.anki_bridge.bridge import OWN_TYPES, NoteType
from tests.test_anki_export import BASIC, NOW, add_document, anki_settings, bridge, desktop, server  # noqa: F401
from tests.test_occlusion import ready  # noqa: F401

FR = [NoteType(1, "Basique", "standard", ["Recto", "Verso"], "Recto", 1),
      NoteType(1764600000001, "CardFactory Basic", "standard", ["Front", "Back"], "Front", 1)]


def test_the_profile_finds_the_users_type():
    assert OWN_TYPES == {i: name for i, name, _ in anki_package.NOTE_TYPES.values()}
    assert profiles.find_note_type("Basic", FR).name == "Basique"
    assert profiles.find_note_type("Basic", FR[1:]).name == "CardFactory Basic"  # nothing else
    assert profiles.find_note_type("CardFactory Basic", FR).name == "CardFactory Basic"  # asked by name
    with pytest.raises(profiles.ProfileError, match="plusieurs types"):  # two types of the user: still their choice
        profiles.find_note_type("Basic", [*FR, NoteType(2, "Vocabulaire", "standard", ["A", "B"], "A", 1)])


def test_the_sync_uses_the_users_types(db, bridge, desktop, ready):  # noqa: F811
    time.sleep(1.1)  # Anki skips a sync when both sides changed in the same second
    models = desktop.col.models
    for stock, french in (("Basic", "Basique"), ("Image Occlusion", "Schéma à Remplir")):
        ours = models.copy(models.by_name(stock), add=False)
        ours["name"] = f"CardFactory {stock}"
        models.add_dict(ours)
        mine = models.by_name(stock)
        mine["name"] = french
        models.update_dict(mine)
    desktop.sync()
    bridge.sync()
    doc, fid = ready()
    chunk = db.execute("INSERT INTO chunks (document_id, idx, text) VALUES (?, 0, 't')", (doc,)).lastrowid
    job = db.execute("INSERT INTO jobs (kind, model, payload_json, created_at, context_json) VALUES ('generate', 'm', '{}', 0, ?)",
                     ('{"note_types": [{"name": "Basic", "kind": "standard", "stock_kind": 1}]}',)).lastrowid
    db.execute("INSERT INTO card_drafts (chunk_id, job_id, note_type, fields_json, status)"
               " VALUES (?, ?, 'Basic', '{\"Front\": \"Q?\", \"Back\": \"R\"}', 'accepted')", (chunk, job))
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.errors == [] and result.added == 3
    with bridge.session() as col:
        used = {col.models.get(col.get_note(n).mid)["name"] for n in col.find_notes("deck:Schémas")}
    assert used == {"Basique", "Schéma à Remplir"}
