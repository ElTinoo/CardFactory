"""Pages read by the vision model: images import, ocr jobs, validated texts in the chunking."""

import base64
import json

import pymupdf
import pytest

from app import reading
from app.llm.request import LLMRequest, Message
from app.pipeline import pdf
from app.queue import InvalidResult
from tests.gen_helpers import raw
from tests.pdf_factory import PageSpec, build, to_bytes
from tests.test_documents_api import extract_all, upload
from tests.test_generation_api import AUTH, app_client, profile_id  # noqa: F401  (fixture)

BLOCKS = {"blocks": [
    {"type": "heading", "level": 1, "text": "Tortilla"},
    {"type": "paragraph", "level": 0, "text": "Les pommes de terre sont cuites au four."},
    {"type": "table", "level": 0, "text": "| | Classique |\n|---|---|\n| Kcal | 558 |"},
    {"type": "heading", "level": 2, "text": "Étapes"},
    {"type": "list", "level": 0, "text": "1. Préchauffez le four à 190 °C.\n2. Battez les œufs."},
    {"type": "figure", "level": 0, "text": "Une poêle."},
]}


def image(text="scan", w=300, h=400, fmt="jpeg") -> bytes:
    doc = pymupdf.open()
    doc.new_page(width=w, height=h).insert_text((40, 60), text, fontsize=24)
    return doc[0].get_pixmap().tobytes(fmt)


def upload_images(client, *images):
    return client.post("/api/documents/images", files=[("files", (f"scan{i}.jpg", d, "image/jpeg")) for i, d in enumerate(images)])


def scanned(client, n=2) -> int:
    r = upload_images(client, *[image(f"scan {i}") for i in range(n)])
    assert r.status_code == 201, r.text
    extract_all(client)
    return r.json()["id"]


def lease(client, n=10):
    return client.post(f"/api/worker/lease?max={n}", json={"worker_id": "w"}, headers=AUTH).json()["jobs"]


def answer(client, job, data=BLOCKS):
    body = raw(data) if isinstance(data, str) else raw(json.dumps(data))
    return client.post(f"/api/worker/jobs/{job['id']}/result", json=body, headers=AUTH)


def chunks_text(client, doc):
    return "\n".join(c["text"] for c in client.get(f"/api/documents/{doc}/chunks").json())


# --- images ------------------------------------------------------------------------------------


def test_images_become_one_document(app_client, settings):
    images = [image("un"), image("deux", 400, 300, "png")]
    r = upload_images(app_client, *images)
    assert r.status_code == 201, r.text
    extract_all(app_client)
    doc = app_client.get(f"/api/documents/{r.json()['id']}").json()
    assert (doc["pages"], doc["ocr_pages"], doc["status"], doc["chunk_count"]) == (2, 2, "chunked", 0)
    sizes = [(p["width"], p["height"]) for p in app_client.get(f"/api/documents/{doc['id']}/layout").json()["pages"]]
    assert sizes[0][0] < sizes[0][1] and sizes[1][0] > sizes[1][1]
    assert upload_images(app_client, *images).status_code == 409  # same images
    assert upload_images(app_client, *images[::-1]).status_code == 201  # another order: another document
    assert not list((settings.files_dir / ".incoming").iterdir())


def test_camera_orientation_is_applied(app_client):
    data = image("couché", 400, 300)
    exif = b"Exif\x00\x00MM\x00*\x00\x00\x00\x08\x00\x01\x01\x12\x00\x03\x00\x00\x00\x01\x00\x06\x00\x00\x00\x00\x00\x00"
    rotated = data[:2] + b"\xff\xe1" + (len(exif) + 2).to_bytes(2, "big") + exif + data[2:]
    doc = upload_images(app_client, rotated).json()["id"]
    extract_all(app_client)
    page = app_client.get(f"/api/documents/{doc}/layout").json()["pages"][0]
    assert page["height"] > page["width"]


def test_bad_images_are_refused(app_client, settings):
    assert upload_images(app_client, b"GIF89a....").status_code == 415
    r = upload_images(app_client, image(), b"\xff\xd8\xff" + b"garbage" * 20)
    assert r.status_code == 422, r.text
    assert not list((settings.files_dir / ".incoming").iterdir()) and not list(settings.files_dir.glob("*.pdf"))


