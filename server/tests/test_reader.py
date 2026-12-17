"""Zones of interest circled while reading (docs/design.md §7, "The reader"): passages kept alone, important ones,
parts where only what is circled counts, and where the reading stopped."""

import json

from tests.gen_helpers import raw
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_documents_api import extract_all, upload
from tests.test_generation_api import AUTH, app_client  # noqa: F401  (fixture)
from tests.test_reading import lease, scanned

PASSAGE = {"blocks": [{"type": "paragraph", "level": 0, "text": "Le CDN reste valide tant qu'il n'est pas retiré."}]}
PAGE = {"blocks": [{"type": "heading", "level": 1, "text": "Navigabilité"},
                   {"type": "paragraph", "level": 0, "text": "L'annexe 8 contient les normes minimales."},
                   {"type": "paragraph", "level": 0, "text": "Le CDN reste valide tant qu'il n'est pas retiré."}]}


def answer(client, job, data):
    return client.post(f"/api/worker/jobs/{job['id']}/result", json=raw(json.dumps(data)), headers=AUTH)


def chunks(client, doc):
    return "\n".join(c["text"] for c in client.get(f"/api/documents/{doc}/chunks").json())


def text_doc(client):
    doc = upload(client, to_bytes(build([PageSpec().heading("1. Météo").paragraph(4, tag="UN"),
                                         PageSpec().paragraph(4, tag="DEUX"), PageSpec().paragraph(4, tag="TROIS")]))).json()["id"]
    extract_all(client)
    return doc


def line_box(client, doc, page, tag):
    """The box of the first line of `page` holding `tag`, a little larger."""
    layout = client.get(f"/api/documents/{doc}/layout").json()
    line = next(x for x in layout["pages"][page - 1]["lines"] if tag in x["text"])
    return {"x0": line["x0"] - 2, "y0": line["y0"] - 2, "x1": line["x1"] + 2, "y1": line["y1"] + 2}


def put_rules(client, doc, **rules):
    r = client.put(f"/api/documents/{doc}/preparation", json=rules)
    assert r.status_code == 200, r.text
    extract_all(client)


def test_an_important_zone_on_a_page_with_text(app_client):
    doc = text_doc(app_client)
    box = line_box(app_client, doc, 2, "DEUX")
    put_rules(app_client, doc, zones=[{"page": 2, "mode": "important", **box}])
    text = chunks(app_client, doc)
    assert text.count("<mark>") == 1 and "DEUX" in text.split("<mark>")[1].split("</mark>")[0]
    assert "TROIS" in text  # the rest stays


def test_only_what_is_circled_counts_in_a_part(app_client):
    doc = text_doc(app_client)
    box = line_box(app_client, doc, 2, "DEUX")
    cuts = [{"page": 0, "y": 0, "name": "Météo", "marked_only": True}]
    put_rules(app_client, doc, cuts=cuts)
    assert chunks(app_client, doc) == ""  # nothing circled yet: no text, the part stays
    parts = app_client.get(f"/api/documents/{doc}/parts").json()
    assert [(p["name"], p["marked_only"], p["state"]) for p in parts] == [("1. Météo", True, "empty")]  # named by its heading
    layout = app_client.get(f"/api/documents/{doc}/layout").json()
    assert {x["decision"] for x in layout["pages"][2]["lines"]} == {"unmarked"}

    put_rules(app_client, doc, cuts=cuts, zones=[{"page": 2, "mode": "keep", **box}])
    text = chunks(app_client, doc)
    assert "DEUX" in text and "UN" not in text.replace("DEUX", "") and "TROIS" not in text
    assert "Météo" in app_client.get(f"/api/documents/{doc}/chunks").json()[0]["heading_path"]  # the headings stay

    # a part after it, not marked_only, keeps everything
    put_rules(app_client, doc, cuts=[*cuts, {"page": 3, "y": 0, "cut": True, "name": "Suite"}],
              zones=[{"page": 2, "mode": "keep", **box}])
    assert "TROIS" in chunks(app_client, doc)


def test_a_passage_kept_from_a_scanned_page(app_client):
    doc = scanned(app_client, 2)
    url = f"/api/documents/{doc}"
    r = app_client.post(f"{url}/zones", json={"page": 1, "x0": 10, "y0": 10, "x1": 200, "y1": 100, "kind": "keep"})
    assert r.status_code == 201, r.text
    zone = r.json()["id"]
    job = lease(app_client)[0]
    assert job["request"]["body"]["messages"][1]["content"] == "Transcribe this page."  # read like a page, a piece of it
    assert answer(app_client, job, PASSAGE).json()["accepted"]
    state = app_client.get(f"{url}/reading").json()
    z = state["zones"][0]
    assert (z["kind"], z["validated"], state["to_validate"]) == ("keep", False, 1)  # to check, like a page
    assert app_client.put(f"{url}/zones/{zone}/text", json={"text": z["text"], "validated": True}).status_code == 200
    extract_all(app_client)
    assert chunks(app_client, doc) == "Le CDN reste valide tant qu'il n'est pas retiré."
    layout = app_client.get(f"{url}/layout").json()
    assert (layout["pages"][0]["needs_ocr"], layout["pages"][1]["needs_ocr"]) == (False, True)  # page 1 needs no reading


def test_an_important_passage_of_a_scanned_page(app_client):
    doc = scanned(app_client, 1)
    url = f"/api/documents/{doc}"
    app_client.post(f"{url}/reading", json={"pages": [1]})
    answer(app_client, lease(app_client)[0], PAGE)
    app_client.post(f"{url}/reading/validate")
    zone = app_client.post(f"{url}/zones", json={"page": 1, "x0": 10, "y0": 50, "x1": 200, "y1": 90, "kind": "important"}).json()["id"]
    answer(app_client, lease(app_client)[0], {"blocks": [{"type": "paragraph", "level": 0, "text": "Le C.D.N. reste valide tant qu'il n'est pas retire"}]})
    z = app_client.get(f"{url}/reading").json()["zones"][0]
    assert (z["kind"], z["validated"], z["found"]) == ("important", True, True)  # nothing to validate: it only finds its place
    extract_all(app_client)
    text = chunks(app_client, doc)
    assert "<mark>Le CDN reste valide tant qu'il n'est pas retiré</mark>." in text
    assert "<mark>" not in app_client.get(f"{url}/reading").json()["pages"]["1"]["text"]  # the page's text stays as validated

    # a passage not in the page's text: said, nothing highlighted
    app_client.post(f"{url}/zones/{zone}/reading")
    answer(app_client, lease(app_client)[0], {"blocks": [{"type": "paragraph", "level": 0, "text": "Tout autre chose, vraiment."}]})
    assert app_client.get(f"{url}/reading").json()["zones"][0]["found"] is False
    extract_all(app_client)
    assert "<mark>" not in chunks(app_client, doc)
    assert app_client.delete(f"{url}/zones/{zone}").status_code == 204


def test_where_the_reading_stopped(app_client):
    doc = text_doc(app_client)
    assert app_client.get(f"/api/documents/{doc}").json()["reader_page"] is None
    assert app_client.put(f"/api/documents/{doc}/reader", json={"page": 2}).status_code == 204
    assert app_client.get(f"/api/documents/{doc}").json()["reader_page"] == 2
    assert app_client.put(f"/api/documents/{doc}/reader", json={"page": 9}).status_code == 422
