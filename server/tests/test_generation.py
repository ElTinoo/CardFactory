import json
from pathlib import Path

import pytest

from app.anki_bridge.bridge import NoteType
from app.pipeline import generation as g
from app.profiles import ProfileError, load_profiles, read_profile, resolve_note_types
from app.queue import InvalidResult
from tests.gen_helpers import CHUNK_TEXT, NOTE_TYPES, basic, cloze, fact, raw, spec

PROFILES_DIR = Path(__file__).parents[2] / "profiles"
PARAMS = g.GenParams("m:1", 32768, 4096, 8192)
CHUNK = g.ChunkInput(7, CHUNK_TEXT, "Recovery › Case I", 3, 4, "Carrier Ops")


# --- schemas -----------------------------------------------------------------------------


def test_cards_schema_from_real_fields():
    s = g.cards_schema(NOTE_TYPES, "single")
    assert s["required"] == ["cards"]  # one list: the model picks the type card by card
    basic_item, cloze_item = s["properties"]["cards"]["items"]["anyOf"]
    assert cloze_item["required"] == ["note_type", "Text", "Back Extra", "importance", "source_excerpt"]
    assert cloze_item["properties"]["note_type"]["enum"] == ["Cloze"]
    second = g.cards_schema(NOTE_TYPES, "cards")["properties"]["cards"]["items"]["anyOf"][0]
    assert list(second["properties"]) == ["fact", "note_type", "Front", "Back"]  # in writing order
    assert "anyOf" not in g.cards_schema(NOTE_TYPES[:1], "cards")["properties"]["cards"]["items"]


def test_facts_schema():
    item = g.facts_schema()["properties"]["facts"]["items"]
    assert item["properties"]["kind"]["enum"] == list(g.FACT_KINDS)


def test_source_field_is_left_to_the_app():
    available = [NoteType(1, "Basic+Src", "standard", ["Front", "Back", "Source"], "Front", 0)]
    resolved = resolve_note_types(spec(note_types=["Basic+Src"], source_field="Source"), available)
    assert resolved[0].fields == ["Front", "Back"]


def test_missing_and_image_occlusion_note_types_are_refused():
    with pytest.raises(ProfileError, match="absent"):
        resolve_note_types(spec(note_types=["Nope"]), NOTE_TYPES)
    io = NoteType(9, "Image Occlusion", "cloze", ["Occlusion", "Image"], "Occlusion", 6)
    with pytest.raises(ProfileError, match="Image Occlusion"):
        resolve_note_types(spec(note_types=["Image Occlusion"]), [io])


# --- prompts and requests -------------------------------------------------------------------


@pytest.mark.parametrize("stage", g.STAGES)
def test_request_layout(stage):
    facts = [g.Fact(1, "A wave-off is mandatory when the deck is fouled.", "rule", 5, "x", True)]
    req = g.build_request(stage, spec(instructions="Quote radio calls verbatim."), NOTE_TYPES, CHUNK, PARAMS, facts)
    system, user = req.messages
    assert system.role == "system" and user.role == "user"
    assert CHUNK_TEXT not in system.content  # the passage only in the last message
    assert user.content.rstrip().endswith("</passage>")
    assert "Quote radio calls verbatim." in system.content
    assert "A pilot who must fly carrier recoveries" in system.content
    assert req.think is (stage != "cards")
    assert req.max_tokens == (4096 if stage == "cards" else 8192)
    assert (("Facts to turn into cards" in user.content) == (stage == "cards"))


def test_single_prompt_forbids_duplicate_types():
    text = g.system_prompt("single", spec(), NOTE_TYPES)
    assert "never both a" in text and "{{c1::...}}" in text


@pytest.mark.parametrize(
    "prompt_chars,max_out,expected",
    [(100, 4096, 8192), (30_000, 4096, 16384), (30_000, 8192, 20480), (60_000, 8192, 32768)],
)
def test_num_ctx(prompt_chars, max_out, expected):
    assert g.compute_num_ctx(prompt_chars, max_out, 32768) == expected


def test_num_ctx_refuses_a_prompt_too_long():
    with pytest.raises(g.GenerationError):
        g.compute_num_ctx(120_000, 4096, 32768)


# --- validation ------------------------------------------------------------------------------