# --- reading -------------------------------------------------------------------------------------


def test_read_correct_validate_generate(app_client, db):
    doc = scanned(app_client)
    assert app_client.post(f"/api/documents/{doc}/reading", json={}).json() == {"jobs": 2}
    assert app_client.post(f"/api/documents/{doc}/reading", json={}).json() == {"jobs": 0}  # already queued
    # no picture in the database; rendered for the worker
    assert "page:" in db.execute("SELECT payload_json FROM jobs").fetchone()[0]
    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert r.status_code == 409 and "lecture" in r.json()["detail"]

    jobs = lease(app_client)
    assert [j["kind"] for j in jobs] == ["ocr", "ocr"]
    sent = base64.b64decode(jobs[0]["request"]["body"]["messages"][1]["images"][0])
    pix = pymupdf.Pixmap(sent)
    assert sent.startswith(b"\xff\xd8") and pix.width == reading.IMAGE_WIDTH
    assert answer(app_client, jobs[0]).json()["status"] == "done"
    state = app_client.get(f"/api/documents/{doc}/reading").json()
    assert (state["active"], state["to_validate"]) == (1, 1) and state["pages"]["2"]["job"] == "running"
    text = state["pages"]["1"]["text"]
    assert text.startswith("# Tortilla\n\nLes pommes") and "\n\n## Étapes\n\n1. Pré" in text and "[Figure] Une poêle." in text
    answer(app_client, jobs[1], {"blocks": [{"type": "paragraph", "level": 0, "text": "Page deux."}]})

    # nothing joins the document before validation
    extract_all(app_client)
    assert chunks_text(app_client, doc) == ""
    fixed = text.replace("558", "559")
    assert app_client.put(f"/api/documents/{doc}/pages/1/text", json={"text": fixed, "validated": True}).status_code == 204
    extract_all(app_client)
    got = chunks_text(app_client, doc)
    assert "| Kcal | 559 |" in got and "1. Préchauffez le four à 190 °C.\n2. Battez" in got and "Page deux" not in got
    chunk = app_client.get(f"/api/documents/{doc}/chunks").json()[0]
    assert chunk["read_pages"] == [1] and chunk["heading_path"].startswith("Tortilla")
    detail = app_client.get(f"/api/documents/{doc}").json()
    assert (detail["title"], detail["ocr_pages"], detail["texts_to_validate"]) == ("Tortilla", 1, 1)
    assert app_client.get(f"/api/documents/{doc}/reading").json()["pages"]["1"]["edited"] is True

    assert app_client.post(f"/api/documents/{doc}/reading/validate").json() == {"validated": 1, "proposed_to": 0}
    extract_all(app_client)
    assert "Page deux." in chunks_text(app_client, doc)
    # the texts survive another chunking
    app_client.post(f"/api/documents/{doc}/reextract", json={"target_tokens": 400})
    extract_all(app_client)
    assert "559" in chunks_text(app_client, doc)
    # back to the page without text
    assert app_client.delete(f"/api/documents/{doc}/pages/1/text").status_code == 204
    extract_all(app_client)
    assert "559" not in chunks_text(app_client, doc)

    r = app_client.post(f"/api/documents/{doc}/generate", json={"profile_id": profile_id(app_client, "one")})
    assert r.status_code == 200, r.text
    # during the generation: the pages without a validated text can be read, not the others; nothing is validated
    assert app_client.post(f"/api/documents/{doc}/reading", json={"pages": [2]}).json() == {"jobs": 0}
    assert app_client.post(f"/api/documents/{doc}/reading", json={"pages": [1, 2]}).json() == {"jobs": 1}
    chunks_before = chunks_text(app_client, doc)
    for job in lease(app_client):
        if job["kind"] == "ocr":
            answer(app_client, job)
    assert app_client.get(f"/api/documents/{doc}/reading").json()["pages"]["1"]["validated"] is False
    assert app_client.post(f"/api/documents/{doc}/reading/validate").status_code == 409  # its part is being generated
    extract_all(app_client)
    assert chunks_text(app_client, doc) == chunks_before  # the chunks being generated do not move
    assert app_client.put(f"/api/documents/{doc}/pages/1/text", json={"text": "x", "validated": True}).status_code == 409


