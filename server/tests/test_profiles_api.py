import pytest

from app.profiles import load_profiles
from tests.test_documents_api import auth_client  # noqa: F401  (fixture)

SPEC = {"name": "mon-profil", "deck": "Mon::Paquet", "goal": "Retenir l'essentiel d'un cours de droit.",
        "language": "fr", "strategy": "two_pass", "note_types": ["Basic", "Cloze"], "tags": ["droit"]}


def test_create_update_duplicate_delete(auth_client):
    r = auth_client.post("/api/profiles", json=SPEC)
    assert r.status_code == 201, r.text
    p = r.json()
    assert (p["origin"], p["documents"], p["deck"]) == ("ui", 0, "Mon::Paquet")
    assert auth_client.post("/api/profiles", json=SPEC).status_code == 409  # name taken

    r = auth_client.put(f"/api/profiles/{p['id']}", json={**SPEC, "min_importance": 4, "instructions": "Court."})
    assert r.json()["min_importance"] == 4 and r.json()["instructions"] == "Court."

    copy = auth_client.post(f"/api/profiles/{p['id']}/duplicate").json()
    assert copy["name"] == "mon-profil-copie" and copy["min_importance"] == 4
    assert auth_client.post(f"/api/profiles/{p['id']}/duplicate").json()["name"] == "mon-profil-copie-2"

    assert auth_client.delete(f"/api/profiles/{copy['id']}").status_code == 204
    assert auth_client.get(f"/api/profiles/{copy['id']}").status_code == 404


@pytest.mark.parametrize("bad,where", [
    ({"name": "Pas Valide"}, "name"), ({"goal": "court"}, "goal"), ({"language": "de"}, "language"),
    ({"min_importance": 9}, "min_importance"), ({"unknown": 1}, "unknown"), ({"note_types": []}, "note_types"),
])
def test_validation(auth_client, bad, where):
    r = auth_client.post("/api/profiles", json={**SPEC, **bad})
    assert r.status_code == 422 and where in r.json()["detail"]


def test_editing_a_file_profile_makes_it_personal_and_survives_reload(auth_client, db, settings, tmp_path):
    pdir = tmp_path / "pdir"
    pdir.mkdir()
    (pdir / "fichier.yaml").write_text("name: fichier\ndeck: A\ngoal: Un objectif assez long.\n", encoding="utf-8")
    load_profiles(db, pdir)
    pid = db.execute("SELECT id FROM profiles WHERE name = 'fichier'").fetchone()[0]
    assert auth_client.get(f"/api/profiles/{pid}").json()["origin"] == "file"
    auth_client.put(f"/api/profiles/{pid}", json={"name": "fichier", "deck": "B", "goal": "Un objectif assez long."})
    load_profiles(db, pdir)  # the next startup
    p = auth_client.get(f"/api/profiles/{pid}").json()
    assert (p["origin"], p["deck"]) == ("ui", "B")


def test_a_used_profile_cannot_be_deleted(auth_client, db):
    p = auth_client.post("/api/profiles", json=SPEC).json()
    db.execute("INSERT INTO documents (filename, sha256, created_at, profile_id) VALUES ('d', 's', 0, ?)", (p["id"],))
    r = auth_client.delete(f"/api/profiles/{p['id']}")
    assert r.status_code == 409 and "utilisé" in r.json()["detail"]
    assert next(x for x in auth_client.get("/api/profiles").json() if x["id"] == p["id"])["documents"] == 1
