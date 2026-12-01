"""The base prompt of the generation, read from versioned Markdown files (docs/design.md §7).

    prompts/<version>/task-single.md, task-facts.md, task-cards.md, card-form.md, common.md,
    language-{fr,en,source}.md, type-cloze.md, type-cloze-optional.md, type-basic.md,
    type-basic-answer.md, type-basic-rest.md, instructions.md, examples.md, closing.md

`$name` placeholders are filled by the server (`$$` writes "$"); a file's final newline is not part of the
text. A version is checked when loaded: every file present, no unknown placeholder. The profile only fills
the placeholders (goal, language, thresholds, instructions, examples); the wording lives here.
"""

import re
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from string import Template

FILES = (
    "task-single", "task-facts", "task-cards", "card-form", "common", "language-fr", "language-en",
    "language-source", "type-cloze", "type-cloze-optional", "type-basic", "type-basic-answer", "type-basic-rest",
    "instructions", "examples", "closing",
)
# The placeholders each file may use.
PLACEHOLDERS = {
    "task-single": {"min_importance", "max_cards", "card_form", "card_types"},
    "task-facts": {"min_importance", "max_cards"},
    "task-cards": {"min_importance", "max_cards", "card_form", "card_types"},
    "common": {"goal", "language_rule"},
    "type-cloze": {"name", "first", "optional"},
    "type-cloze-optional": {"others"},
    "type-basic": {"name", "first", "answer", "rest"},
    "type-basic-answer": {"answer_field"},
    "type-basic-rest": {"others"},
    "instructions": {"instructions"},
    "examples": {"examples"},
}
VERSION_NAME = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


class PromptError(ValueError):
    pass


@dataclass(frozen=True)
class PromptSet:
    version: str
    parts: dict[str, Template]

    def render(self, part: str, **values) -> str:
        return self.parts[part].substitute(**values)


def versions(directory: Path) -> list[str]:
    """Available versions (folders holding every file), newest name last."""
    if not directory.is_dir():
        return []
    return sorted(p.name for p in directory.iterdir()
                  if p.is_dir() and VERSION_NAME.match(p.name) and all((p / f"{f}.md").is_file() for f in FILES))


@lru_cache(maxsize=32)
def _load(directory: str, version: str, stamp: float) -> PromptSet:
    folder = Path(directory) / version
    parts = {}
    for name in FILES:
        path = folder / f"{name}.md"
        if not path.is_file():
            raise PromptError(f"prompt {version} : fichier {name}.md manquant")
        text = path.read_text(encoding="utf-8")
        text = text[:-1] if text.endswith("\n") else text
        template = Template(text)
        used = {m.group("named") or m.group("braced") for m in template.pattern.finditer(text)
                if m.group("named") or m.group("braced")}
        unknown = used - PLACEHOLDERS.get(name, set())
        if unknown:
            raise PromptError(f"prompt {version}, {name}.md : variable(s) inconnue(s) {', '.join(sorted(unknown))}")
        parts[name] = template
    return PromptSet(version, parts)


def load(directory: Path, version: str) -> PromptSet:
    """The prompt set of a version; reloaded when one of its files changes."""
    if not VERSION_NAME.match(version or ""):
        raise PromptError(f"version de prompt invalide : {version!r}")
    folder = directory / version
    if not folder.is_dir():
        raise PromptError(f"version de prompt introuvable : {version}")
    stamp = max((p.stat().st_mtime for p in folder.glob("*.md")), default=0.0)
    return _load(str(directory), version, stamp)