def test_reading_again_replaces_a_validated_text(app_client):
    doc = scanned(app_client, 1)
    app_client.post(f"/api/documents/{doc}/reading", json={})
    answer(app_client, lease(app_client)[0])
    app_client.post(f"/api/documents/{doc}/reading/validate")
    extract_all(app_client)
    assert "Tortilla" in chunks_text(app_client, doc)
    assert app_client.post(f"/api/documents/{doc}/reading", json={"pages": [1]}).json() == {"jobs": 1}
    answer(app_client, lease(app_client)[0], {"blocks": [{"type": "paragraph", "level": 0, "text": "Nouveau."}]})
    extract_all(app_client)
    state = app_client.get(f"/api/documents/{doc}/reading").json()
    assert state["pages"]["1"]["text"] == "Nouveau." and state["to_validate"] == 1
    assert chunks_text(app_client, doc) == ""  # to validate again


def test_failures_cancel_and_refusals(app_client, db, settings):
    doc = scanned(app_client, 2)
    url = f"/api/documents/{doc}"
    app_client.post(f"{url}/reading", json={"pages": [1]})
    for _ in range(3):
        answer(app_client, lease(app_client)[0], "not json")
    page = app_client.get(f"{url}/reading").json()["pages"]["1"]
    assert page["job"] == "failed" and "JSON" in page["error"]
    # why: the attempts and the last answer of the model, shown next to the page; counted on the home page
    assert page["failure"] == {"attempts": 3, "answer": "not json", "done_reason": "stop", "output_tokens": 100}
    assert next(d for d in app_client.get("/api/documents").json() if d["id"] == doc)["readings_failed"] == 1

    app_client.post(f"{url}/reading", json={})
    leased = lease(app_client, 1)[0]
    assert app_client.delete(f"{url}/reading").json() == {"cancelled": 2}
    assert answer(app_client, leased).status_code == 404

    assert app_client.post(f"{url}/reading", json={"pages": [9]}).status_code == 422
    assert app_client.put(f"{url}/pages/1/text", json={"text": "x", "validated": True}).status_code == 404  # never read
    assert app_client.put(f"{url}/pages/9/text", json={"text": "x", "validated": True}).status_code == 404

    # the PDF is gone: the job fails with its reason, the worker gets nothing
    app_client.post(f"{url}/reading", json={"pages": [2]})
    db.execute("UPDATE documents SET purged_at = 1 WHERE id = ?", (doc,))
    assert lease(app_client) == []
    assert "PDF d'origine" in app_client.get(f"{url}/reading").json()["pages"]["2"]["error"]
    assert app_client.delete(url).status_code == 204
    assert db.execute("SELECT (SELECT COUNT(*) FROM jobs) + (SELECT COUNT(*) FROM page_texts)").fetchone()[0] == 0


def test_a_retry_does_not_ask_the_same_thing_again(app_client):
    """At temperature 0, the same page gives the same unusable answer: the next attempts ask the tables as rows of cells."""
    doc = scanned(app_client, 1)
    assert app_client.post(f"/api/documents/{doc}/reading", json={"pages": [1]}).json() == {"jobs": 1}
    asked = []
    for attempt in (1, 2, 3):
        job = lease(app_client)[0]
        body = job["request"]["body"]
        asked.append((body["options"]["temperature"], body["format"] == reading.ROWS_SCHEMA, "`rows`" in body["messages"][0]["content"]))
        assert body["messages"][1]["images"][0].startswith("/9j/")  # the page, at every attempt
        if attempt < 3:
            answer(app_client, job, '{"blocks": [{"type": "table", "level": 0, "text": "| a | | | |')  # cut by the engine
    assert asked == [(0, False, False), (0, True, True), (0.3, True, True)]
    assert answer(app_client, job, {"blocks": [{"type": "heading", "level": 1, "text": "Titre"},
                                               {"type": "table", "rows": [["a", "b"], ["1", "2"]]}]}).json()["status"] == "done"
    page = app_client.get(f"/api/documents/{doc}/reading").json()["pages"]["1"]
    assert page["text"] == "# Titre\n\n| a | b |\n|---|---|\n| 1 | 2 |"
    assert page["prompt_version"] == reading.prompt("ocr-rows")[0]


