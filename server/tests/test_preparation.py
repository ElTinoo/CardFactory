"""Preparation of a document: the user's rules over the automatic ones, the layout, the API."""

import json

import pytest

from app.pipeline import pdf
from tests.pdf_factory import PageSpec, build, to_bytes, with_footer
from tests.test_documents_api import auth_client, extract_all, upload  # noqa: F401  (fixture)

pytestmark = pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0

FOOTER = "Confidential training material"


def pages(n=4):
    specs = []
    for i in range(n):
        p = PageSpec()
        p.heading(f"{i + 1}. Part P{i}").paragraph(3, tag=f"P{i}")
        specs.append(p)
    return with_footer(specs, FOOTER)


def extract(rules=None, n=4):
    return pdf.extract(build(pages(n)), target_tokens=1500, rules=pdf.Rules.parse(rules))


def text_of(ex):
    return "\n".join(c.text for c in ex.chunks)


def line_box(ex, page, needle):
    for line in ex.layout[page - 1]["lines"]:
        if needle in line["text"]:
            return line
    raise AssertionError(f"{needle!r} not on page {page}")


# --- extraction with rules -------------------------------------------------------------------------


def test_layout_shows_the_automatic_decisions():
    ex = extract()
    first = ex.layout[0]
    assert (first["page"], first["width"], first["height"]) == (1, 595.0, 842.0)
    assert line_box(ex, 1, FOOTER)["decision"] == "repeated"
    assert line_box(ex, 1, "1. Part P0")["heading"] == 1
    assert any(line["decision"] == "kept" for line in first["lines"])
    assert first["chunks"]


def test_excluding_a_page():
    ex = extract({"pages": {"2": "exclude"}})
    assert ex.pages[1].excluded == "user"
    assert "P1" not in text_of(ex) and "P2" in text_of(ex)
    assert {line["decision"] for line in ex.layout[1]["lines"]} <= {"page", "repeated", "page_number"}


def test_excluding_a_zone():
    box = line_box(extract(), 1, "1. Part P0")
    zone = {"page": 1, "mode": "exclude", "x0": 0, "y0": box["y0"] - 1, "x1": 595, "y1": box["y1"] + 1}
    ex = extract({"zones": [zone]})
    assert "1. Part P0" not in text_of(ex)
    assert line_box(ex, 1, "1. Part P0")["decision"] == "user"


def test_keeping_only_a_zone():
    box = line_box(extract(), 3, "3. Part P2")
    zone = {"page": 3, "mode": "keep", "x0": 0, "y0": box["y0"] - 1, "x1": 595, "y1": box["y1"] + 1}
    ex = extract({"zones": [zone]})
    assert "3. Part P2" in text_of(ex) and "P2" not in text_of(ex).replace("3. Part P2", "")
    assert "P3" in text_of(ex)  # other pages untouched


def test_restoring_an_automatically_removed_line():
    box = line_box(extract(), 2, FOOTER)
    zone = {"page": 2, "mode": "restore", "x0": 0, "y0": box["y0"] - 1, "x1": 595, "y1": box["y1"] + 1}
    ex = extract({"zones": [zone]})
    assert text_of(ex).count(FOOTER) == 1
    assert line_box(ex, 2, FOOTER)["decision"] == "kept"
    assert line_box(ex, 3, FOOTER)["decision"] == "repeated"


def test_forcing_a_page_in():
    toc = PageSpec()
    toc.heading("Contents")
    for i in range(6):
        toc.text(f"Chapter {i} .......... {i + 3}")
    body = PageSpec()
    body.heading("1. Body").paragraph(3, tag="B")
    doc = build([toc, body])
    assert pdf.extract(doc, target_tokens=1500).pages[0].excluded == "toc"
    ex = pdf.extract(build([toc, body]), target_tokens=1500, rules=pdf.Rules.parse({"pages": {"1": "include"}}))
    assert ex.pages[0].excluded is None and "Chapter 3" in text_of(ex)


