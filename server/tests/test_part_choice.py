"""A new document is one part until the user cuts it: at its headings when asked, by a plan, or by hand (0.10.0)."""

from tests.pdf_factory import PageSpec
from tests.test_generation_api import app_client  # noqa: F401
from tests.test_independent_parts import Doc

PAGES = [(PageSpec().heading(f"{n}. Chapitre", 16) if n in (1, 3) else PageSpec()).paragraph(6, tag=f"P{n}") for n in range(1, 5)]


def test_the_headings_start_parts_only_when_asked(app_client):  # noqa: F811
    d = Doc(app_client, PAGES)
    assert [p["pages"] for p in d.parts()] == [[1, 4]]  # one part: the whole document
    doc = d.get("")
    assert doc["auto_parts"] is False and doc["strict_parts"] is True
    toc = app_client.get(f"/api/documents/{d.id}/layout").json()
    assert sum(1 for p in toc["pages"] for line in p["lines"] if line.get("heading") == 1) >= 2  # the headings are known

    assert d.rules(auto_parts=True).status_code == 200  # "Depuis les grands titres"
    d.extract()
    assert [(p["name"], p["pages"]) for p in d.parts()] == [("1. Chapitre", [1, 2]), ("3. Chapitre", [3, 4])]
    listed = next(x for x in app_client.get("/api/documents").json() if x["id"] == d.id)
    assert listed["auto_parts"] is True

    assert d.rules(auto_parts=False).status_code == 200  # "Ne plus couper aux titres"
    d.extract()
    assert [p["pages"] for p in d.parts()] == [[1, 4]]


def test_documents_of_before_keep_their_headings(app_client):  # noqa: F811
    """No "auto_parts" in the rules of a document of before 0.10.0: its headings still start parts; a new one says false."""
    from app.pipeline import pdf

    assert pdf.Rules.parse({"pages": {}, "zones": [], "strict_parts": True}).auto_parts is True
    d = Doc(app_client, PAGES)
    assert d.rules(cuts=[]).status_code == 200  # saved again: the choice stays
    assert app_client.get(f"/api/documents/{d.id}/layout").json()["rules"]["auto_parts"] is False
