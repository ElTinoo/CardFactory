import pymupdf
import pytest

from app.pipeline import pdf
from tests.pdf_factory import PageSpec, build, to_bytes, with_footer


def extract(pages, target_tokens=1500, **kw):
    return pdf.extract(build(pages, **kw), target_tokens=target_tokens)


def headings(ex):
    return [(h.level, h.text) for h in ex.headings]


def test_numbered_headings_on_three_levels():
    p = PageSpec().heading("1. Flight Procedures", 20).paragraph()
    p.heading("1.1 Start-up", 16).paragraph()
    p.heading("1.1.1 Radio checks", 13).paragraph(tag="RADIOCHECK")
    ex = extract([p])
    assert headings(ex) == [(1, "1. Flight Procedures"), (2, "1.1 Start-up"), (3, "1.1.1 Radio checks")]
    chunk = next(c for c in ex.chunks if "RADIOCHECK" in c.text)
    assert "### 1.1.1 Radio checks" in chunk.text


def test_unnumbered_headings_ranked_by_size():
    p = PageSpec().heading("Overview", 22).paragraph().heading("Details", 15).paragraph()
    p.heading("Another part", 22).paragraph()
    assert headings(extract([p])) == [(1, "Overview"), (2, "Details"), (1, "Another part")]


def test_number_and_title_split_in_two_runs():
    p = PageSpec()
    p.at(50, 80, "1.", size=20, font="hebo").at(80, 80, "General Procedures", size=20, font="hebo")
    p.y = 100
    p.paragraph()
    assert headings(extract([p]))[0] == (1, "1. General Procedures")


def test_repeated_footer_and_page_numbers_removed():
    pages = with_footer([PageSpec().heading(f"Part {i}").paragraph(tag=f"PART{i}") for i in range(4)])
    ex = extract(pages)
    text = "\n".join(c.text for c in ex.chunks)
    assert "Confidential" not in text
    assert any(line.startswith("Confidential training material") for line in ex.removed_lines)
    assert any(line.startswith("(numéros de page)") for line in ex.removed_lines)
    assert all(f"PART{i}" in text for i in range(4))


def test_numbered_slide_titles_survive_but_numbered_footers_do_not():
    pages = []
    for i in range(1, 6):
        p = PageSpec(y=20).heading(f"Part {i}", 24).paragraph(tag=f"BODY{i}")
        p.at(50, 830, f"Page {i} of 5", size=8)
        pages.append(p)
    ex = extract(pages, height=842)
    assert [h.text for h in ex.headings] == [f"Part {i}" for i in range(1, 6)]
    assert not any("of 5" in c.text for c in ex.chunks)
    assert all(f"BODY{i}" in "".join(c.text for c in ex.chunks) for i in range(1, 6))


def test_toc_page_with_separate_page_numbers_is_excluded():
    toc = PageSpec().heading("Contents", 20)
    for i, (title, page) in enumerate([("1. Introduction", 2), ("2. Launch", 3), ("3. Recovery", 4), ("4. Night", 5)]):
        y = 120 + i * 20
        toc.at(50, y, title).at(500, y, str(page))
    body = [PageSpec().heading(f"{i}. Chapter {i}").paragraph() for i in range(1, 5)]
    ex = extract([toc, *body])
    assert ex.pages[0].excluded == "toc"
    assert all("Contents" not in c.text for c in ex.chunks)
    assert [h.text for h in ex.headings][:1] == ["1. Chapter 1"]


def test_image_only_page_needs_ocr():
    ex = extract([PageSpec().heading("Text page").paragraph(), PageSpec(image=True)])
    assert (ex.pages[1].needs_ocr, ex.pages[1].image_count) == (True, 1)
    assert ex.pages[0].needs_ocr is False


def test_blank_page_is_excluded():
    ex = extract([PageSpec().heading("Text page").paragraph(), PageSpec()])
    assert ex.pages[1].excluded == "blank"


def test_table_row_is_one_line_and_not_a_heading():
    p = PageSpec().heading("Carriers").paragraph()
    p.at(50, 300, "CVN-71", size=13).at(150, 300, "Theodore Roosevelt", size=13).at(350, 300, "Rough Rider", size=13)
    ex = extract([p])
    assert "CVN-71 | Theodore Roosevelt | Rough Rider" in ex.chunks[0].text
    assert all("|" not in h.text for h in ex.headings)