def outcome(data, stage="single", facts=None, **spec_overrides):
    return g.validate_cards(data, stage, CHUNK_TEXT, spec(**spec_overrides), NOTE_TYPES, facts)


def test_valid_cards():
    out = outcome({"Basic": [basic("When is a wave-off mandatory?")], "Cloze": [cloze("Enter at {{c1::800 ft}}.")]})
    assert [d.note_type for d in out.drafts] == ["Basic", "Cloze"]
    assert out.drafts[0].excerpt_found is True
    assert out.summary() is None


@pytest.mark.parametrize(
    "data,reason",
    [
        ({"Basic": [basic("")]}, "premier champ vide"),
        ({"Cloze": [cloze("No deletion here.")]}, "cloze sans trou valide"),
        ({"Cloze": [cloze("Empty {{c1::}} deletion.")]}, "cloze sans trou valide"),
        ({"Cloze": [cloze("Broken {{c1::800 ft} here.")]}, "cloze sans trou valide"),
        ({"Basic": [basic("Hidden {{c1::x}}?")]}, "syntaxe cloze dans une carte question/réponse"),
        ({"Basic": [basic("Q?", importance=2)]}, "importance sous le seuil"),
        ({"Basic": [basic("Q?", importance=9)]}, "importance invalide"),
        ({"Basic": [basic("Q?", back="x" * 2001)]}, "champ trop long"),
        ({"Basic": [{"Front": 3, "Back": "x", "importance": 4}]}, "champ non textuel"),
    ],
)
def test_bad_cards_are_dropped_one_by_one(data, reason):
    data = {**data, "Basic": data.get("Basic", []) + [basic("A good question?")]}
    out = outcome(data)
    assert [d.fields.get("Front") for d in out.drafts] == ["A good question?"]
    assert out.dropped == {reason: 1}


def test_single_list_keeps_the_models_order():
    cards = [{"note_type": "Cloze", **cloze("Enter at {{c1::800 ft}}.")}, {"note_type": "Basic", **basic("Q1?")},
             {"note_type": "Nope", **basic("Q2?")}, "not a card"]
    out = outcome({"cards": cards})
    assert [d.note_type for d in out.drafts] == ["Cloze", "Basic"] and out.dropped == {"carte invalide": 2}
    assert outcome({"cards": []}).drafts == []


@pytest.mark.parametrize("text,fact,dropped", [
    ("The Sun's effect is about {{c1::46 %}} of the Moon's.", 1, True),
    ("Tides come from the {{c1::Moon}} and the {{c2::Sun::star}}.", 1, False),  # one of the two is nowhere else
    ("About {{c1::4}} of them.", 1, False),  # whole words only
    ("The {{c1::effect of the Sun}} is weaker.", 1, False),  # in the question, not in the answer
    ("Its effect is about {{c1::46 %}}.", 2, False),  # another fact
])
def test_cloze_repeating_an_answer_of_the_same_fact(text, fact, dropped):
    facts = [g.Fact(i, f"fact {i}", "number", 4, "x", True) for i in (1, 2)]
    cards = [{"fact": fact, "note_type": "Cloze", "Text": text, "Back Extra": ""},
             {"fact": 1, "note_type": "Basic", "Front": "How strong is the effect of the Sun?", "Back": "46 % of the Moon's."}]
    out = outcome({"cards": cards}, "cards", facts)
    assert [d.note_type for d in out.drafts] == (["Basic"] if dropped else ["Cloze", "Basic"])
    assert out.dropped == ({"même fait en question/réponse": 1} if dropped else {})


def test_duplicates_are_dropped():
    out = outcome({"Basic": [basic("When is a wave-off mandatory?"), basic("When is a  WAVE-OFF mandatory?")],
                   "Cloze": [cloze("Enter at {{c1::800 ft}}."), cloze("Enter at {{c1::800 ft::altitude}}.")]})
    assert len(out.drafts) == 2 and out.dropped == {"doublon": 2}


def test_max_cards_keeps_the_most_important():
    cards = [basic(f"Question {i}?", importance=3 + (i % 3)) for i in range(8)]
    out = outcome({"Basic": cards}, max_cards_per_chunk=4)
    assert len(out.drafts) == 4 and all(d.importance >= 4 for d in out.drafts)
    assert out.dropped == {"au-delà du maximum": 4}