def test_the_retry_of_a_figure_is_only_warmer():
    request = LLMRequest(messages=[Message(role="system", content="s")], output_schema=reading.ZONE_SCHEMA, num_ctx=8192, temperature=0)
    assert reading.retried(request, 1) is request
    assert reading.retried(request, 2) == request.model_copy(update={"temperature": 0.3})


def test_a_text_changed_during_the_extraction_is_not_lost(app_client, db):
    doc = scanned(app_client, 1)
    app_client.post(f"/api/documents/{doc}/reading", json={})
    answer(app_client, lease(app_client)[0])
    db.execute("UPDATE documents SET status = 'extracting' WHERE id = ?", (doc,))
    app_client.post(f"/api/documents/{doc}/reading/validate")
    assert app_client.get(f"/api/documents/{doc}").json()["status"] == "extracting"
    db.execute("UPDATE documents SET status = 'chunked' WHERE id = ?", (doc,))  # what store_extraction does
    assert reading.rechunk_if_changed(db, doc, {"texts": {}, "figures": {}}) is True
    extract_all(app_client)
    assert "Tortilla" in chunks_text(app_client, doc)


def test_renaming_survives_a_new_chunking(app_client):
    doc = upload(app_client, to_bytes(build([PageSpec().heading("Titre du PDF").paragraph(4)]))).json()["id"]
    extract_all(app_client)
    app_client.patch(f"/api/documents/{doc}", json={"title": "Mon cours"})
    app_client.post(f"/api/documents/{doc}/reextract", json={})
    extract_all(app_client)
    assert app_client.get(f"/api/documents/{doc}").json()["title"] == "Mon cours"


# --- pure functions -------------------------------------------------------------------------------


def test_a_read_page_takes_its_place_between_ordinary_pages():
    doc = build([PageSpec().heading("1. Avant").paragraph(4, tag="AVANT"), PageSpec().paragraph(3, tag="MAUVAIS"),
                 PageSpec().heading("2. Après").paragraph(4, tag="APRES")])
    ex = pdf.extract(doc, target_tokens=5000, texts={2: "## Sous-titre\nTexte lu.\n\n- a\n- b"})
    text = "\n".join(c.text for c in ex.chunks)
    assert "MAUVAIS" not in text and text.index("AVANT") < text.index("Texte lu.") < text.index("APRES")
    assert "## Sous-titre\n\nTexte lu.\n\n- a\n- b" in text
    assert ex.pages[1].read and not ex.pages[1].needs_ocr and ex.layout[1]["read"]
    out = pdf.extract(doc, target_tokens=5000, texts={2: "Texte lu."}, rules=pdf.Rules.parse({"pages": {"2": "exclude"}}))
    assert "Texte lu." not in "\n".join(c.text for c in out.chunks)  # the user's exclusion wins


def test_to_markdown_ignores_bad_blocks_and_refuses_bad_answers():
    data = {"blocks": [{"type": "heading", "level": 0, "text": "# T"}, {"type": "x", "text": "a"}, "b", {"type": "list", "text": " "}]}
    assert reading.to_markdown(data) == "# T"
    assert reading.to_markdown({"blocks": []}) == ""
    with pytest.raises(InvalidResult):
        reading.to_markdown({"text": "a"})


# --- figures -------------------------------------------------------------------------------------


