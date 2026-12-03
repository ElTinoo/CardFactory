"""Where each card comes from on the pages (docs/design.md §7): its source excerpt, found again in the PDF's text lines, in
the text read by the vision model, or in the description of a figure. Nothing is stored: computed when the page is shown.
"""

import json
import sqlite3
import unicodedata
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from typing import Any

from app import reading
from app.config import Settings
from app.pipeline.extractor import layout_path
from app.pipeline.generation import ELLIPSIS

MIN_PIECE = 6  # letters and digits
MIN_SHARE = 0.5  # of an excerpt the model did not quote exactly
TAGS = ("<mark>", "</mark>")


@dataclass
class _Segment:
    """A run of text with a place: a line of the PDF, the text read of a page, or a figure's description."""
    page: int
    text: str
    line: int | None = None  # index in the page's layout
    zone: int | None = None


@dataclass
class _Text:
    key: str = ""
    owner: list[tuple[int, int]] = field(default_factory=list)  # per letter of `key`: (segment, position in its text)


def _letters(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, without case nor accents, and where each one comes from: spaces, punctuation, list markers,
    hyphens at the end of a line and <mark> tags differ between the page and the quote."""
    out, at, i = [], [], 0
    while i < len(text):
        tag = next((t for t in TAGS if text.startswith(t, i)), None)
        if tag:
            i += len(tag)
            continue
        for c in unicodedata.normalize("NFKD", text[i]).casefold():
            if c.isalnum():
                out.append(c)
                at.append(i)
        i += 1
    return "".join(out), at


def _index(segments: list[_Segment]) -> _Text:
    parts, owner = [], []
    for n, s in enumerate(segments):
        key, at = _letters(s.text)
        parts.append(key)
        owner += [(n, i) for i in at]
    return _Text("".join(parts), owner)


def _find(text: _Text, excerpt: str) -> list[tuple[int, int]]:
    """Ranges of `text.key`: each piece of the quote ("A […] B"), else its longest common part when it is most of it."""
    pieces = [k for k in (_letters(p)[0] for p in ELLIPSIS.split(excerpt)) if len(k) >= MIN_PIECE] or [_letters(excerpt)[0]]
    out = []
    for piece in pieces:
        if not piece:
            continue
        at, size = text.key.find(piece), len(piece)
        if at < 0:
            m = SequenceMatcher(None, text.key, piece, autojunk=False).find_longest_match()
            at, size = (m.a, m.size) if m.size >= max(MIN_PIECE, MIN_SHARE * len(piece)) else (-1, 0)
        if at >= 0:
            out.append((at, at + size))
    return out


def _segments(page: int, layout: list[dict], texts: dict[int, str], zones: dict[int, list[tuple[int, str]]]) -> list[_Segment]:
    out = []
    if page in texts:
        out.append(_Segment(page, texts[page]))
    elif page <= len(layout):
        out += [_Segment(page, x["text"], line=i) for i, x in enumerate(layout[page - 1]["lines"]) if x["decision"] == "kept"]
    return out + [_Segment(page, text, zone=zone) for zone, text in zones.get(page, [])]


def locate(conn: sqlite3.Connection, settings: Settings, doc: sqlite3.Row) -> dict[str, Any]:
    """{"cards": {id: [{page, lines} | {page, ranges} | {page, zone}]}, "unplaced": [id]}; `ranges`: in the page's read text."""
    path = layout_path(settings, doc["sha256"])
    layout = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    texts = reading.validated(conn, doc["id"])["texts"]
    zones: dict[int, list[tuple[int, str]]] = {}
    for r in conn.execute("SELECT id, page_no, text FROM page_zones WHERE document_id = ? AND validated = 1 ORDER BY y0, x0, id",
                          (doc["id"],)):
        zones.setdefault(r["page_no"], []).append((r["id"], r["text"]))

    cards, unplaced, indexes = {}, [], {}
    for r in conn.execute("SELECT d.id, d.source_excerpt, c.page_start, c.page_end FROM card_drafts d JOIN chunks c"
                          " ON c.id = d.chunk_id WHERE c.document_id = ? ORDER BY c.idx, d.id", (doc["id"],)):
        span = (r["page_start"] or 1, r["page_end"] or r["page_start"] or 1)
        if span not in indexes:
            segments = [s for p in range(span[0], span[1] + 1) for s in _segments(p, layout, texts, zones)]
            indexes[span] = segments, _index(segments)
        segments, text = indexes[span]
        places: dict[tuple, dict] = {}
        for start, end in _find(text, r["source_excerpt"] or ""):
            runs: dict[int, list[int]] = {}
            for n, at in text.owner[start:end]:
                runs.setdefault(n, []).append(at)
            for n, at in runs.items():
                s = segments[n]
                if s.line is not None:
                    place = places.setdefault((s.page, "lines"), {"page": s.page, "lines": []})
                    if s.line not in place["lines"]:
                        place["lines"].append(s.line)
                elif s.zone is not None:
                    places[(s.page, s.zone)] = {"page": s.page, "zone": s.zone}
                else:
                    places.setdefault((s.page, "ranges"), {"page": s.page, "ranges": []})["ranges"].append([min(at), max(at) + 1])
        if places:
            cards[r["id"]] = list(places.values())
        else:
            unplaced.append(r["id"])
    return {"cards": cards, "unplaced": unplaced}