def test_link_is_not_a_heading():
    p = PageSpec().heading("Sources").paragraph()
    p.text("NATOPS manual: https://example.org/natops.pdf", 14)
    assert [h.text for h in extract([p]).headings] == ["Sources"]


def test_hyphenated_line_break_is_joined():
    p = PageSpec().heading("Section").paragraph()
    p.text("The arresting gear absorbs the kinetic ener-", gap=8).text("gy of the aircraft in two seconds.")
    assert "kinetic energy of the aircraft" in extract([p]).chunks[0].text


# --- chunks ---------------------------------------------------------------------


def many_sections(n=12, sentences=3):
    pages, page = [], PageSpec()
    for i in range(n):
        if page.y > 600:
            pages.append(page)
            page = PageSpec()
        page.heading(f"{i + 1}. Topic {i + 1}", 16).paragraph(sentences, tag=f"P{i + 1}X")
    pages.append(page)
    return pages


def test_chunks_respect_target_and_never_cut_paragraphs():
    ex = extract(many_sections(), target_tokens=300)
    max_chars = 300 * pdf.CHARS_PER_TOKEN * 1.5
    assert len(ex.chunks) > 1
    assert all(len(c.text) <= max_chars for c in ex.chunks)
    for i in range(1, 13):
        holders = [c for c in ex.chunks if f"P{i}X" in c.text]
        assert len(holders) == 1, f"paragraph {i} split or lost"
    assert [c.idx for c in ex.chunks] == list(range(len(ex.chunks)))


def test_target_tokens_changes_the_chunking():
    small = extract(many_sections(), target_tokens=250)
    large = extract(many_sections(), target_tokens=5000)
    assert len(small.chunks) > len(large.chunks) == 1


