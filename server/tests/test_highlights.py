"""Highlighted passages: from the PDF's annotations to the selection of the facts."""

import pymupdf
import pytest

from app import highlights
from app.pipeline import generation, pdf
from app.pipeline.generation import ChunkInput, select_facts, user_prompt, validate_cards, validate_facts
from app.profiles import ProfileSpec
from tests.gen_helpers import NOTE_TYPES

BODY = ["The pattern altitude is 800 feet by day, and nobody", "may leave it without a clear call to the marshal.",
        "The ship was built in 1972 by a large yard."]


def make(lines=BODY, rotation=0, marks=("800 feet",), kind="add_highlight_annot", size=11):
    doc = pymupdf.open()
    page = doc.new_page()
    for i, text in enumerate(lines):
        page.insert_text((60, 120 + i * 14), text, fontsize=size)
    for text in marks:
        getattr(page, kind)(page.search_for(text, flags=0))
    page.set_rotation(rotation)
    return pymupdf.open(stream=doc.tobytes())


def text_of(doc, **kw):
    return "\n\n".join(c.text for c in pdf.extract(doc, target_tokens=800, **kw).chunks)


# --- extraction ------------------------------------------------------------------------------------


@pytest.mark.parametrize("rotation", [0, 90, 180, 270])
def test_annotations_mark_the_words(rotation):
    assert "altitude is <mark>800 feet</mark> by day" in text_of(make(rotation=rotation))


def test_kinds_of_annotations():
    assert "<mark>800 feet</mark>" in text_of(make(kind="add_underline_annot"))
    assert "<mark>" not in text_of(make(kind="add_strikeout_annot"))
    assert highlights.strip(text_of(make())) == text_of(make(marks=()))  # nothing else changes


def test_a_highlight_over_two_lines_is_one_passage():
    text = text_of(make(marks=("nobody", "may leave it")))
    assert "<mark>nobody may leave it</mark> without" in text


def test_hyphen_list_and_heading():
    text = text_of(make(["Pilots keep a stable approach, and they regu-", "larly report their fuel state to the ship.",
                         "• Joker means a fuel state", "• Bingo means go home now"],
                        marks=("regu-", "larly report", "Joker means", "Bingo means go home now")))
    assert "<mark>regularly report</mark> their" in text
    assert "<mark>Joker means</mark> a fuel" in text and "<mark>Bingo means go home now</mark>" in text
    doc = make()
    page = doc[0]
    page.insert_text((60, 80), "Big Title", fontsize=24)
    page.add_highlight_annot(page.search_for("Big Title"))
    out = pdf.extract(doc, target_tokens=800)
    assert out.headings[0].text == "Big Title" and "# Big Title" in out.chunks[0].text


def test_a_cut_never_breaks_a_mark():
    sentence = "A wave-off is mandatory when the deck is fouled. "
    paragraph = f"{sentence * 3}{pdf.HL_OPEN}{sentence * 5}{pdf.HL_CLOSE}{sentence * 3}".strip()
    for size in (60, 120, 33):
        pieces = pdf._split_long(paragraph, size)
        assert len(pieces) > 3
        for p in pieces:
            assert p.count(pdf.HL_OPEN) == p.count(pdf.HL_CLOSE) and f"{pdf.HL_OPEN}{pdf.HL_CLOSE}" not in p
        plain = pdf.HL_CHARS.sub("", "".join(pieces))
        assert plain.replace(" ", "") == (sentence * 11).replace(" ", "")  # in order, nothing lost
        marked = sum(len(m.replace(" ", "")) for p in pieces for m in pdf.re.findall(f"{pdf.HL_OPEN}(.*?){pdf.HL_CLOSE}", p))
        assert marked == len(sentence.replace(" ", "")) * 5


def test_pages_read_by_the_model():
    read = "# A <mark>title</mark>\n\nKeep <mark>800 feet\n\nor more</mark> always, stray</mark> tag."
    out = pdf.extract(make(), target_tokens=800, texts={1: read})
    assert out.headings[0].text == "A title"
    assert "Keep <mark>800 feet</mark>\n\n<mark>or more</mark> always, stray tag." in out.chunks[0].text


def test_private_characters_of_a_pdf_are_not_marks():
    assert "<mark>" not in "".join(c.text for c in pdf.extract(
        make(), target_tokens=800, texts={1: f"a {pdf.HL_OPEN}b{pdf.HL_CLOSE} c"}).chunks)


def test_a_broken_annotation_is_ignored(monkeypatch):
    monkeypatch.setattr(pymupdf.Page, "annots", lambda *a, **k: 1 / 0)
    assert "800 feet" in text_of(make())


