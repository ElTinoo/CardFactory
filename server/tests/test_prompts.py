import json
from pathlib import Path

import pytest

from app import prompts
from app.anki_bridge.bridge import NoteType
from app.pipeline import generation as g
from tests.gen_helpers import NOTE_TYPES, spec

GOLDEN = json.loads((Path(__file__).parent / "fixtures_prompt_golden.json").read_text(encoding="utf-8"))
FR_TYPES = [NoteType(1, "Basique", "standard", ["Recto", "Verso", "Note"], "Recto", 1),
            NoteType(2, "Texte à trous", "cloze", ["Texte"], "Texte", 5)]


@pytest.mark.parametrize("case", sorted(GOLDEN))
def test_files_reproduce_the_former_prompt_exactly(case):
    """The prompts read from prompts/2026-11-28.2/ are, character for character, those of the former code."""
    stage, variant = case.split("-")
    if variant == "extras":
        s = spec(instructions="  Prefer numbers.  ", min_importance=4, max_cards_per_chunk=7,
                 examples=[{"note_type": "Basic", "fields": {"Front": "Q?", "Back": "A"}, "importance": 5},
                           {"note_type": "Cloze", "fields": {"Text": "A {{c1::b}}", "Back Extra": ""}}])
        assert g.system_prompt(stage, s, FR_TYPES) == GOLDEN[case]
    else:
        assert g.system_prompt(stage, spec(language=variant), NOTE_TYPES) == GOLDEN[case]


def test_versions_and_validation(tmp_path):
    assert g.PROMPT_VERSION in prompts.versions(g.PROMPTS_DIR)
    copy = tmp_path / "v2"
    copy.mkdir()
    for f in (g.PROMPTS_DIR / g.PROMPT_VERSION).glob("*.md"):
        (copy / f.name).write_text(f.read_text(encoding="utf-8"), encoding="utf-8")
    (copy / "closing.md").write_text("Answer in JSON, nothing else.\n", encoding="utf-8")
    assert prompts.load(tmp_path, "v2").render("closing") == "Answer in JSON, nothing else."
    (copy / "common.md").write_text("Goal: $goal $nope\n", encoding="utf-8")
    with pytest.raises(prompts.PromptError, match="nope"):
        prompts.load(tmp_path, "v2")
    (copy / "closing.md").unlink()
    assert prompts.versions(tmp_path) == []
    with pytest.raises(prompts.PromptError):
        prompts.load(tmp_path, "../etc")