def test_tiny_sections_are_merged():
    p = PageSpec().heading("Part one", 20).paragraph(4).heading("Divider", 20)
    p.heading("Part two", 20).paragraph(4)
    ex = extract([p], target_tokens=300)
    assert all(c.tokens >= 300 // 4 // 2 for c in ex.chunks)
    assert any("Divider" in c.text for c in ex.chunks)


def test_long_section_is_split_on_sentences():
    p = PageSpec().heading("Long", 20)
    for _ in range(6):
        p.paragraph(6)
    ex = extract([p], target_tokens=200)
    assert len(ex.chunks) > 2
    assert all(len(c.text) <= 200 * pdf.CHARS_PER_TOKEN * 1.5 + 20 for c in ex.chunks)
    assert all(c.heading_path == "Long" for c in ex.chunks)


def test_page_ranges():
    ex = extract(many_sections(20), target_tokens=300)
    assert ex.chunks[0].page_start == 1
    assert ex.chunks[-1].page_end == ex.page_count
    assert all(c.page_start <= c.page_end for c in ex.chunks)


def test_title_from_first_page():
    p = PageSpec().text("Carrier Operations Manual", 26).paragraph()
    assert extract([p]).title == "Carrier Operations Manual"


# --- errors -----------------------------------------------------------------------------


def write(tmp_path, data: bytes, name="doc.pdf"):
    path = tmp_path / name
    path.write_bytes(data)
    return str(path)


def test_encrypted_pdf(tmp_path):
    data = to_bytes(
        build([PageSpec().paragraph()]), encryption=pymupdf.PDF_ENCRYPT_AES_256, owner_pw="o", user_pw="secret"
    )
    with pytest.raises(pdf.ExtractionError, match="mot de passe"):
        pdf.extract_file(write(tmp_path, data), target_tokens=1500, max_pages=10)


@pytest.mark.parametrize("data", [b"%PDF-1.7\n garbage \x00\x01", b"not a pdf at all", b""])
def test_broken_pdf(tmp_path, data):
    with pytest.raises(pdf.ExtractionError):
        pdf.extract_file(write(tmp_path, data), target_tokens=1500, max_pages=10)


def test_too_many_pages(tmp_path):
    data = to_bytes(build([PageSpec().paragraph() for _ in range(3)]))
    with pytest.raises(pdf.ExtractionError, match="trop de pages"):
        pdf.extract_file(write(tmp_path, data), target_tokens=1500, max_pages=2)


def test_extraction_serializes(tmp_path):
    data = to_bytes(build([PageSpec().heading("Title").paragraph()]))
    d = pdf.extract_file(write(tmp_path, data), target_tokens=1500, max_pages=10).to_dict()
    assert set(d) >= {"title", "page_count", "pages", "chunks", "headings", "removed_lines"}
    assert set(d["chunks"][0]) == {"idx", "page_start", "page_end", "heading_path", "text", "part_no", "part"}


# --- parts ---------------------------------------------------------------------------------------


def _x(pages, target_tokens=1500, **kw):
    return pdf.extract(build(pages), target_tokens=target_tokens, **kw)


def _parts_doc():
    p1 = PageSpec().heading("1. Engines", 20).paragraph(3, tag="E1").heading("1.1 Start", 14).paragraph(3, tag="E2")
    p2 = PageSpec().heading("2. Radio", 20).paragraph(3, tag="R1").paragraph(3, tag="R2")
    return [p1, p2]


def _line(pages, page, tag):
    ex = _x(pages, target_tokens=1500)
    line = next(x for x in ex.layout[page - 1]["lines"] if tag in x["text"])
    return (line["y0"] + line["y1"]) / 2


def test_level_one_headings_make_the_parts_without_changing_the_chunks():
    ex = _x(_parts_doc(), target_tokens=1500)
    assert [(p.name, p.page, p.auto) for p in ex.parts] == [("1. Engines", 1, True), ("2. Radio", 2, True)]
    assert [(c.part_no, c.part) for c in ex.chunks] == [(0, "1. Engines"), (1, "2. Radio")]
    assert [p["name"] for p in ex.layout[1]["parts"]] == ["2. Radio"]


def test_a_cut_of_the_user_starts_a_part_and_splits_the_chunk():
    pages = _parts_doc()
    y = _line(pages, 2, "R2")
    ex = _x(pages, target_tokens=1500, rules=pdf.Rules.parse({"cuts": [{"page": 2, "y": y, "cut": True, "name": "Radio, suite"}]}))
    assert [p.name for p in ex.parts] == ["1. Engines", "2. Radio", "Radio, suite"]
    assert ex.parts[2].auto is False
    last = ex.chunks[-1]
    assert (last.part_no, last.part) == (2, "Radio, suite") and "R2" in last.text and "R1" not in last.text
    assert last.heading_path == "2. Radio"  # the passage keeps its heading for the model


def test_removing_a_cut_merges_two_parts():
    pages = _parts_doc()
    y = _line(pages, 2, "2. Radio")
    before = _x(pages, target_tokens=1500)
    ex = _x(pages, target_tokens=1500, rules=pdf.Rules.parse({"cuts": [{"page": 2, "y": y, "cut": False}]}))
    assert [p.name for p in ex.parts] == ["1. Engines"] and {c.part_no for c in ex.chunks} == {0}
    assert [c.text for c in ex.chunks] == [c.text for c in before.chunks]  # only the user's cuts split chunks


def test_renaming_parts():
    pages = _parts_doc()
    y = _line(pages, 2, "2. Radio")
    ex = _x(pages, target_tokens=1500, rules=pdf.Rules.parse(
        {"cuts": [{"page": 2, "y": y, "cut": None, "name": "Communications"}, {"page": 0, "y": 0, "cut": None, "name": "Ignored"}]}))
    assert [p.name for p in ex.parts] == ["1. Engines", "Communications"]  # the first part starts at a heading here
    p = PageSpec().paragraph(12, tag="Intro").heading("1. Engines", 20).paragraph(12)
    ex = _x([p], target_tokens=150, rules=pdf.Rules.parse({"cuts": [{"page": 0, "y": 0, "name": "Préambule"}]}))
    assert [(x.name, x.auto) for x in ex.parts] == [("Préambule", None), ("1. Engines", True)]


def test_a_cut_on_a_page_read_by_the_model():
    pages = [PageSpec().heading("1. Engines", 20).paragraph(3), PageSpec()]
    texts = {2: "Intro du chapitre.\n\nSuite du chapitre."}
    ex = _x(pages, target_tokens=1500, texts=texts, rules=pdf.Rules.parse({"cuts": [{"page": 2, "y": 20, "cut": True, "name": "Fin"}]}))
    assert [p.name for p in ex.parts] == ["1. Engines", "Fin"]
    assert "Suite du chapitre." in ex.chunks[-1].text and "Intro" not in ex.chunks[-1].text


def _tail_doc():
    """Chapter 1 ends with a tiny section: without strict parts, it goes with the start of chapter 2."""
    p1 = PageSpec().heading("1. Engines", 20).paragraph(8, tag="EA").heading("1.9 Notes", 14).paragraph(1, tag="TAIL")
    p2 = PageSpec().heading("2. Radio", 20).paragraph(8, tag="RA")
    return [p1, p2]


def _tags(ex):
    return [(c.part_no, [t for t in ("EA", "TAIL", "RA") if t in c.text]) for c in ex.chunks]


def test_strict_parts_never_share_a_chunk():
    loose = _x(_tail_doc(), target_tokens=400)
    assert _tags(loose) == [(0, ["EA"]), (1, ["TAIL", "RA"])]  # as before: unchanged without the rule
    strict = _x(_tail_doc(), target_tokens=400, rules=pdf.Rules.parse({"strict_parts": True}))
    assert _tags(strict) == [(0, ["EA", "TAIL"]), (1, ["RA"])]  # the tail goes back to its own part
    assert pdf.Rules.parse({"strict_parts": True}).to_dict()["strict_parts"] is True
    assert "strict_parts" not in pdf.Rules.parse({}).to_dict()


def test_strict_parts_keep_tiny_parts_merged():
    """A slide deck: a level-1 heading per slide; the tiny parts still vanish into chunks of a useful size."""
    pages = [PageSpec().heading(f"{i}. Slide {i}", 20).paragraph(1) for i in range(1, 7)]
    loose = _x(pages, target_tokens=400)
    strict = _x(pages, target_tokens=400, rules=pdf.Rules.parse({"strict_parts": True}))
    assert len(strict.chunks) == len(loose.chunks) < 6


def test_cuts_on_pages_not_read_yet_make_empty_parts():
    pages = [PageSpec(image=True) for _ in range(6)]
    rules = pdf.Rules.parse({"strict_parts": True, "cuts": [{"page": 3, "y": 0, "cut": True, "name": "B"},
                                                            {"page": 5, "y": 0, "cut": True, "name": "C"}]})
    ranges = lambda ex: pdf.part_ranges([{"page": p.page, "top": p.top} for p in ex.parts], 6)  # noqa: E731
    ex = _x(pages, rules=rules)
    assert [p.name for p in ex.parts][1:] == ["B", "C"] and ex.chunks == [] and ranges(ex) == [(1, 2), (3, 4), (5, 6)]
    assert [x["name"] for x in ex.layout[2]["parts"]] == ["B"] and ex.layout[2]["parts"][0]["no"] == 1
    # page 4 read: its text belongs to B, which starts at page 3 all the same
    ex = _x(pages, rules=rules, texts={4: "Page quatre."})
    assert [(c.part_no, c.part) for c in ex.chunks] == [(1, "B")] and ranges(ex) == [(1, 2), (3, 4), (5, 6)]
    ex = _x(pages, rules=rules, texts={1: "Page un.", 6: "Page six."})
    assert [(c.part_no, c.part) for c in ex.chunks] == [(0, ex.parts[0].name), (2, "C")]


def test_a_part_starting_mid_page_shares_its_page():
    pages = _parts_doc()
    y = _line(pages, 2, "R2")
    ex = _x(pages, rules=pdf.Rules.parse({"cuts": [{"page": 2, "y": y, "cut": True}]}))
    assert [p.top for p in ex.parts] == [True, True, False]
    assert pdf.part_ranges([{"page": p.page, "top": p.top} for p in ex.parts], 2) == [(1, 1), (2, 2), (2, 2)]


@pytest.mark.parametrize("bad", [
    {"cuts": [{"page": -1, "y": 0, "cut": True}]}, {"cuts": [{"page": 0, "y": 0, "cut": True}]},
    {"cuts": [{"page": 1}]}, {"cuts": [{"page": 1, "y": 0, "cut": True, "name": "x" * 101}]}, {"cuts": "x"},
])
def test_invalid_cuts(bad):
    with pytest.raises(ValueError):
        pdf.Rules.parse(bad)