@pytest.mark.parametrize("bad", [
    {"pages": {"x": "exclude"}}, {"pages": {"0": "exclude"}}, {"pages": {"1": "maybe"}},
    {"zones": [{"page": 1, "mode": "erase", "x0": 0, "y0": 0, "x1": 1, "y1": 1}]},
    {"zones": [{"page": 1, "mode": "keep", "x0": 5, "y0": 0, "x1": 1, "y1": 1}]},
    {"zones": [{"page": 1}]}, "nonsense",
])
def test_invalid_rules(bad):
    with pytest.raises(ValueError):
        pdf.Rules.parse(bad)


# --- API ------------------------------------------------------------------------------------------


@pytest.fixture
def doc_id(auth_client):
    doc = upload(auth_client, to_bytes(build(pages()))).json()
    extract_all(auth_client)
    return doc["id"]


def test_layout_and_preparation_api(auth_client, doc_id, settings):
    layout = auth_client.get(f"/api/documents/{doc_id}/layout").json()
    assert len(layout["pages"]) == 4 and layout["locked"] is None
    assert layout["rules"] == {"pages": {}, "zones": [], "strict_parts": True}  # new documents: strict parts

    r = auth_client.put(f"/api/documents/{doc_id}/preparation", json={"pages": {"2": "exclude"}, "zones": []})
    assert r.status_code == 200 and r.json()["status"] == "uploaded"
    extract_all(auth_client)
    doc = auth_client.get(f"/api/documents/{doc_id}").json()
    assert doc["status"] == "chunked"
    assert [p["excluded"] for p in doc["page_info"]][1] == "user"
    chunks = "\n".join(c["text"] for c in auth_client.get(f"/api/documents/{doc_id}/chunks").json())
    assert "P1" not in chunks
    assert auth_client.get(f"/api/documents/{doc_id}/layout").json()["rules"]["pages"] == {"2": "exclude"}


def test_preparation_refuses_bad_rules(auth_client, doc_id):
    assert auth_client.put(f"/api/documents/{doc_id}/preparation", json={"pages": {"9": "exclude"}}).status_code == 422
    assert auth_client.put(f"/api/documents/{doc_id}/preparation", json={"pages": {"1": "maybe"}}).status_code == 422
    bad_zone = {"page": 1, "mode": "keep", "x0": 10, "y0": 0, "x1": 5, "y1": 5}
    assert auth_client.put(f"/api/documents/{doc_id}/preparation", json={"zones": [bad_zone]}).status_code == 422


def test_page_image(auth_client, doc_id, settings):
    r = auth_client.get(f"/api/documents/{doc_id}/pages/1/image?w=500")
    assert r.status_code == 200 and r.headers["content-type"] == "image/png" and r.content[:8] == b"\x89PNG\r\n\x1a\n"
    assert auth_client.get(f"/api/documents/{doc_id}/pages/9/image").status_code == 404
    cached = list((settings.files_dir / "pages").rglob("*.png"))
    assert [p.name for p in cached] == ["1-480.png"]


def test_preparation_is_locked_while_generating(auth_client, doc_id, db):
    """A document from before 0.7.0 (no strict parts): any generation locks all of it."""
    db.execute("UPDATE documents SET status = 'generating', prep_rules_json = NULL WHERE id = ?", (doc_id,))
    assert "en cours" in auth_client.get(f"/api/documents/{doc_id}/layout").json()["locked"]
    r = auth_client.put(f"/api/documents/{doc_id}/preparation", json={"pages": {"1": "exclude"}})
    assert r.status_code == 409


def test_deleting_removes_layout_and_images(auth_client, doc_id, settings):
    auth_client.get(f"/api/documents/{doc_id}/pages/1/image")
    assert list((settings.files_dir / "layout").glob("*.json"))
    assert auth_client.delete(f"/api/documents/{doc_id}").status_code == 204
    assert not list((settings.files_dir / "layout").glob("*.json"))
    assert not list((settings.files_dir / "pages").rglob("*.png"))


def test_rules_survive_json_round_trip():
    rules = pdf.Rules.parse({"pages": {"3": "include"}, "zones": [{"page": 1, "mode": "keep", "x0": 1, "y0": 2, "x1": 3, "y1": 4}]})
    assert pdf.Rules.parse(json.loads(json.dumps(rules.to_dict()))) == rules