def test_a_table_comes_as_rows_of_cells():
    table = lambda *rows: reading.to_markdown({"blocks": [{"type": "table", "rows": list(rows)}]})  # noqa: E731
    assert table(["Classe", "Durée\nde validité", "", ""], ["", "Début", "Fin"], ["", ""], ["SEP", "a|b", "31/08/03", " "]) == (
        "| Classe | Durée de validité |  |\n|---|---|---|\n|  | Début | Fin |\n| SEP | a\\|b | 31/08/03 |")
    assert table(["", ""], []) == "" and table() == "" and table("x", [1, None]) == ""
    # never cells without end: the schema limits them, and the answer fits in the tokens allowed
    rows = reading.ROWS_SCHEMA["properties"]["blocks"]["items"]["anyOf"][1]["properties"]["rows"]
    assert rows["maxItems"] * rows["items"]["maxItems"] * 4 < reading.MAX_TOKENS


def described(client, job, text="The zone is 10 NM wide.\n\n- height: 2500 FT"):
    return client.post(f"/api/worker/jobs/{job['id']}/result", json=raw(json.dumps({"description": text})), headers=AUTH)


def test_describe_a_figure(app_client, db):
    doc = upload(app_client, to_bytes(build([PageSpec().heading("1. Zones").paragraph(6, tag="TEXTE"),
                                             PageSpec().heading("2. Suite").paragraph(6, tag="SUITE")]))).json()["id"]
    extract_all(app_client)
    url = f"/api/documents/{doc}"
    r = app_client.post(f"{url}/zones", json={"page": 1, "x0": 50, "y0": 300, "x1": 250, "y1": 400})
    assert r.status_code == 201, r.text
    zone = r.json()["id"]
    assert app_client.post(f"{url}/zones/{zone}/reading").json() == {"jobs": 0}  # already queued
    job = lease(app_client)[0]
    message = job["request"]["body"]["messages"][1]
    pix = pymupdf.Pixmap(base64.b64decode(message["images"][0]))
    assert (pix.width, pix.height) == (1200, 600)  # 200 × 100 points, zoom capped at 6
    assert "TEXTE" in message["content"] and "SUITE" not in message["content"]
    described(app_client, job)
    state = app_client.get(f"{url}/reading").json()
    assert (state["pages"], state["active"], state["to_validate"]) == ({}, 0, 1)
    assert state["zones"][0]["text"].startswith("The zone is") and state["zones"][0]["page"] == 1
    extract_all(app_client)
    assert "[Figure]" not in chunks_text(app_client, doc)
    assert app_client.get("/api/documents").json()[0]["texts_to_validate"] == 1

    fixed = {"text": "La zone fait 10 NM.\n\n- hauteur : 2500 FT", "validated": True}
    assert app_client.put(f"{url}/zones/{zone}/text", json=fixed).json() == {"proposed_to": 0}  # no card yet
    extract_all(app_client)
    got = chunks_text(app_client, doc)
    assert "[Figure] La zone fait 10 NM.\n\n- hauteur : 2500 FT" in got  # added, nothing replaced
    assert got.index("TEXTE") < got.index("[Figure]") < got.index("SUITE")
    # next to a page read by the model, too
    app_client.post(f"{url}/reading", json={"pages": [1]})
    answer(app_client, lease(app_client)[0])
    assert app_client.post(f"{url}/reading/validate").json() == {"validated": 1, "proposed_to": 0}
    extract_all(app_client)
    got = chunks_text(app_client, doc)
    assert "Tortilla" in got and "[Figure] La zone" in got and "TEXTE" not in got

    assert app_client.delete(f"{url}/zones/{zone}").status_code == 204
    extract_all(app_client)
    assert "[Figure] La zone" not in chunks_text(app_client, doc)
    assert db.execute("SELECT COUNT(*) FROM jobs WHERE zone_id IS NOT NULL").fetchone()[0] == 0


