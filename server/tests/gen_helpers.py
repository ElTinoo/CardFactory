"""Helpers for generation tests: profiles, fake engine answers."""

import json

from app.profiles import DEFAULT_NOTE_TYPES, ProfileSpec

NOTE_TYPES = DEFAULT_NOTE_TYPES

CHUNK_TEXT = (
    "Case I recovery is used when the ceiling is at least 3,000 ft and visibility at least 5 nm. "
    "Aircraft enter the overhead pattern at 800 ft and break over the ship. "
    "A wave-off is mandatory when the deck is fouled."
)


def spec(**overrides) -> ProfileSpec:
    data = {
        "name": "test-profile",
        "deck": "Test::Deck",
        "language": "en",
        "goal": "A pilot who must fly carrier recoveries by the book.",
        "strategy": "two_pass",
        "tags": ["test"],
        "min_importance": 3,
        "max_cards_per_chunk": 10,
    }
    data.update(overrides)
    return ProfileSpec(**data)


def raw(content, done_reason="stop", thinking=None) -> dict:
    """An Ollama /api/chat answer."""
    text = content if isinstance(content, str) else json.dumps(content)
    msg = {"role": "assistant", "content": text}
    if thinking:
        msg["thinking"] = thinking
    return {"message": msg, "done": True, "done_reason": done_reason, "eval_count": 100, "prompt_eval_count": 500}


def basic(front, back="answer", importance=4, excerpt="A wave-off is mandatory when the deck is fouled."):
    return {"Front": front, "Back": back, "importance": importance, "source_excerpt": excerpt}


def cloze(text, importance=4, excerpt="Aircraft enter the overhead pattern at 800 ft"):
    return {"Text": text, "Back Extra": "", "importance": importance, "source_excerpt": excerpt}


def fact(text, importance=4, kind="rule", excerpt="A wave-off is mandatory when the deck is fouled."):
    return {"fact": text, "kind": kind, "importance": importance, "source_excerpt": excerpt}


def pretend_downloaded(bridge, snapshot) -> None:
    """Tests without a sync server: mark the copy as downloaded and inject its decks and note types."""
    from app.anki_bridge.bridge import READY_MARKER

    bridge.settings.app_collection_dir.mkdir(parents=True, exist_ok=True)
    (bridge.settings.app_collection_dir / READY_MARKER).write_text("test")
    bridge._snapshot = snapshot