def test_second_pass_takes_importance_and_excerpt_from_facts():
    facts = [g.Fact(1, "Wave-off when the deck is fouled", "rule", 5, "A wave-off is mandatory", True)]
    data = {"Basic": [{"Front": "When is a wave-off mandatory?", "Back": "Fouled deck", "fact": 1},
                      {"Front": "Other?", "Back": "x", "fact": 4}]}
    out = outcome(data, stage="cards", facts=facts)
    assert [(d.importance, d.fact, d.source_excerpt) for d in out.drafts] == [(5, 1, "A wave-off is mandatory")]
    assert out.dropped == {"fait inconnu": 1}


@pytest.mark.parametrize(
    "answer,match",
    [
        (raw({"Basic": []}, done_reason="length"), "tronquée"),
        (raw("not json"), "JSON"),
        (raw([1, 2]), "objet"),
        ({"nothing": True}, "message"),
    ],
)
def test_unusable_answers(answer, match):
    with pytest.raises(InvalidResult, match=match):
        g.parse_content(answer)


def test_answer_without_expected_keys():
    with pytest.raises(InvalidResult, match="aucune liste"):
        outcome({"Something": []})


def test_empty_lists_are_a_valid_answer():
    assert outcome({"Basic": [], "Cloze": []}).drafts == []


def test_facts_validation_and_selection():
    facts = g.validate_facts(
        {"facts": [fact("Wave-off when the deck is fouled", 5), fact("Trivia", 2), fact("", 4),
                   fact("Wave-off when the deck is fouled", 4), fact("Bad importance", 0), fact("Odd kind", 3, kind="x")]},
        CHUNK_TEXT,
    )
    assert [(f.text, f.importance, f.kind) for f in facts] == [
        ("Wave-off when the deck is fouled", 5, "rule"), ("Trivia", 2, "rule"), ("Odd kind", 3, "other")]
    kept = g.select_facts(facts, 3)
    assert [(f.index, f.text) for f in kept] == [(1, "Wave-off when the deck is fouled"), (2, "Odd kind")]
    with pytest.raises(InvalidResult):
        g.validate_facts({"cards": []}, CHUNK_TEXT)


@pytest.mark.parametrize(
    "excerpt,found",
    [
        ("A wave-off is mandatory when the deck is fouled.", True),
        ("a  WAVE–OFF is mandatory when the deck is fouled", True),  # case, spaces, dash
        ("Aircraft enter the overhead pattern at 800 feet and break over the ship.", True),  # close enough
        ("Night recoveries require a Case III approach from marshal.", False),
        ("", False),
        ("Case I recovery is used when the ceiling is at least 3,000 ft […] A wave-off is mandatory", True),  # cuts
        ("Aircraft enter the overhead pattern ... break over the ship. (…) the deck is fouled.", True),
        ("A wave-off is mandatory […] Night recoveries require a Case III approach.", False),  # one piece invented
        ("at […] is […] ft", False),  # only scraps
        ("[…]", False),
    ],
)
def test_excerpt_found(excerpt, found):
    assert g.excerpt_found(excerpt, CHUNK_TEXT) is found


# --- direct run --------------------------------------------------------------------------------


def test_run_direct_two_pass_with_a_retry():
    answers = iter([
        raw("garbage"),  # unusable: retried
        raw({"facts": [fact("Wave-off when the deck is fouled", 5), fact("Trivia", 1)]}),
        raw({"Basic": [{"Front": "When is a wave-off mandatory?", "Back": "Fouled deck", "fact": 1}], "Cloze": []}),
    ])
    seen = []

    def call(request):
        seen.append(request.think)
        return next(answers)

    result = g.run_direct(CHUNK, spec(), NOTE_TYPES, "two_pass", call, PARAMS)
    assert seen == [True, True, False]
    assert [f.text for f in result.kept_facts] == ["Wave-off when the deck is fouled"]
    assert [d.fields["Front"] for d in result.outcome.drafts] == ["When is a wave-off mandatory?"]
    assert result.calls[0]["invalid"]


def test_run_direct_single():
    result = g.run_direct(CHUNK, spec(strategy="single"), NOTE_TYPES, "single",
                          lambda r: raw({"Basic": [basic("When is a wave-off mandatory?")], "Cloze": []}), PARAMS)
    assert result.facts is None and len(result.outcome.drafts) == 1