def test_a_figure_on_a_page_without_text(app_client):
    doc = scanned(app_client, 1)
    url = f"/api/documents/{doc}"
    zone = app_client.post(f"{url}/zones", json={"page": 1, "x0": 10, "y0": 10, "x1": 300, "y1": 300}).json()["id"]
    assert app_client.post(f"{url}/reading", json={}).json() == {"jobs": 1}  # the page itself can still be read
    for _ in range(3):  # an empty description is retried, then fails
        for job in lease(app_client):
            if "Transcribe" in job["request"]["body"]["messages"][1]["content"]:
                app_client.post(f"/api/worker/jobs/{job['id']}/fail", json={"error": "x", "retryable": False}, headers=AUTH)
            else:
                described(app_client, job, " ")
    state = app_client.get(f"{url}/reading").json()
    assert state["zones"][0]["job"] == "failed" and state["zones"][0]["failure"]["attempts"] == 3
    assert state["pages"]["1"]["failure"]["answer"] is None  # the engine failed: no answer to show
    assert app_client.put(f"{url}/zones/{zone}/text", json={"text": "x", "validated": True}).status_code == 404
    assert app_client.post(f"{url}/zones/{zone}/reading").json() == {"jobs": 1}
    described(app_client, lease(app_client)[0])
    app_client.post(f"{url}/reading/validate")
    extract_all(app_client)
    detail = app_client.get(url).json()
    assert "[Figure]" in chunks_text(app_client, doc) and detail["ocr_pages"] == 0


def test_zone_refusals(app_client):
    doc = scanned(app_client, 1)
    box = {"x0": 10, "y0": 10, "x1": 100, "y1": 100}
    assert app_client.post(f"/api/documents/{doc}/zones", json={"page": 4, **box}).status_code == 404
    assert app_client.post(f"/api/documents/{doc}/zones", json={"page": 1, **box, "x1": 11}).status_code == 422
    assert app_client.post(f"/api/documents/{doc}/zones/99/reading").status_code == 404
    # outside the page: the job fails with its reason
    app_client.post(f"/api/documents/{doc}/zones", json={"page": 1, "x0": 5000, "y0": 10, "x1": 5100, "y1": 100})
    assert lease(app_client) == []
    assert "hors de la page" in app_client.get(f"/api/documents/{doc}/reading").json()["zones"][0]["error"]


def test_generate_before_everything_is_read_then_finish(app_client):
    """Cards from the pages read so far; the other pages read later only add chunks, the cards made stay."""
    from tests.test_generation_api import run_worker, single_cards

    def page_blocks(n):
        return {"blocks": [{"type": "heading", "level": 1, "text": f"Chapitre {n}"},
                           {"type": "paragraph", "level": 0, "text": f"Texte du chapitre {n}. " * 200}]}

    doc = scanned(app_client, 4)
    url = f"/api/documents/{doc}"
    app_client.post(f"{url}/reading", json={"pages": [1, 2]})
    for job in lease(app_client):
        answer(app_client, job, page_blocks(job["id"]))
    app_client.post(f"{url}/reading/validate")
    extract_all(app_client)
    first_chunks = {c["id"] for c in app_client.get(f"{url}/chunks").json()}
    assert len(first_chunks) == 2

    assert app_client.post(f"{url}/generate", json={"profile_id": profile_id(app_client, "one")}).status_code == 200
    run_worker(app_client, lambda stage: single_cards())
    drafts = app_client.get(f"{url}/drafts").json()
    kept = drafts[0]
    assert app_client.patch(f"/api/drafts/{kept['id']}", json={"action": "accept"}).status_code == 200

    # later: the other pages are read and validated
    assert app_client.post(f"{url}/reading", json={}).json() == {"jobs": 2}
    for job in lease(app_client):
        answer(app_client, job, page_blocks(job["id"]))
    app_client.post(f"{url}/reading/validate")
    extract_all(app_client)
    chunks = {c["id"] for c in app_client.get(f"{url}/chunks").json()}
    assert first_chunks < chunks and len(chunks) == 4  # the chunks with cards are the same rows
    changes = app_client.get(f"{url}/generation").json()["changes"]
    assert changes == {"chunks": 2, "replaced": 0, "kept": 0}
    r = app_client.post(f"{url}/generate-changes", json={"replace": 0})
    assert r.status_code == 200, r.text
    run_worker(app_client, lambda stage: single_cards())
    after = {d["id"]: d for d in app_client.get(f"{url}/drafts").json()}
    assert {d["id"] for d in drafts} < set(after) and after[kept["id"]]["status"] == "accepted"
    assert len(after) == 2 * len(drafts)
