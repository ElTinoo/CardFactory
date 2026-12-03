"""Figures whose labels are hidden: masks, then notes in real Anki collections, by the sync and by .apkg."""

import base64
import json

import pymupdf
import pytest
from anki.collection import Collection

from app import anki_export, documents, occlusion
from app.anki_bridge.bridge import AnkiError
from app.pipeline.extractor import file_path
from app.queue import InvalidResult
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_anki_export import NOW, anki_settings, bridge, desktop, failing_second_sync, server  # noqa: F401
from tests.test_anki_package import export, import_, our_types
from tests.test_documents_api import extract_all
from tests.test_generation_api import app_client, chunked_doc, profile_id  # noqa: F401
from tests.test_reading import answer, lease, scanned

BOX = {"page": 1, "x0": 100, "y0": 100, "x1": 300, "y1": 200}
MASKS = [{"label": "Foc", "x0": 0.1, "y0": 0.2, "x1": 0.3, "y1": 0.3}, {"label": "Mât", "x0": 0.5, "y0": 0.2, "x1": 0.62, "y1": 0.3}]


def labels(*items, title="Le voilier"):
    return {"title": title, "labels": [{"label": n, "bbox_2d": b, "worth": w} for n, b, w in items]}


def figure(client, doc, masks=MASKS, **kw) -> int:
    r = client.post(f"/api/documents/{doc}/occlusions", json=BOX)
    assert r.status_code == 201, r.text
    r2 = client.put(f"/api/occlusions/{r.json()['id']}",
                    json={"masks": masks, "title": "Le <voilier>", "hide_all": True, "validated": True, **kw})
    assert r2.status_code == 204, r2.text
    return r.json()["id"]


def state(client, doc):
    return client.get(f"/api/documents/{doc}/reading").json()


# --- masks -------------------------------------------------------------------------------------


def test_masks_use_the_exact_text_of_the_pdf_when_there_is_some():
    data = labels(("Foc", [100, 200, 180, 240], True), ("Mât", [500, 500, 560, 540], True),
                  ("Figure 3", [0, 900, 100, 940], False), ("flat", [10, 10, 10, 12], True), ("out", [900, 900, 1200, 990], True))
    texts = [[0.102, 0.205, 0.185, 0.236], [0.4, 0.5, 0.9, 0.54]]  # the second one runs far beyond the label
    foc, mat, out = occlusion.masks_from(data, texts)
    assert (foc["label"], foc["x0"], foc["y0"], foc["x1"], foc["y1"]) == ("Foc", 0.097, 0.2, 0.19, 0.241)
    assert (mat["x0"], mat["x1"]) == (0.488, 0.572)  # the model's box, with its margin
    assert out["x1"] == 1.0
    assert len(occlusion.masks_from(labels(("1 m", [0, 0, 50, 50], False)), [])) == 1  # nothing worth it: all proposed
    assert occlusion.masks_from(labels(), []) == []
    with pytest.raises(InvalidResult):
        occlusion.masks_from({"title": "x"}, [])


def test_the_model_proposes_and_the_user_corrects(app_client, db):
    doc = scanned(app_client, 1)  # a photo without any text, hence without any chunk
    r = app_client.post(f"/api/documents/{doc}/occlusions", json={**BOX, "x1": 5000})
    fid = r.json()["id"]
    figure_ = state(app_client, doc)["occlusions"][0]
    assert (figure_["job"], figure_["masks"], figure_["x1"]) == ("waiting", None, 595.0)  # kept inside the page
    assert state(app_client, doc)["active"] == 1 and state(app_client, doc)["pages"] == {}
    assert app_client.post(f"/api/occlusions/{fid}/locate").json() == {"jobs": 0}

    job, = lease(app_client)
    sent = base64.b64decode(job["request"]["body"]["messages"][1]["images"][0])
    shown = app_client.get(f"/api/occlusions/{fid}/image")
    assert shown.headers["content-type"] == "image/jpeg" and shown.content == sent  # the model and the user see the same
    assert answer(app_client, job, labels(("Foc", [100, 200, 180, 240], True))).json()["status"] == "done"
    figure_ = state(app_client, doc)["occlusions"][0]
    assert (figure_["title"], figure_["masks"][0]["label"], figure_["validated"]) == ("Le voilier", "Foc", False)

    url = f"/api/occlusions/{fid}"
    good = {"masks": MASKS, "title": "Voilier", "hide_all": False, "validated": True}
    for bad in ({"masks": []}, {"masks": [{**MASKS[0], "x1": 1.2}]}, {"masks": [{**MASKS[0], "x1": 0.1001}]}):
        assert app_client.put(url, json={**good, **bad}).status_code == 409
    assert app_client.put(url, json=good).status_code == 204
    home = app_client.get("/api/documents").json()[0]
    assert (home["drafts_kept"], home["drafts_to_send"], home["drafts_to_export"]) == (2, 2, 2)  # one card per mask
    assert home["deck"] and home["status"] == "chunked"
    assert app_client.patch(f"/api/documents/{doc}", json={"deck": "Voile::Schémas"}).json()["deck"] == "Voile::Schémas"
    assert app_client.delete(url).status_code == 204
    assert app_client.delete(url).status_code == 404


