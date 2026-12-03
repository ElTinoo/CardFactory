"""Generation profiles: profiles/*.yaml, loaded into the database at startup."""

import json
import logging
import re
import sqlite3
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from app.anki_bridge.bridge import NoteType, users_types

log = logging.getLogger("cardfactory.profiles")


class ProfileError(ValueError):
    pass


class Example(BaseModel):
    model_config = ConfigDict(extra="forbid")

    note_type: str
    fields: dict[str, str]
    importance: int = Field(default=4, ge=1, le=5)


class ProfileSpec(BaseModel):
    model_config = ConfigDict(extra="forbid")

    name: str = Field(pattern=r"^[a-z0-9][a-z0-9_-]{0,63}$")
    description: str = ""
    # Deck path, "::" between levels; {document} stands for the document's name.
    deck: str = Field(min_length=1)
    language: Literal["fr", "en", "source"] = "source"
    # Who learns, and what for: the criterion for choosing what is worth a card.
    goal: str = Field(min_length=10)
    strategy: Literal["single", "two_pass"] = "two_pass"
    note_types: list[str] = Field(default_factory=lambda: ["Basic", "Cloze"], min_length=1)
    # Filled by the app (document title and pages) when the note type has it; never by the LLM.
    source_field: str | None = None
    tags: list[str] = []
    min_importance: int = Field(default=3, ge=1, le=5)
    max_cards_per_chunk: int = Field(default=25, ge=1, le=60)
    temperature: float = Field(default=0.3, ge=0, le=2)
    instructions: str = ""
    examples: list[Example] = []
    # Version of the base prompt (prompts/<version>/); None: the current one.
    prompt_version: str | None = Field(default=None, pattern=r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


# For offline tools only (generate-preview, eval-run without an Anki copy).
DEFAULT_NOTE_TYPES = [
    NoteType(0, "Basic", "standard", ["Front", "Back"], "Front", 1),
    NoteType(0, "Cloze", "cloze", ["Text", "Back Extra"], "Text", 5),
]


def read_profile(path: Path) -> ProfileSpec:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return ProfileSpec.model_validate(data)
    except (OSError, yaml.YAMLError, ValidationError) as exc:
        raise ProfileError(f"{path.name}: {exc}") from None


def load_profiles(conn: sqlite3.Connection, directory: Path) -> list[str]:
    """Insert or update every valid profile file; an invalid file is logged and skipped.

    A profile created or modified in the UI (origin "ui") is never overwritten by its file."""
    loaded = []
    for path in sorted(directory.glob("*.y*ml")) if directory.is_dir() else []:
        try:
            spec = read_profile(path)
        except ProfileError as exc:
            log.error("profile ignored: %s", exc)
            continue
        row = conn.execute("SELECT origin FROM profiles WHERE name = ?", (spec.name,)).fetchone()
        if row is not None and row["origin"] == "ui":
            log.info("profile %s: modified in the UI, %s ignored", spec.name, path.name)
            continue
        conn.execute(
            "INSERT INTO profiles (name, deck, allowed_note_types, prompt_template, examples_json, settings_json)"
            " VALUES (?, ?, ?, ?, ?, ?)"
            " ON CONFLICT (name) DO UPDATE SET deck = excluded.deck, allowed_note_types = excluded.allowed_note_types,"
            " prompt_template = excluded.prompt_template, examples_json = excluded.examples_json,"
            " settings_json = excluded.settings_json",
            (
                spec.name,
                spec.deck,
                json.dumps(spec.note_types),
                spec.instructions,
                json.dumps([e.model_dump() for e in spec.examples], ensure_ascii=False),
                spec.model_dump_json(),
            ),
        )
        loaded.append(spec.name)
    return loaded


def _columns(spec: ProfileSpec) -> tuple:
    return (spec.name, spec.deck, json.dumps(spec.note_types), spec.instructions,
            json.dumps([e.model_dump() for e in spec.examples], ensure_ascii=False), spec.model_dump_json())


def name_taken(conn: sqlite3.Connection, name: str, except_id: int | None = None) -> bool:
    row = conn.execute("SELECT id FROM profiles WHERE name = ?", (name,)).fetchone()
    return row is not None and row["id"] != except_id


def create(conn: sqlite3.Connection, spec: ProfileSpec, now: int) -> int:
    if name_taken(conn, spec.name):
        raise ProfileError(f"un profil « {spec.name} » existe déjà")
    return conn.execute(
        "INSERT INTO profiles (name, deck, allowed_note_types, prompt_template, examples_json, settings_json,"
        " origin, updated_at) VALUES (?, ?, ?, ?, ?, ?, 'ui', ?)", (*_columns(spec), now)).lastrowid


def update(conn: sqlite3.Connection, profile_id: int, spec: ProfileSpec, now: int) -> None:
    """Edits made in the UI make the profile personal: its YAML file no longer overwrites it."""
    if name_taken(conn, spec.name, profile_id):
        raise ProfileError(f"un profil « {spec.name} » existe déjà")
    conn.execute(
        "UPDATE profiles SET name = ?, deck = ?, allowed_note_types = ?, prompt_template = ?, examples_json = ?,"
        " settings_json = ?, origin = 'ui', updated_at = ? WHERE id = ?", (*_columns(spec), now, profile_id))


def usage(conn: sqlite3.Connection, profile_id: int) -> int:
    return conn.execute("SELECT COUNT(*) FROM documents WHERE profile_id = ?", (profile_id,)).fetchone()[0]


def delete(conn: sqlite3.Connection, profile_id: int) -> None:
    n = usage(conn, profile_id)
    if n:
        raise ProfileError(f"profil utilisé par {n} document(s) : il ne peut pas être supprimé")
    conn.execute("DELETE FROM profiles WHERE id = ?", (profile_id,))


def free_name(conn: sqlite3.Connection, base: str) -> str:
    base = base[:56]
    for i in range(1, 100):
        name = f"{base}-copie" if i == 1 else f"{base}-copie-{i}"
        if not name_taken(conn, name):
            return name
    raise ProfileError("trop de copies de ce profil")


def get(conn: sqlite3.Connection, profile_id: int) -> tuple[int, ProfileSpec] | None:
    row = conn.execute("SELECT id, settings_json FROM profiles WHERE id = ?", (profile_id,)).fetchone()
    if row is None or not row["settings_json"]:
        return None
    return row["id"], ProfileSpec.model_validate_json(row["settings_json"])


def by_name(conn: sqlite3.Connection, name: str) -> tuple[int, ProfileSpec] | None:
    row = conn.execute("SELECT id FROM profiles WHERE name = ?", (name,)).fetchone()
    return get(conn, row["id"]) if row else None


def list_all(conn: sqlite3.Connection) -> list[tuple[int, ProfileSpec]]:
    rows = conn.execute("SELECT id, settings_json FROM profiles WHERE settings_json IS NOT NULL ORDER BY name")
    return [(r["id"], ProfileSpec.model_validate_json(r["settings_json"])) for r in rows]


# Profile names that stand for Anki's stock note types, whatever the collection's language
# ("Basic" is "Basique" in a French Anki): matched by originalStockKind.
STOCK_ALIASES = {"basic": 1, "cloze": 5}


def find_note_type(name: str, available: list[NoteType]) -> NoteType:
    """By exact name first, else a stock alias (Basic, Cloze) by the note type's stock kind."""
    for nt in available:
        if nt.name == name:
            return nt
    kind = STOCK_ALIASES.get(name.lower())
    if kind is not None:
        candidates = users_types([nt for nt in available if nt.stock_kind == kind], lambda nt: (nt.id, nt.name))
        if len(candidates) == 1:
            return candidates[0]
        if len(candidates) > 1:
            names = ", ".join(f"« {nt.name} »" for nt in candidates)
            raise ProfileError(
                f"plusieurs types de note dérivent de « {name} » ({names}) : indiquez le nom voulu dans le profil"
            )
    known = ", ".join(f"« {nt.name} »" for nt in available) or "aucun"
    raise ProfileError(f"type de note « {name} » absent de la collection Anki (présents : {known})")


def resolve_note_types(spec: ProfileSpec, available: list[NoteType]) -> list[NoteType]:
    """The profile's note types as they exist in the collection, minus the app-filled source field."""
    resolved = []
    for name in spec.note_types:
        nt = find_note_type(name, available)
        if nt.image_occlusion:
            raise ProfileError(f"« {name} » est un type Image Occlusion, il se prépare à partir d'un schéma, pas d'un profil")
        fields = [f for f in nt.fields if f != spec.source_field]
        if not fields:
            raise ProfileError(f"type de note « {nt.name} » sans champ à remplir")
        resolved.append(NoteType(nt.id, nt.name, nt.kind, fields, fields[0], nt.stock_kind))
    return resolved


MAX_DECK_CHARS = 300


def default_name(names: list[str], chosen: str | None) -> str | None:
    """The profile proposed first: the one chosen in the settings, else the first that is not a domain example."""
    if chosen in names:
        return chosen
    return next((n for n in names if not n.startswith("exemple-")), names[0] if names else None)


def deck_path(template: str, title: str) -> str:
    """The deck a document's cards go to: {document} replaced, levels cleaned like Anki does (no empty one)."""
    name = template.replace("{document}", title.replace("::", " - "))
    levels = [" ".join(re.sub(r"[\x00-\x1f\x7f]", " ", level).split()) for level in name.split("::")]
    path = "::".join(level for level in levels if level)
    if not path:
        raise ProfileError("le nom du paquet est vide")
    if len(path) > MAX_DECK_CHARS:
        raise ProfileError(f"nom de paquet trop long ({MAX_DECK_CHARS} caractères au plus)")
    return path


def slug(text: str) -> str:
    """Tag-safe slug (Anki tags cannot contain spaces)."""
    s = re.sub(r"[^\w-]+", "_", text.strip(), flags=re.UNICODE).strip("_")
    return s[:80] or "document"