# --- passages --------------------------------------------------------------------------------------


def test_passages():
    text = ("Intro. Fly at <mark>800 ft</mark> by day. End.\n\n• <mark>Joker</mark>\n\n• <mark>Bingo</mark>\n\n"
            "<mark>First paragraph.</mark>\n\n<mark>Second one.</mark> <mark>.</mark>")
    found = highlights.passages(text)
    assert [p.sentence for p in found][0] == "Fly at 800 ft by day."
    assert [" ".join(p.text.split()) for p in found] == ["800 ft", "Joker • Bingo", "First paragraph.", "Second one. ."]


# --- selection -------------------------------------------------------------------------------------

CHUNK = ("The pattern altitude is <mark>800 feet</mark> by day. The ship was built in 1972. "
         "<mark>Nobody may leave the pattern without a call.</mark> A good day starts early.")


def fact(text, excerpt, importance=2):
    return {"fact": text, "kind": "rule", "importance": importance, "source_excerpt": excerpt}


def test_a_highlighted_fact_is_never_under_the_threshold():
    facts = validate_facts({"facts": [
        fact("Altitude is <mark>800 feet</mark>", "The pattern altitude is 800 feet by day."),
        fact("The ship dates from 1972", "The ship was built in 1972."),
        fact("A call is needed to leave", "Nobody may leave the pattern without a call.", 5),
        fact("Days start early", "A good day starts early.", 4)]}, CHUNK)
    assert [(f.importance, f.highlighted) for f in facts] == [(4, True), (2, False), (5, True), (4, False)]
    assert [f.highlights for f in facts[:2]] == [["800 feet"], []]
    assert facts[0].text == "Altitude is 800 feet" and facts[0].excerpt_found
    kept = select_facts(facts, 3)
    assert [f.index for f in kept] == [1, 2, 3] and "The ship dates from 1972" not in [f.text for f in kept]
    assert generation.facts_summary(facts, kept) == "3 fait(s) retenu(s) sur 4, dont 2 surligné(s)"
    assert len(select_facts(facts, 5)) == 2  # kept even for a profile that only wants the 5s


def test_a_forgotten_passage_becomes_a_fact():
    facts = validate_facts({"facts": [fact("The ship dates from 1972", "The ship was built in 1972.")]}, CHUNK)
    assert [(f.text, f.importance) for f in facts[1:]] == [
        ("The pattern altitude is 800 feet by day.", 4), ("Nobody may leave the pattern without a call.", 4)]
    assert validate_facts({"facts": []}, highlights.strip(CHUNK)) == []


def test_single_pass_and_the_limit_of_cards():
    spec = ProfileSpec(name="t", deck="d", goal="Fly the pattern by the book.", strategy="single", min_importance=3, max_cards_per_chunk=1)
    card = lambda q, excerpt, n: {"note_type": "Basic", "Front": q, "Back": "x", "importance": n, "source_excerpt": excerpt}  # noqa: E731
    out = validate_cards({"cards": [
        card("Early?", "A good day starts early.", 5), card("Altitude?", "altitude is 800 feet by day", 1),
        card("Leave?", "Nobody may leave the pattern", 2)]}, "single", CHUNK, spec, NOTE_TYPES)
    assert [(d.fields["Front"], d.importance) for d in out.drafts] == [("Altitude?", 4), ("Leave?", 4)]
    assert out.dropped == {"au-delà du maximum": 1}


def test_prompt():
    chunk = ChunkInput(1, CHUNK, "", 1, 1, "Doc")
    assert generation.highlight_rule() in user_prompt(chunk) and CHUNK in user_prompt(chunk)
    facts = select_facts(validate_facts({"facts": []}, CHUNK), 3)
    second = user_prompt(chunk, facts)
    assert "<mark>" not in second and generation.highlight_rule("highlight-cards") in second
    assert "800 feet by day.\n   highlighted: 800 feet\n" in second
    plain = ChunkInput(1, highlights.strip(CHUNK), "", 1, 1, "Doc")
    assert "highlighted" not in user_prompt(plain)


def test_a_quote_leaked_in_a_field_is_removed():
    facts = select_facts(validate_facts({"facts": []}, CHUNK), 3)
    out = validate_cards({"cards": [{"fact": 1, "note_type": "Basic", "Front": "Altitude?",
                                     "Back": "800 feet.\n\nsource_excerpt: The pattern altitude\nis 800 feet"}]},
                         "cards", CHUNK, ProfileSpec(name="t", deck="d", goal="Fly the pattern."), NOTE_TYPES, facts)
    assert out.drafts[0].fields["Back"] == "800 feet." and out.drafts[0].highlighted