def test_placing_the_masks_by_hand_drops_the_search(app_client):
    doc = scanned(app_client, 1)
    fid = app_client.post(f"/api/documents/{doc}/occlusions", json=BOX).json()["id"]
    job, = lease(app_client)
    assert app_client.put(f"/api/occlusions/{fid}", json={"masks": [], "validated": False}).status_code == 204
    assert answer(app_client, job, labels(("Foc", [1, 2, 300, 400], True))).status_code == 404  # too late
    assert state(app_client, doc)["occlusions"][0]["masks"] == []
    assert app_client.post(f"/api/occlusions/{fid}/locate").json() == {"jobs": 1}
    assert app_client.delete(f"/api/documents/{doc}/reading").json() == {"cancelled": 1}


def test_a_figure_of_a_pdf_gets_its_text_positions_and_locks_nothing(app_client, db):
    doc = chunked_doc(app_client, sections=1)
    line = next(x for x in app_client.get(f"/api/documents/{doc}/layout").json()["pages"][0]["lines"])
    box = {"page": 1, "x0": max(0, line["x0"] - 20), "y0": max(0, line["y0"] - 20), "x1": line["x1"] + 20, "y1": line["y1"] + 40}
    fid = app_client.post(f"/api/documents/{doc}/occlusions", json=box).json()["id"]
    texts = json.loads(db.execute("SELECT context_json FROM jobs WHERE occlusion_id = ?", (fid,)).fetchone()[0])["texts"]
    assert texts[0][0] == pytest.approx((line["x0"] - box["x0"]) / (box["x1"] - box["x0"]), abs=1e-3)
    # the generation starts all the same, and figures can still change then
    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert r.status_code == 200, r.text
    assert app_client.put(f"/api/occlusions/{fid}", json={"masks": MASKS, "validated": True}).status_code == 204
    assert app_client.delete(f"/api/documents/{doc}").status_code == 204
    assert db.execute("SELECT COUNT(*) FROM occlusions").fetchone()[0] == 0


# --- the sync -------------------------------------------------------------------------------------


@pytest.fixture
def ready(db, anki_settings):  # noqa: F811
    """A document (its PDF on disk) with one validated figure; no chunk, no card."""
    def make(name="Voile"):
        pdf = to_bytes(build([PageSpec().heading(name, 16).paragraph(3)]))
        doc = documents.create(db, filename=f"{name}.pdf", sha256=f"{len(name):064d}", size_bytes=len(pdf), now=NOW)
        path = file_path(anki_settings, f"{len(name):064d}")
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(pdf)
        db.execute("UPDATE documents SET status = 'validated', pages = 1, deck = 'Schémas' WHERE id = ?", (doc,))
        fid = occlusion.create(db, documents.get(db, doc), 1, (100, 60, 400, 200), anki_settings, NOW)
        occlusion.save(db, fid, MASKS, "Le <voilier>", True, True, anki_settings, NOW)
        return doc, fid
    return make


def row(db, fid):
    return db.execute("SELECT * FROM occlusions WHERE id = ?", (fid,)).fetchone()


def sync_media(desktop):  # noqa: F811
    from app.anki_bridge import AnkiBridge
    AnkiBridge._wait_for_media(desktop.col, 20)
    desktop.col.sync_media(desktop.auth)
    AnkiBridge._wait_for_media(desktop.col, 20)


def test_a_figure_reaches_the_other_devices_with_its_image(db, bridge, desktop, ready):  # noqa: F811
    doc, fid = ready()
    types = {e.name for e in desktop.col.models.all_names_and_ids()}
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert (result.added, result.errors, result.second_sync_error) == (2, [], None)
    assert (row(db, fid)["anki_state"], row(db, fid)["media_synced"]) == ("synced", 1)
    assert documents.get(db, doc)["status"] == "in_anki"

    desktop.sync()
    sync_media(desktop)
    note = desktop.col.get_note(desktop.col.find_notes("tag:src::*")[0])
    assert note.guid == f"cf-{anki_export.instance_id(db)}-f{fid}" and len(note.card_ids()) == 2
    assert note["Header"] == "Le &lt;voilier&gt;" and note["Back Extra"] == "Voile.pdf — p. 1"
    assert desktop.col.decks.name(note.cards()[0].did) == "Schémas"
    read = desktop.col.get_image_occlusion_note(note.id).note  # as Anki's own editor reads it
    assert read.image_data.startswith(b"\xff\xd8") and pymupdf.Pixmap(read.image_data).width in (1600, 1601)
    first, second = sorted(read.occlusions, key=lambda o: o.ordinal)  # in any order
    assert (first.ordinal, second.ordinal) == (1, 2) and read.occlude_inactive
    sides = {p.name: float(p.value) for p in first.shapes[0].properties if p.name != "oi"}
    assert sides == pytest.approx({"left": 0.1, "top": 0.2, "width": 0.2, "height": 0.1})
    assert {e.name for e in desktop.col.models.all_names_and_ids()} == types  # no note type added

    again = anki_export.send_document(db, bridge, doc, NOW)
    assert (again.added, again.already_present) == (0, 0)
    with pytest.raises(occlusion.OcclusionError):
        occlusion.save(db, fid, MASKS[:1], "", True, True, bridge.settings, NOW)
    assert anki_export.remove_document_notes(db, bridge, doc) == 1


