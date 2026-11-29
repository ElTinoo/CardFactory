import pytest

from app import documents
from app.config import Settings
from app.pipeline import extractor
from app.pipeline.pdf import ExtractionError
from tests.pdf_factory import PageSpec, build, to_bytes


def pdf_bytes(sections=3):
    page = PageSpec()
    for i in range(sections):
        page.heading(f"{i + 1}. Section {i + 1}").paragraph(tag=f"S{i + 1}")
    return to_bytes(build([page]))


def put(settings, db, data: bytes, name="doc.pdf", sha="a" * 64):
    settings.files_dir.mkdir(parents=True, exist_ok=True)
    extractor.file_path(settings, sha).write_bytes(data)
    return documents.create(db, filename=name, sha256=sha, size_bytes=len(data), now=0)


def test_child_process_extracts(settings, tmp_path):
    path = tmp_path / "x.pdf"
    path.write_bytes(pdf_bytes())
    result = extractor.run_extraction(path, target_tokens=1500, settings=settings)
    assert result["page_count"] == 1
    assert "S2" in result["chunks"][0]["text"]


def test_child_process_reports_broken_pdf(settings, tmp_path):
    path = tmp_path / "x.pdf"
    path.write_bytes(b"%PDF-1.7 broken")
    with pytest.raises(ExtractionError, match="illisible"):
        extractor.run_extraction(path, target_tokens=1500, settings=settings)


def test_child_process_memory_limit(settings, tmp_path):
    path = tmp_path / "x.pdf"
    path.write_bytes(pdf_bytes())
    tight = Settings(**{**settings.model_dump(), "extract_max_memory_mb": 1})
    with pytest.raises(ExtractionError):
        extractor.run_extraction(path, target_tokens=1500, settings=tight)


def test_child_process_timeout(settings, tmp_path, monkeypatch):
    path = tmp_path / "x.pdf"
    path.write_bytes(pdf_bytes())
    slow = Settings(**{**settings.model_dump(), "extract_timeout": 1})

    real_run = extractor.subprocess.run

    def sleepy(cmd, **kw):  # a child that hangs
        return real_run([cmd[0], "-c", "import time; time.sleep(5)"], **kw)

    monkeypatch.setattr(extractor.subprocess, "run", sleepy)
    with pytest.raises(ExtractionError, match="trop longue"):
        extractor.run_extraction(path, target_tokens=1500, settings=slow)


def test_child_process_crash(settings, tmp_path, monkeypatch):
    path = tmp_path / "x.pdf"
    path.write_bytes(pdf_bytes())
    real_run = extractor.subprocess.run

    def crashing(cmd, **kw):  # e.g. MuPDF segfault: killed by a signal
        return real_run([cmd[0], "-c", "import os, signal; os.kill(os.getpid(), signal.SIGSEGV)"], **kw)

    monkeypatch.setattr(extractor.subprocess, "run", crashing)
    with pytest.raises(ExtractionError, match="signal"):
        extractor.run_extraction(path, target_tokens=1500, settings=settings)


def test_process_next_stores_pages_and_chunks(settings, db):
    doc_id = put(settings, db, pdf_bytes())
    ex = extractor.Extractor(settings)
    assert ex.process_next() == doc_id
    row = documents.get(db, doc_id)
    assert (row["status"], row["pages"], row["error"]) == ("chunked", 1, None)
    assert row["title"]
    assert len(documents.pages(db, doc_id)) == 1
    assert documents.chunks(db, doc_id)
    assert ex.process_next() is None  # nothing left


def test_process_next_marks_errors_and_goes_on(settings, db):
    bad = put(settings, db, b"%PDF-1.7 broken", sha="b" * 64)
    good = put(settings, db, pdf_bytes(), sha="c" * 64)
    ex = extractor.Extractor(settings)
    assert ex.process_next() == bad
    assert ex.process_next() == good
    assert documents.get(db, bad)["status"] == "error"
    assert "illisible" in documents.get(db, bad)["error"]
    assert documents.get(db, good)["status"] == "chunked"


def test_missing_file_is_an_error(settings, db):
    doc_id = documents.create(db, filename="gone.pdf", sha256="d" * 64, size_bytes=1, now=0)
    extractor.Extractor(settings).process_next()
    assert documents.get(db, doc_id)["status"] == "error"


def test_reextract_replaces_chunks_with_new_target(settings, db):
    page = PageSpec()
    for i in range(12):
        if page.y > 700:
            break
        page.heading(f"{i + 1}. Topic").paragraph(tag=f"T{i}")
    doc_id = put(settings, db, to_bytes(build([page])))
    ex = extractor.Extractor(settings)
    ex.process_next()
    before = len(documents.chunks(db, doc_id))
    documents.requeue(db, doc_id, 200)
    ex.process_next()
    after = documents.chunks(db, doc_id)
    assert len(after) > before
    assert [c["idx"] for c in after] == list(range(len(after)))
    assert documents.get(db, doc_id)["chunk_target_tokens"] == 200


def test_reset_stale(settings, db):
    doc_id = put(settings, db, pdf_bytes())
    db.execute("UPDATE documents SET status = 'extracting' WHERE id = ?", (doc_id,))
    assert documents.reset_stale(db) == 1
    assert documents.get(db, doc_id)["status"] == "uploaded"
