"""Bridge to Anki: the app's collection copy, synced with the sync server (docs/design.md §8)."""

from app.anki_bridge.bridge import AnkiBridge, AnkiError, Busy, find_note_by_guid

__all__ = ["AnkiBridge", "AnkiError", "Busy", "find_note_by_guid"]