# --- profiles -------------------------------------------------------------------------------------


def test_shipped_profiles_are_valid():
    names = {read_profile(p).name for p in PROFILES_DIR.glob("*.yaml")}
    assert {"general-fr", "general-source", "exemple-dcs-en"} <= names


def test_load_profiles_skips_invalid_files(tmp_path, db, caplog):
    (tmp_path / "good.yaml").write_text(
        "name: good\ndeck: D\ngoal: A learner who wants the essentials.\n", encoding="utf-8")
    (tmp_path / "bad.yaml").write_text("name: Bad Name\ndeck: D\n", encoding="utf-8")
    assert load_profiles(db, tmp_path) == ["good"]
    assert "bad.yaml" in caplog.text
    (tmp_path / "good.yaml").write_text(
        "name: good\ndeck: Other\ngoal: A learner who wants the essentials.\n", encoding="utf-8")
    load_profiles(db, tmp_path)  # update, not duplicate
    rows = db.execute("SELECT deck, settings_json FROM profiles").fetchall()
    assert [r["deck"] for r in rows] == ["Other"]
    assert json.loads(rows[0]["settings_json"])["strategy"] == "two_pass"


def test_empty_answer_is_dropped():
    out = outcome({"Basic": [basic("When is a wave-off mandatory?", back=""), basic("A good question?")]})
    assert [d.fields["Front"] for d in out.drafts] == ["A good question?"]
    assert out.dropped == {"réponse vide": 1}


@pytest.mark.parametrize("stage", ["single", "cards"])
def test_card_form_rules_are_in_the_prompt(stage):
    text = g.system_prompt(stage, spec(), NOTE_TYPES)
    assert "Never name the document, the organisation or the source" in text
    assert "One question per card" in text
    assert 'starting with "- "' in text and '"Which ...? (3)"' in text
    assert "understandable without the document" not in text


def test_facts_prompt_skips_descriptive_background():
    text = g.system_prompt("facts", spec(), NOTE_TYPES)
    assert "describe rather than prescribe" in text
    assert "never the name of the" in text


FRENCH = [
    NoteType(1, "Basique", "standard", ["Recto", "Verso"], "Recto", 1),
    NoteType(2, "Basique (carte inversée optionnelle)", "standard", ["Recto", "Verso", "Ajouter l'inverse"], "Recto", 3),
    NoteType(3, "Texte à trous", "cloze", ["Texte", "Verso supplémentaire"], "Texte", 5),
    NoteType(4, "Schéma à Remplir", "cloze", ["Occlusion", "Image"], "Occlusion", 6),
]


def test_stock_note_types_are_found_in_a_french_anki():
    resolved = resolve_note_types(spec(note_types=["Basic", "Cloze"]), FRENCH)
    assert [(n.name, n.fields) for n in resolved] == [("Basique", ["Recto", "Verso"]),
                                                      ("Texte à trous", ["Texte", "Verso supplémentaire"])]
    # an exact name still wins
    assert resolve_note_types(spec(note_types=["Basique (carte inversée optionnelle)"]), FRENCH)[0].id == 2


def test_two_copies_of_a_stock_type_must_be_named():
    copy = NoteType(9, "Basique perso", "standard", ["Question", "Réponse"], "Question", 1)
    with pytest.raises(ProfileError, match="plusieurs types de note"):
        resolve_note_types(spec(note_types=["Basic"]), FRENCH + [copy])
    assert resolve_note_types(spec(note_types=["Basique perso"]), FRENCH + [copy])[0].id == 9


def test_missing_note_type_lists_the_present_ones():
    with pytest.raises(ProfileError, match="présents : « Basique »"):
        resolve_note_types(spec(note_types=["Nope"]), FRENCH)


def test_examples_follow_the_collection_names():
    from app.profiles import Example

    s = spec(examples=[Example(note_type="Basic", fields={"Front": "Q?", "Back": "A"})])
    note_types = resolve_note_types(s, FRENCH)
    text = g.system_prompt("cards", s, note_types)
    assert '"note_type": "Basique"' in text and '"Recto": "Q?"' in text and '"Verso": "A"' in text
    assert '"Front"' not in text