def test_images_not_sent_are_sent_by_the_next_sync(db, bridge, desktop, ready, monkeypatch):  # noqa: F811
    doc, fid = ready()

    def down(col):
        raise AnkiError("synchro des images impossible : test")
    monkeypatch.setattr(bridge, "sync_media", down)
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 2 and "images" in result.second_sync_error
    assert (row(db, fid)["anki_state"], row(db, fid)["media_synced"]) == ("synced", 0)
    assert documents.get(db, doc)["status"] == "validated"  # so the PDF, hence the image, is not purged
    monkeypatch.undo()
    bridge.reset()  # even with the copy dropped meanwhile, media folder included
    assert row(db, fid)["media_synced"] == 1 and bridge.status.media_error is None
    assert documents.get(db, doc)["status"] == "in_anki"
    sync_media(desktop)
    assert desktop.col.media.have(f"cf-{anki_export.instance_id(db)}-f{fid}.jpg")


def test_a_real_failure_of_the_media_sync_is_reported(db, bridge, server):  # noqa: F811
    with bridge.session() as col:
        col.media.write_data("x.jpg", b"x")
        bridge._login(col)
        server.stop()
        with pytest.raises(AnkiError, match="images"):
            bridge.sync_media(col, timeout=20)


def test_a_collection_without_the_type_is_told_so(db, bridge, desktop, ready):  # noqa: F811
    desktop.col.models.remove(desktop.col.models.by_name("Image Occlusion")["id"])
    desktop.sync()
    bridge.sync()
    doc, fid = ready()
    result = anki_export.send_document(db, bridge, doc, NOW)
    assert result.added == 0 and "Gérer les types" in result.errors[0]["reason"]
    assert row(db, fid)["anki_state"] == "none"
    with bridge.session() as col:
        assert col.models.by_name("Image Occlusion") is None


def test_a_local_figure_survives_a_full_download(db, bridge, desktop, ready, monkeypatch):  # noqa: F811
    doc, fid = ready()
    restore = failing_second_sync(monkeypatch, bridge)
    assert anki_export.send_document(db, bridge, doc, NOW).second_sync_error
    restore()
    assert row(db, fid)["anki_state"] == "added_local"
    bridge.reset()
    bridge.sync()
    assert (row(db, fid)["anki_state"], row(db, fid)["media_synced"]) == ("synced", 1)
    desktop.sync()
    assert len(desktop.col.find_notes("tag:src::*")) == 1


# --- .apkg ----------------------------------------------------------------------------------------


def test_apkg_with_figures_again_and_again(app_client, tmp_path, clock, db):  # noqa: F811
    user = Collection(str(tmp_path / "user.anki2"))
    doc = scanned(app_client, 1)
    assert app_client.post(f"/api/documents/{doc}/apkg").status_code == 409
    first = figure(app_client, doc)
    path, n = export(app_client, doc, tmp_path)
    assert n == 2 and import_(user, path) == (1, 0) and import_(user, path) == (0, 0)
    assert state(app_client, doc)["occlusions"][0]["exported_at"]
    note = user.get_note(user.find_notes("")[0])
    assert len(note.card_ids()) == 2 and user.get_image_occlusion_note(note.id).note.image_data.startswith(b"\xff\xd8")
    assert user.models.get(note.mid)["originalStockKind"] == 6  # Anki offers its mask editor

    clock.advance(60)  # one mask more, and another figure: the note is updated, the type is not duplicated
    masks = [*MASKS, {"label": "Bôme", "x0": 0.5, "y0": 0.6, "x1": 0.7, "y1": 0.7}]
    assert app_client.put(f"/api/occlusions/{first}", json={"masks": masks, "validated": True}).status_code == 204
    assert state(app_client, doc)["occlusions"][0]["exported_at"] is None
    figure(app_client, doc)
    path, n = export(app_client, doc, tmp_path, "b")
    assert n == 5 and import_(user, path) == (1, 1)
    assert our_types(user) == ["CardFactory Image Occlusion"]
    note.load()
    assert len(note.card_ids()) == 3
    user.close()
    db.execute("UPDATE documents SET purged_at = 1")
    assert app_client.post(f"/api/documents/{doc}/apkg").status_code == 409  # no image any more
