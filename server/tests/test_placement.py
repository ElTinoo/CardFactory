"""Cards shown on the pages they come from."""

import json

from app import placement
from tests.test_documents_api import extract_all
from tests.test_generation_api import app_client, chunked_doc  # noqa: F401  (fixture)
from tests.test_reading import answer, lease, scanned


def add(db, doc, *excerpts) -> list[int]:
    chunk = db.execute("SELECT id FROM chunks WHERE document_id = ? ORDER BY idx LIMIT 1", (doc,)).fetchone()[0]
    return [db.execute("INSERT INTO card_drafts (chunk_id, note_type, fields_json, source_excerpt) VALUES (?, 'Basic', '{}', ?)",
                       (chunk, e)).lastrowid for e in excerpts]


def test_a_quote_is_found_whatever_its_form():
    segments = [placement._Segment(1, "Les replis s'appellent les <mark>crê-", line=4),
                placement._Segment(1, "tes</mark> ; « l'ATP » y est produit.", line=5)]
    text = placement._index(segments)

    def lines(excerpt):
        return sorted({segments[n].line for a, b in placement._find(text, excerpt) for n, _ in text.owner[a:b]})
    assert lines("LES CRÊTES") == [4, 5]
    assert lines("- “l’ATP” y est   produit") == [5]
    assert lines("Les replis […] y est produit") == [4, 5]
    assert lines("y est produit en grande") == [5]  # most of the quote is there
    assert lines("tout autre chose que cela") == [] and lines("") == []


def test_cards_on_the_lines_of_a_pdf(app_client, db):
    doc = chunked_doc(app_client, sections=1)
    layout = app_client.get(f"/api/documents/{doc}/layout").json()["pages"][0]["lines"]
    body = [i for i, x in enumerate(layout) if x["decision"] == "kept" and not x["heading"]]
    both = layout[body[0]]["text"][-20:] + " " + layout[body[1]]["text"][:20]
    ids = add(db, doc, both, layout[body[0]]["text"], "nothing like this anywhere", None)
    got = app_client.get(f"/api/documents/{doc}/placement").json()
    assert got["cards"] == {str(ids[0]): [{"page": 1, "lines": body[:2]}], str(ids[1]): [{"page": 1, "lines": body[:1]}]}
    assert got["unplaced"] == ids[2:]
    assert app_client.get("/api/documents/999/placement").status_code == 404


def test_cards_on_a_page_read_by_the_model_and_on_a_figure(app_client, db):
    doc = scanned(app_client, 1)
    app_client.post(f"/api/documents/{doc}/reading", json={})
    answer(app_client, lease(app_client)[0])
    zone = app_client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 50, "y0": 60, "x1": 250, "y1": 200}).json()["id"]
    answer(app_client, lease(app_client)[0], json.dumps({"description": "The zone is 10 NM wide."}))
    app_client.post(f"/api/documents/{doc}/reading/validate")
    extract_all(app_client)
    text = app_client.get(f"/api/documents/{doc}/reading").json()["pages"]["1"]["text"]
    a, b = add(db, doc, "Battez les oeufs." if "oeufs" in text else "Battez les œufs.", "zone is 10 NM wide")
    cards = app_client.get(f"/api/documents/{doc}/placement").json()["cards"]
    (start, end), = cards[str(a)][0]["ranges"]
    assert text[start:end] == "Battez les œufs" and cards[str(b)] == [{"page": 1, "zone": zone}]
