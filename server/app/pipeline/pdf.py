"""PDF → pages, sections and chunks (docs/design.md §7).

Pure functions over a pymupdf document; no database, no network. The rules:
1. the body text style is the (size, font family) carrying the most characters;
2. lines repeated on many pages (running headers, footers, copyright notices)
   and bare page numbers are removed;
3. table-of-contents pages are excluded;
4. headings are short lines larger than the body text, or in a different font
   at least as large, or numbered and bold; levels come from the numbering
   (4.2.1 → 3) when present, else from the heading size (at most 3 levels);
5. a page read by the vision model and validated by the user gives its Markdown text
   instead of its lines (headings included); validated descriptions of figures are added to
   their page's text;
6. sections are packed into chunks of about `target_tokens`, never cutting a
   paragraph, never merging across top-level sections;
7. words under a highlight or underline annotation are put between <mark> and </mark> in the
   chunks (app/highlights.py), except in headings.
"""

import collections
import re
from dataclasses import asdict, dataclass, field

import pymupdf

from app import highlights

CHARS_PER_TOKEN = 4  # rough estimate, good enough for sizing chunks
REPEAT_MIN_PAGES = 3
REPEAT_RATIO = 0.4
MAX_REPEATED_CHARS = 120
MAX_HEADING_CHARS = 120
MAX_LEVEL = 3
NEEDS_OCR_MAX_CHARS = 20
TOP_BAND = 0.08
MARGIN_BAND = 0.10
PAGE_TITLE_RATIO = 0.4

NUMBERED = re.compile(r"^((?:\d+\.)*\d+)\.?\s+\S")
PAGE_NUMBER = re.compile(r"^(?:page\s*)?\d{1,4}(?:\s*(?:/|of|sur)\s*\d{1,4})?$", re.IGNORECASE)
TOC_KEYWORD = re.compile(r"^(?:table\s+of\s+contents|contents|sommaire|table\s+des\s+mati[eè]res)\s*:?$", re.I)
TOC_LINE = re.compile(r"(?:\.{2,}|\s{2,}|\t|\|)\s*\d{1,4}\s*$|^page\s+\d{1,4}\s*:", re.IGNORECASE)


# A highlight, while the text is being built: one character each, so that no rule on the text cuts a tag.
# Private-use characters, removed from the PDF's own text.
HL_OPEN, HL_CLOSE = "\ue000", "\ue001"
HL_CHARS = re.compile(f"[{HL_OPEN}{HL_CLOSE}]")
HIGHLIGHT_ANNOTS = (pymupdf.PDF_ANNOT_HIGHLIGHT, pymupdf.PDF_ANNOT_UNDERLINE, pymupdf.PDF_ANNOT_SQUIGGLY)


class ExtractionError(Exception):
    pass


@dataclass
class Line:
    page: int  # 1-based
    block: int
    text: str
    size: float
    family: str
    bold: bool
    x0: float = 0.0
    y0: float = 0.0
    y1: float = 0.0
    x1: float = 0.0
    top: bool = False  # in the top band of the page (slide titles)
    margin: bool = False  # in the top or bottom margin (running headers, footers)
    # Blocks of a page read by the vision model: 0 = a whole paragraph, 1-3 = a heading; None = a PDF line.
    read: int | None = None
    marks: list[tuple[int, int]] = field(default_factory=list)  # highlighted parts of `text`
    cut: bool | None = None  # the user's choice: a part starts here (True), or not (False); None: level-1 headings do
    part_name: str = ""  # the user's name for the part starting here
    cut_at: tuple[int, float] | None = None  # the user's cut it received, when made higher up (a page without text)
    part_rule: "Cut | None" = None  # the user's cut (or name) of the part starting here: aside, marked_only
    circled: bool = False  # in a zone the user circled to keep ("keep" rule, or a passage kept of a page read by the model)


@dataclass
class PageInfo:
    page_no: int
    char_count: int
    image_count: int
    needs_ocr: bool = False
    excluded: str | None = None  # "toc" | "blank" | "user"
    read: bool = False  # its text comes from the vision model


@dataclass
class Heading:
    page: int
    level: int
    text: str


@dataclass
class Chunk:
    idx: int
    page_start: int
    page_end: int
    heading_path: str
    text: str
    part_no: int = 0  # the part of the document it belongs to (one sub-deck each, if the user wants)
    part: str = ""

    @property
    def tokens(self) -> int:
        return estimate_tokens(self.text)


@dataclass
class Part:
    """Where a part starts: `page` and `y` (the middle of its first line; for a page read by the model, 10 × the block's rank),
    `auto` when a level-1 heading made it, None for the first part, which starts with the document."""

    name: str
    page: int
    y: float
    auto: bool | None
    top: bool = False  # nothing of its page comes before it: the previous part ends on the page before
    aside: bool = False  # out of the user's plan: not generated unless asked for (Cut.aside)
    marked_only: bool = False  # only what the user circled ("keep" zones) is kept (Cut.marked_only)

    def follow(self, rule: "Cut | None") -> "Part":
        if rule is not None:
            self.aside, self.marked_only = rule.aside, rule.marked_only
        return self


@dataclass
class Extraction:
    title: str
    page_count: int
    pages: list[PageInfo]
    chunks: list[Chunk]
    headings: list[Heading] = field(default_factory=list)
    parts: list[Part] = field(default_factory=list)
    removed_lines: list[str] = field(default_factory=list)
    body_style: str = ""
    # What the extraction did, page by page, for the preparation viewer (see layout_page()).
    layout: list[dict] = field(default_factory=list)

    def to_dict(self) -> dict:
        return asdict(self)


# --- user rules (preparation) -----------------------------------------------------------------

ZONE_MODES = ("exclude", "keep", "restore", "important")
MAX_ZONES = 500
MAX_CUTS = 500
MAX_PART_NAME = 100


@dataclass(frozen=True)
class Zone:
    page: int
    mode: str  # exclude: drop what is inside; keep: on this page keep only what is inside; restore: keep even if auto-removed;
    # important: highlighted, like a highlight of the PDF (app/highlights.py)
    x0: float
    y0: float
    x1: float
    y1: float

    def contains(self, line: "Line") -> bool:
        cx, cy = (line.x0 + line.x1) / 2, (line.y0 + line.y1) / 2
        return self.x0 <= cx <= self.x1 and self.y0 <= cy <= self.y1


@dataclass(frozen=True)
class Rules:
    """The user's corrections, in PDF points; they win over the automatic rules."""

    pages: dict[int, str] = field(default_factory=dict)  # page → "exclude" | "include"
    zones: tuple[Zone, ...] = ()
    cuts: tuple["Cut", ...] = ()
    # Every part kept is a strict border of the chunks: a part can then change, or be generated, without touching another.
    strict_parts: bool = False
    # Level-1 headings start parts (off once the user wrote the plan of the parts: only the user's cuts do).
    auto_parts: bool = True

    @classmethod
    def parse(cls, data) -> "Rules":
        """Validate rules coming from the API or the database; ValueError with a UI-ready message."""
        if not data:
            return cls()
        if not isinstance(data, dict):
            raise ValueError("règles invalides")
        pages = {}
        for key, value in (data.get("pages") or {}).items():
            try:
                n = int(key)
            except (TypeError, ValueError):
                raise ValueError(f"numéro de page invalide : {key!r}") from None
            if n < 1 or value not in ("exclude", "include"):
                raise ValueError(f"règle de page invalide : {key} → {value!r}")
            pages[n] = value
        zones = []
        raw_zones = data.get("zones") or []
        if not isinstance(raw_zones, list) or len(raw_zones) > MAX_ZONES:
            raise ValueError("zones invalides")
        for z in raw_zones:
            try:
                zone = Zone(int(z["page"]), z["mode"], *(float(z[k]) for k in ("x0", "y0", "x1", "y1")))
            except (KeyError, TypeError, ValueError):
                raise ValueError("zone invalide") from None
            if zone.page < 1 or zone.mode not in ZONE_MODES or zone.x1 <= zone.x0 or zone.y1 <= zone.y0:
                raise ValueError("zone invalide")
            zones.append(zone)
        cuts = []
        raw_cuts = data.get("cuts") or []
        if not isinstance(raw_cuts, list) or len(raw_cuts) > MAX_CUTS:
            raise ValueError("parties invalides")
        for c in raw_cuts:
            try:
                cut = Cut(int(c["page"]), float(c["y"]), bool(c["cut"]) if c.get("cut") is not None else None,
                          " ".join(str(c.get("name") or "").split()), bool(c.get("aside")), bool(c.get("marked_only")))
            except (KeyError, TypeError, ValueError):
                raise ValueError("partie invalide") from None
            if cut.page < 0 or (cut.page == 0 and cut.cut is not None) or len(cut.name) > MAX_PART_NAME:
                raise ValueError("partie invalide")
            cuts.append(cut)
        return cls(pages, tuple(zones), tuple(cuts), bool(data.get("strict_parts")), data.get("auto_parts") is not False)

    def to_dict(self) -> dict:
        out = {"pages": {str(k): v for k, v in sorted(self.pages.items())},
               "zones": [asdict(z) for z in self.zones]}
        if self.cuts:
            out["cuts"] = [asdict(c) for c in self.cuts]
        if self.strict_parts:
            out["strict_parts"] = True
        if not self.auto_parts:
            out["auto_parts"] = False
        return out

    @staticmethod
    def changed_pages(old: "Rules", new: "Rules") -> set[int] | None:
        """The pages whose text the change can touch (None: all of them). Renaming a part touches none: the text stays."""
        if old.strict_parts != new.strict_parts or old.auto_parts != new.auto_parts:
            return None
        pages = {n for n in old.pages.keys() | new.pages.keys() if old.pages.get(n) != new.pages.get(n)}
        pages |= {z.page for z in set(old.zones) ^ set(new.zones)}
        # a border, or what a part keeps (only the circled zones): aside is only a flag, like a name
        borders = lambda r: {(c.page, c.y): (c.cut, c.marked_only) for c in r.cuts  # noqa: E731
                             if (c.page > 0 and c.cut is not None) or c.marked_only}
        a, b = borders(old), borders(new)
        for page, _ in (k for k in a.keys() | b.keys() if a.get(k) != b.get(k)):
            pages |= {page - 1, page}  # the part before grows or shrinks too
        return pages

    def zones_on(self, page: int, mode: str) -> list[Zone]:
        return [z for z in self.zones if z.page == page and z.mode == mode]

    def first_part_name(self) -> str:
        return next((c.name for c in self.cuts if c.page == 0), "")

    def first_part_rule(self) -> "Cut | None":
        return next((c for c in self.cuts if c.page == 0), None)

    def mark_cuts(self, lines: list["Line"]) -> list["Cut"]:
        """Each cut belongs to the first line at or below `y` (the user clicks between two lines). A cut on a page without
        text (not read yet) goes to the next line, the part still starting at its page. Returns the cuts left without a
        line of their own (another cut took it, or no text follows): their parts are empty."""
        alone = []
        taken: dict[int, "Cut"] = {}
        for cut in sorted((c for c in self.cuts if c.page > 0), key=lambda c: (c.page, c.y)):
            line = next((x for x in lines if x.page > cut.page or (x.page == cut.page and (x.y0 + x.y1) / 2 >= cut.y - 1)),
                        None)
            if line is not None and line.page != cut.page and cut.cut is not True:
                line = None  # a merge or a name only applies on its own page
            if line is None:
                if cut.cut is True:
                    alone.append(cut)
                continue
            if cut.cut is True and id(line) in taken:
                alone.append(taken[id(line)])  # the first of two cuts before the same text: an empty part
            if cut.cut is True:
                taken[id(line)] = cut
            line.cut = cut.cut if cut.cut is not None else line.cut
            line.part_name = cut.name or line.part_name
            line.part_rule = cut if cut.cut is not False else None
            # a part of the user's starts where the cut is (the preparation finds its rule there), below a page without text
            line.cut_at = (cut.page, cut.y) if line.page != cut.page or cut.cut is True else None
        return alone


@dataclass(frozen=True)
class Cut:
    """A part starts at this line (`cut` true), or does not even at a level-1 heading (false); `cut` None only names it.
    Page 0: the name of the first part."""

    page: int
    y: float
    cut: bool | None
    name: str = ""
    aside: bool = False  # the part starting here is out of the plan: not generated unless asked for
    marked_only: bool = False  # in the part starting here, only the "keep" zones are kept


def part_name(text: str) -> str:
    """Fit for a sub-deck: one line, no "::" (a deck level), no control character."""
    name = " ".join(re.sub(r"[\x00-\x1f\x7f]", " ", text.replace("::", " - ")).split())
    return name[:MAX_PART_NAME].strip() or "Partie"


def estimate_tokens(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN)


def font_family(font: str) -> str:
    family = re.split(r"[-,+]", font.split("+")[-1])[0]
    return re.sub(r"(?:PSMT|PS|MT)$", "", family) or font


def _normalize(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\d+", "#", text.lower())).strip()


# --- reading --------------------------------------------------------------------


def highlighted_areas(page: pymupdf.Page) -> list[pymupdf.Rect]:
    """Boxes of the highlight and underline annotations, one per line of text they cover."""
    try:
        points = [a.vertices or [] for a in page.annots(types=HIGHLIGHT_ANNOTS)]
        return [pymupdf.Quad(v[i : i + 4]).rect for v in points for i in range(0, len(v) - 3, 4)]
    except Exception:  # a broken annotation is no reason to refuse the document
        return []


def _highlighted_words(chars: list[dict], areas: list[pymupdf.Rect]) -> list[tuple[int, int]]:
    """Positions, in the line's text (words joined by one space), of the words covered at least by half."""
    marks, pos = [], 0
    for word in re.finditer(r"\S+", "".join(c["c"] for c in chars)):
        boxes = [chars[i]["bbox"] for i in range(*word.span())]
        centers = [((x0 + x1) / 2, (y0 + y1) / 2) for x0, y0, x1, y1 in boxes]
        covered = sum(any(a.x0 <= x <= a.x1 and a.y0 <= y <= a.y1 for a in areas) for x, y in centers)
        if covered * 2 >= len(centers):
            marks.append((pos, pos + len(word[0])))
        pos += len(word[0]) + 1
    return marks


def read_lines(page: pymupdf.Page, page_no: int) -> list[Line]:
    """Visible text lines in content-stream order (keeps slide text boxes and columns together)."""
    lines = []
    areas = highlighted_areas(page)
    data = page.get_text("rawdict" if areas else "dict", clip=page.rect, flags=pymupdf.TEXT_PRESERVE_WHITESPACE)
    for b_idx, block in enumerate(data["blocks"]):
        for line in block.get("lines", []):
            for s in line["spans"]:
                if areas:
                    s["chars"] = [c for c in s["chars"] if not HL_CHARS.match(c["c"])]
                    s["text"] = "".join(c["c"] for c in s["chars"])
                else:
                    s["text"] = HL_CHARS.sub("", s["text"])
            spans = [s for s in line["spans"] if s["text"].strip()]
            if not spans:
                continue
            text = re.sub(r"\s+", " ", "".join(s["text"] for s in line["spans"])).strip()
            main = max(spans, key=lambda s: len(s["text"].strip()))
            x0, y0, x1, y1 = line["bbox"]
            lines.append(
                Line(
                    page=page_no,
                    block=b_idx,
                    text=text,
                    size=round(main["size"] * 2) / 2,
                    family=font_family(main["font"]),
                    bold=bool(main["flags"] & 16) or "bold" in main["font"].lower(),
                    x0=x0,
                    y0=y0,
                    y1=y1,
                    x1=x1,
                    top=y0 < TOP_BAND * page.rect.height,
                    margin=y0 < MARGIN_BAND * page.rect.height or y1 > (1 - MARGIN_BAND) * page.rect.height,
                    marks=_highlighted_words([c for s in line["spans"] for c in s["chars"]], areas) if areas else [],
                )
            )
    return merge_fragments(lines)


NUMBER_ONLY = re.compile(r"^(?:\d+\.)*\d+\.?$")
BULLET_ONLY = re.compile(r"^[·•●▪◦‣■□➢➤\-–*]$")


def _shifted(marks: list[tuple[int, int]], by: int) -> list[tuple[int, int]]:
    return [(a + by, b + by) for a, b in marks]


def merge_fragments(lines: list[Line]) -> list[Line]:
    """Rejoin what PDF writers split: "1." + "General Procedures", "•" + item, table cells of one row."""
    out: list[Line] = []
    for line in lines:
        prev = out[-1] if out else None
        if prev is not None and prev.page == line.page:
            if NUMBER_ONLY.match(prev.text) and line.size == prev.size and not PAGE_NUMBER.match(line.text):
                prev.marks += _shifted(line.marks, len(prev.text) + 1)
                prev.text = f"{prev.text} {line.text}"
                prev.family, prev.bold, prev.y1 = line.family, line.bold or prev.bold, line.y1
                prev.x1 = max(prev.x1, line.x1)
                continue
            if BULLET_ONLY.match(prev.text):
                prev.text = f"• {line.text}"
                prev.marks = _shifted(line.marks, 2)
                prev.size, prev.family, prev.bold, prev.y1 = line.size, line.family, line.bold, line.y1
                prev.x1 = max(prev.x1, line.x1)
                continue
            same_row = (
                prev.block == line.block
                and abs(prev.y0 - line.y0) < 1.5
                and line.x0 > prev.x0
                and line.size == prev.size
            )
            if same_row:
                prev.marks += _shifted(line.marks, len(prev.text) + 3)
                prev.text = f"{prev.text} | {line.text}"
                prev.x1 = max(prev.x1, line.x1)
                continue
        out.append(line)
    return out


def body_style(lines: list[Line]) -> tuple[float, str]:
    weight: collections.Counter = collections.Counter()
    for line in lines:
        weight[(line.size, line.family)] += len(line.text)
    if not weight:
        return 0.0, ""
    return weight.most_common(1)[0][0]


@dataclass(frozen=True)
class Repeated:
    """Running headers, footers and notices found on many pages.

    exact: identical text, removed wherever it sits (a notice printed along the edge);
    margin: text that only varies by its digits ("Page 3 of 10"), removed only in the
    top or bottom margin and when not larger than the body text, so that headings
    such as "1. Chapter 1", "2. Chapter 2"… survive.
    """

    exact: frozenset[str] = frozenset()
    margin: frozenset[str] = frozenset()
    max_margin_size: float = 0.0

    def __contains__(self, line: Line) -> bool:
        key = line.text.strip()
        if key in self.exact:
            return True
        return line.margin and line.size <= self.max_margin_size and _normalize(key) in self.margin


def repeated_lines(pages: dict[int, list[Line]]) -> Repeated:
    if len(pages) < REPEAT_MIN_PAGES:
        return Repeated()
    body_size = body_style([line for lines in pages.values() for line in lines])[0]
    max_size = body_size * 1.1
    exact: collections.Counter = collections.Counter()
    margin: collections.Counter = collections.Counter()
    for lines in pages.values():
        exact.update({line.text.strip() for line in lines})
        margin.update({_normalize(line.text) for line in lines if line.margin and line.size <= max_size})
    threshold = max(REPEAT_MIN_PAGES, REPEAT_RATIO * len(pages))

    # Only short lines: headers, footers and notices are short; body sentences are not.
    def frequent(counter):
        return frozenset(t for t, n in counter.items() if n >= threshold and 0 < len(t) <= MAX_REPEATED_CHARS)

    return Repeated(frequent(exact), frequent(margin), max_size)


def is_toc_page(lines: list[Line]) -> bool:
    """Lines ending with a page number, or bare page numbers (often separate lines), dominate."""
    if not lines:
        return False
    toc_like = sum(1 for line in lines if TOC_LINE.search(line.text) or re.fullmatch(r"\d{1,4}", line.text))
    keyword = any(TOC_KEYWORD.match(line.text) for line in lines)
    return (keyword and toc_like >= 3) or (len(lines) >= 8 and toc_like / len(lines) >= 0.4)


def read_blocks(text: str, page_no: int) -> list[Line]:
    """The Markdown of a page read by the vision model, as ready-made headings and paragraphs."""
    out = []
    text = HL_CHARS.sub("", text).replace(highlights.OPEN, HL_OPEN).replace(highlights.CLOSE, HL_CLOSE)
    for i, block in enumerate(_close_marks(re.split(r"\n\s*\n", text.strip()))):
        paragraph: list[str] = []

        def flush():
            if paragraph:
                out.append(Line(page_no, i, "\n".join(paragraph), 0, "", False, y0=10 * (len(out) + 1), y1=10 * (len(out) + 1), read=0))
                paragraph.clear()

        for line in _close_marks(block.splitlines()):
            if m := re.match(r"^(#{1,6})\s+(\S.*)$", HL_CHARS.sub("", line)):
                flush()
                out.append(Line(page_no, i, m[2].strip(), 0, "", False, y0=10 * (len(out) + 1), y1=10 * (len(out) + 1),
                                read=min(MAX_LEVEL, len(m[1]))))
            elif line.strip():
                paragraph.append(line.rstrip())
        flush()
    return out


FIGURE_TAGS = ("Figure", "Illustration")  # a figure to learn from; one only illustrating the text (app/figures.py)


def figure_lines(descriptions, page_no: int) -> list[Line]:
    """`descriptions`: (tag, text) of the figures circled on the page, validated. An illustration is one paragraph, so
    that it can be left out of the passage where it must not give cards (generation.user_prompt)."""
    return [Line(page_no, -1, f"[{tag}] {re.sub(r'\n\s*\n', '\n', d.strip()) if tag != 'Figure' else d.strip()}", 0, "", False,
                 read=0) for tag, d in descriptions if d.strip()]


# --- headings ---------------------------------------------------------------------


def _numbering_depth(text: str) -> int | None:
    m = NUMBERED.match(text)
    return len(m[1].split(".")) if m else None


def is_heading_candidate(line: Line, body: tuple[float, str], block_size: int) -> bool:
    body_size, body_family = body
    text = line.text
    if len(text) > MAX_HEADING_CHARS or not re.search(r"[^\W\d_]", text) or PAGE_NUMBER.match(text):
        return False
    if text.endswith((".", ",", ";")) and not NUMBERED.match(text):
        return False
    if " | " in text or re.search(r"https?://|www\.", text):  # table rows, links
        return False
    if line.size >= body_size * 1.15:
        return True
    return line.bold and block_size <= 2 and _numbering_depth(text) is not None and line.size >= body_size


def page_title_style(candidates: list[Line], page_count: int) -> tuple[float, str] | None:
    """Style of headings found at the top of many pages: slide titles (exported decks)."""
    per_style: dict[tuple[float, str], set[int]] = collections.defaultdict(set)
    for line in candidates:
        if line.top:
            per_style[(line.size, line.family)].add(line.page)
    if not per_style:
        return None
    style, pages = max(per_style.items(), key=lambda kv: len(kv[1]))
    return style if page_count >= REPEAT_MIN_PAGES and len(pages) >= PAGE_TITLE_RATIO * page_count else None


def assign_levels(candidates: list[Line], page_count: int) -> dict[int, int]:
    """Heading level per candidate index: numbering depth first, then slide titles, then size rank."""
    title_style = page_title_style(candidates, page_count)
    offset = 1 if title_style else 0
    sizes = sorted({line.size for line in candidates}, reverse=True)
    rank = {size: min(MAX_LEVEL, i + 1 + offset) for i, size in enumerate(sizes)}
    levels = {}
    for i, line in enumerate(candidates):
        depth = _numbering_depth(line.text)
        if depth:
            levels[i] = min(MAX_LEVEL, depth)
        elif title_style and line.top and (line.size, line.family) == title_style:
            levels[i] = 1
        else:
            levels[i] = rank[line.size]
    return levels


# --- sections and chunks --------------------------------------------------------------


@dataclass
class Section:
    path: list[str]
    level: int
    paragraphs: list[tuple[int, str]]  # (page, text)
    part: int = 0
    hard: int = 0  # how many cuts of the user before it: chunks never mix two (the parts of level-1 headings may)

    def text(self) -> str:
        parts = []
        if self.path:
            parts.append("#" * self.level + " " + self.path[-1])
        parts += [p for _, p in self.paragraphs]
        return "\n\n".join(parts)

    @property
    def pages(self) -> list[int]:
        return [p for p, _ in self.paragraphs]


def _join(lines: list[Line]) -> str:
    out = ""
    marks: list[tuple[int, int]] = []
    for line in lines:
        if out.endswith("-") and line.text[:1].islower():
            out = out[:-1]
            marks = [(a, min(b, len(out))) for a, b in marks]
        elif out:
            # table rows, list items: one per line
            out += "\n" if " | " in line.text or line.text.startswith("• ") else " "
        marks += _shifted(line.marks, len(out))
        out += line.text
    return _with_marks(out, marks)


def _with_marks(text: str, marks: list[tuple[int, int]]) -> str:
    """Insert the highlights, neighbouring words in one piece."""
    joined: list[list[int]] = []
    for a, b in sorted(marks):
        if joined and not text[joined[-1][1] : a].strip(" \n|•"):
            joined[-1][1] = max(b, joined[-1][1])
        elif a < b:
            joined.append([a, b])
    for a, b in reversed(joined):
        text = f"{text[:a]}{HL_OPEN}{text[a:b]}{HL_CLOSE}{text[b:]}"
    return text


def _close_marks(pieces: list[str]) -> list[str]:
    """Text cut in pieces: a highlight running over the cut is closed, then opened again."""
    out, inside = [], False
    for piece in pieces:
        balanced = HL_OPEN if inside else ""
        for c in piece:
            if c == HL_OPEN and inside or c == HL_CLOSE and not inside:
                continue
            if c in (HL_OPEN, HL_CLOSE):
                inside = not inside
            balanced += c
        out.append(re.sub(f"{HL_OPEN}(\\s*){HL_CLOSE}", r"\1", balanced + (HL_CLOSE if inside else "")))
    return out


def _starts_paragraph(prev: Line, line: Line) -> bool:
    """Lines are often one block each: paragraphs are rebuilt from geometry and style."""
    if prev.page != line.page or abs(prev.size - line.size) > 0.5 or prev.family != line.family:
        return True
    gap = line.y0 - prev.y1
    jumped_up = line.y0 < prev.y0 - 2  # next column or text box
    return gap > max(2.0, 0.6 * line.size) or jumped_up


def build_sections(
    lines: list[Line], body: tuple[float, str], page_count: int, auto_parts: bool = True,
    first_rule: "Cut | None" = None, dropped: list[Line] | None = None,
) -> tuple[list[Section], list[Heading], list[Part]]:
    """`dropped` receives the lines left out of a part where only the circled zones count (Part.marked_only); its
    headings stay, for the path of what is kept."""
    block_sizes = collections.Counter((line.page, line.block) for line in lines)
    flags = [line.read is None and is_heading_candidate(line, body, block_sizes[(line.page, line.block)])
             for line in lines]
    candidates = [line for line, f in zip(lines, flags) if f]
    levels_by_cand = assign_levels(candidates, page_count)

    sections = [Section([], 0, [])]
    headings: list[Heading] = []
    stack: list[tuple[int, str]] = []
    pending: list[Line] = []
    cand_i = 0
    parts = [Part("", 0, 0, None).follow(first_rule)]
    holds: set[int] = set()  # parts with text left out (marked_only): they exist, even without a paragraph
    named_by: list[Line | None] = [None]  # the heading that gave the part its name (a wrapped one grows)
    hard = [0]

    def flush_paragraph():
        if pending:
            sections[-1].paragraphs.append((pending[0].page, _join(pending)))
            pending.clear()

    def open_section(level: int, text: str, page: int):
        while stack and stack[-1][0] >= level:
            stack.pop()
        stack.append((level, text))
        sections.append(Section([t for _, t in stack], level, [], len(parts) - 1, hard[0]))
        headings.append(Heading(page, level, text))

    def start_part(line: Line, level: int | None) -> bool:
        """Before `line` (a heading of this level, or None): a new part if it is the user's choice or a level-1 heading."""
        if not (line.cut if line.cut is not None else level == 1 and auto_parts):
            return False
        flush_paragraph()
        hard[0] += line.cut is True
        page, y = line.cut_at or (line.page, (line.y0 + line.y1) / 2)
        part = Part(part_name(line.part_name or line.text), page, y, line.cut is None).follow(line.part_rule)
        if not any(s.paragraphs for s in sections if s.part == len(parts) - 1) and len(parts) - 1 not in holds:
            if line.part_rule is None:  # the rule of the part it replaces still holds (a page-0 rule, a heading at the top)
                part.aside, part.marked_only = parts[-1].aside, parts[-1].marked_only
            parts[-1], named_by[-1] = part, None if line.part_name or level is None else line  # nothing yet: same part
        else:
            parts.append(part)
            named_by.append(None if line.part_name or level is None else line)
        return True

    def left_out(line: Line) -> bool:
        if not parts[-1].marked_only or line.circled:
            return False
        holds.add(len(parts) - 1)
        if dropped is not None:
            dropped.append(line)
        return True

    prev: Line | None = None
    prev_was_heading = False
    for line, is_head in zip(lines, flags):
        if line.read is not None:
            flush_paragraph()
            if start_part(line, line.read or None) and not line.read:
                sections.append(Section(list(sections[-1].path), sections[-1].level, [], len(parts) - 1, hard[0]))
            if line.read:
                open_section(line.read, line.text, line.page)
            elif not left_out(line):
                sections[-1].paragraphs.append((line.page, line.text))
            prev, prev_was_heading = None, False
            continue
        if is_head:
            level = levels_by_cand[cand_i]
            cand_i += 1
            flush_paragraph()
            start_part(line, level)
            current = sections[-1]
            empty = not current.paragraphs and current.path
            if empty and _normalize(current.path[-1]) == _normalize(line.text):
                # Same title twice (slide breadcrumb + slide title): keep one, at the higher level.
                if level < current.level:
                    sections.pop()
                    headings.pop()
                    stack.pop()
                    open_section(level, line.text, line.page)
            elif (
                empty
                and prev_was_heading
                and prev is not None
                and prev.page == line.page
                and prev.size == line.size
                and prev.family == line.family
                and line.y0 - prev.y1 < line.size
            ):
                # A heading wrapped on two lines.
                merged = f"{current.path[-1]} {line.text}"
                if named_by[-1] is not None and parts[-1].name == part_name(current.path[-1]):
                    parts[-1].name = part_name(merged)
                current.path[-1] = merged
                stack[-1] = (stack[-1][0], merged)
                headings[-1].text = merged
            else:
                open_section(level, line.text, line.page)
            prev_was_heading = True
        else:
            if start_part(line, None):
                sections.append(Section(list(sections[-1].path), sections[-1].level, [], len(parts) - 1, hard[0]))
            elif prev is not None and (prev_was_heading or _starts_paragraph(prev, line) or line.text.startswith("• ")):
                flush_paragraph()
            if not left_out(line):
                pending.append(line)
            prev_was_heading = False
        prev = line
    flush_paragraph()
    # a heading alone is text, except where only what is circled counts
    return [s for s in sections if s.paragraphs or (s.path and not parts[s.part].marked_only)], headings, parts


def _split_long(paragraph: str, max_chars: int) -> list[str]:
    if len(paragraph) <= max_chars:
        return [paragraph]
    parts, current = [], ""
    for sentence in re.split(rf"(?<=[.!?])\s+|(?<=[.!?]{HL_CLOSE})\s+", paragraph):
        if current and len(sentence) > max_chars:
            parts.append(current)  # before the pieces of this sentence: the order of the text
            current = ""
        while len(sentence) > max_chars:  # no sentence boundary: hard split
            parts.append(sentence[:max_chars])
            sentence = sentence[max_chars:]
        if current and len(current) + 1 + len(sentence) > max_chars:
            parts.append(current)
            current = sentence
        else:
            current = f"{current} {sentence}" if current else sentence
    if current:
        parts.append(current)
    return _close_marks(parts)


def _units(section: Section, max_chars: int) -> list[Section]:
    """A section, split into several units when it is too long on its own."""
    if len(section.text()) <= max_chars:
        return [section]
    units, current = [], Section(section.path, section.level, [], section.part, section.hard)
    for page, paragraph in section.paragraphs:
        for piece in _split_long(paragraph, max_chars):
            if current.paragraphs and len(current.text()) + len(piece) + 2 > max_chars:
                units.append(current)
                current = Section(section.path, section.level, [], section.part, section.hard)
            current.paragraphs.append((page, piece))
    if current.paragraphs:
        units.append(current)
    return units


def _common_path(paths: list[list[str]]) -> list[str]:
    common = paths[0]
    for path in paths[1:]:
        n = 0
        while n < min(len(common), len(path)) and common[n] == path[n]:
            n += 1
        common = common[:n]
    return common


def _size(group: list[Section]) -> int:
    return sum(len(u.text()) + 2 for u in group)


def _merge_small(groups: list[list[Section]], min_chars: int, max_chars: int) -> list[list[Section]]:
    """Fold tiny groups (a divider slide, a short preface) into their neighbour."""
    out: list[list[Section]] = []
    carry: list[Section] = []
    for group in groups:
        if carry and carry[0].hard != group[0].hard:  # never across a cut of the user: back into the chunk before
            if (out and out[-1][0].hard == carry[0].hard and out[-1][-1].part == carry[0].part
                    and _size(out[-1]) + _size(carry) <= max_chars):
                out[-1] = out[-1] + carry  # the tiny end of a part
            else:
                out.append(carry)
            carry = []
        group = carry + group
        carry = []
        if _size(group) < min_chars:
            carry = group
            continue
        out.append(group)
    if carry:
        if out and out[-1][0].hard == carry[0].hard and _size(out[-1]) + _size(carry) <= max_chars:
            out[-1] = out[-1] + carry
        else:
            out.append(carry)
    return out


def _chunk_path(group: list[Section]) -> str:
    common = _common_path([u.path for u in group])
    if common:
        return " › ".join(common)
    tops = list(dict.fromkeys(u.path[0] for u in group if u.path))
    return " ; ".join(tops)[:300]


def build_chunks(sections: list[Section], target_tokens: int, parts: list[Part] | None = None,
                 used: list[int] | None = None) -> list[Chunk]:
    """`parts`: their names. A chunk belongs to the part holding most of its text: a tiny part merged into its neighbour
    disappears. Only the user's cuts are strict borders, so that without any the chunks are those of earlier versions.
    `used` receives the index in `parts` of each part kept, in order."""
    target = target_tokens * CHARS_PER_TOKEN
    max_chars = int(target * 1.5)
    units = [u for s in sections for u in _units(s, max_chars)]

    groups: list[list[Section]] = []
    for unit in units:
        if groups:
            group = groups[-1]
            size = sum(len(u.text()) + 2 for u in group)
            same_top = ((group[0].path[:1] == unit.path[:1]) or not group[0].path) and group[0].hard == unit.hard
            continuation = unit.path == group[-1].path  # pieces of one long section stay apart
            if same_top and not continuation and size + len(unit.text()) <= target:
                group.append(unit)
                continue
        groups.append([unit])
    groups = _merge_small(groups, min_chars=target // 4, max_chars=max_chars)

    chunks: list[Chunk] = []
    numbers: dict[int, int] = {}
    for group in groups:
        pages = [p for u in group for p in u.pages] or [0]
        text = "\n\n".join(u.text() for u in group).strip()
        text = text.replace(HL_OPEN, highlights.OPEN).replace(HL_CLOSE, highlights.CLOSE)
        if text:
            sizes = collections.Counter()
            for u in group:
                sizes[u.part] += len(u.text())
            part = max(sizes, key=lambda k: (sizes[k], -k))
            number = numbers.setdefault(part, len(numbers))
            if used is not None and number == len(used):
                used.append(part)
            chunks.append(Chunk(len(chunks), min(pages), max(pages), _chunk_path(group), text, number,
                                parts[part].name if parts else ""))
    return chunks


# --- entry point --------------------------------------------------------------------------


def _strict_chunks(sections: list[Section], target_tokens: int, parts: list[Part],
                   used: list[int]) -> tuple[list[Chunk], list[int]]:
    """Chunk again, every part kept being a strict border. A part that vanished (too small: a slide's heading) stays
    with the kept part before it, so that slide decks still get chunks of a useful size."""
    def rank(part: int) -> int:
        return max(0, sum(1 for u in used if u <= part) - 1)

    strict = [Section(s.path, s.level, s.paragraphs, s.part, (s.hard, rank(s.part))) for s in sections]
    again: list[int] = []
    return build_chunks(strict, target_tokens, parts, again), again


def _with_empty_parts(chunks: list[Chunk], parts: list[Part], used: list[int], alone: list["Cut"],
                      kept: list[Line], unread: set[int], first_name: str) -> tuple[list[Chunk], list[Part]]:
    """The parts in their order: those with text, the first one always, and those of cuts without text after them
    (pages not read yet). Chunks are numbered again accordingly; `top` tells where the previous part ends."""
    out = [(parts[i], n) for n, i in enumerate(used)]
    if 0 not in used and (not used or parts[used[0]].auto is False):
        out.append((parts[0], None))  # nothing read before the user's first cut (a tiny first part merged stays merged)
    starts = {(p.page, p.y) for p, _ in out}
    for i, p in enumerate(parts):  # a part of the user's without text kept (only circled zones count, none yet)
        if i not in used and p.auto is False and (p.page, p.y) not in starts:
            out.append((p, None))
            starts.add((p.page, p.y))
    for cut in alone:
        if (cut.page, cut.y) not in starts:
            out.append((Part(part_name(cut.name or f"Pages à partir de {cut.page}"), cut.page, cut.y, False).follow(cut), None))
            starts.add((cut.page, cut.y))
    out.sort(key=lambda x: (x[0].page if x[0].auto is not None else 0, x[0].y if x[0].auto is not None else -1))
    if out and out[0][0].auto is False and any(n < out[0][0].page for n in unread):
        # the user's first cut comes after pages not read yet: they make a first part, empty for now
        out.insert(0, (Part(part_name(first_name), 0, 0, None), None))
    first_y: dict[int, float] = {}
    for line in kept:
        first_y.setdefault(line.page, (line.y0 + line.y1) / 2)
    for p, _ in out:
        p.top = p.auto is None or p.page not in first_y or first_y[p.page] >= p.y - 1
    number = {old: new for new, (_, old) in enumerate(out) if old is not None}
    for c in chunks:
        c.part_no = number[c.part_no]
    return chunks, [p for p, _ in out]


def part_ranges(starts: list[dict], page_count: int) -> list[tuple[int, int]]:
    """Pages of each part, from where they start ({page, top}, in order): the first from page 1, each to the page
    before the next one when that one starts at the top of its page, else to its page (shared)."""
    out = []
    for i, p in enumerate(starts):
        start = 1 if i == 0 else max(1, p["page"])
        if i + 1 < len(starts):
            nxt = starts[i + 1]
            end = nxt["page"] - 1 if nxt.get("top") else nxt["page"]
        else:
            end = page_count
        out.append((start, max(start, end)))
    return out


def guess_title(doc: pymupdf.Document, first_page_lines: list[Line], fallback: str) -> str:
    meta = (doc.metadata or {}).get("title", "").strip()
    if meta and not re.match(r"(?i)^(untitled|microsoft|document\d*)", meta) and len(meta) > 3:
        return meta
    if first_page_lines:
        biggest = max(first_page_lines, key=lambda line: line.size)
        if len(biggest.text) > 3:
            return biggest.text
    return fallback


def extract(doc: pymupdf.Document, *, target_tokens: int, fallback_title: str = "Document",
            rules: Rules | None = None, texts: dict[int, str] | None = None,
            figures: dict[int, list[str]] | None = None, kept_passages: dict[int, list[str]] | None = None,
            marked: dict[int, list[str]] | None = None, illustrations: dict[int, list[str]] | None = None) -> Extraction:
    """`kept_passages`: per page, the passages kept alone (zones circled on a page read by the model, validated);
    `marked`: the important passages, highlighted in the page's text; `figures` and `illustrations`: the descriptions of
    the figures circled, to learn from or only illustrating the text."""
    if doc.needs_pass:
        raise ExtractionError("PDF protégé par mot de passe")
    if not doc.is_pdf:
        raise ExtractionError("ce fichier n'est pas un PDF")

    rules, texts, kept_texts, marked = rules or Rules(), texts or {}, kept_passages or {}, marked or {}
    pictures: dict[int, list[tuple[str, str]]] = {}  # per page: (tag, description), the figures before the illustrations
    for tag, given in zip(FIGURE_TAGS, (figures, illustrations)):
        for n, items in (given or {}).items():
            pictures.setdefault(n, []).extend((tag, d) for d in items)
    figures = pictures
    raw: dict[int, list[Line]] = {}
    infos: dict[int, PageInfo] = {}
    sizes: dict[int, tuple[float, float]] = {}
    for page in doc:
        n = page.number + 1
        raw[n] = read_lines(page, n)
        infos[n] = PageInfo(n, 0, len(page.get_images(full=False)))
        sizes[n] = (page.rect.width, page.rect.height)

    repeated = repeated_lines(raw)
    removed: collections.Counter = collections.Counter()
    kept: list[Line] = []
    decisions: dict[int, list[tuple[Line, str]]] = {}
    for n, lines in raw.items():
        keep_zones, exclude_zones = rules.zones_on(n, "keep"), rules.zones_on(n, "exclude")
        restore_zones, important_zones = rules.zones_on(n, "restore"), rules.zones_on(n, "important")
        page_decisions: list[tuple[Line, str]] = []
        not_repeated, page_lines = [], []
        for line in lines:
            restored = any(z.contains(line) for z in restore_zones)
            if (keep_zones and not any(z.contains(line) for z in keep_zones)) or any(z.contains(line) for z in exclude_zones):
                page_decisions.append((line, "user"))
                continue
            # Page numbers normalize to "#" and look repeated: they are counted apart, below.
            if not restored and line in repeated and not PAGE_NUMBER.match(line.text):
                removed[line.text] += 1
                page_decisions.append((line, "repeated"))
                continue
            not_repeated.append(line)
            if not restored and PAGE_NUMBER.match(line.text):
                removed["(numéros de page)"] += 1
                page_decisions.append((line, "page_number"))
                continue
            line.circled = bool(keep_zones)
            if any(z.contains(line) for z in important_zones):
                line.marks = [(0, len(line.text))]  # like a highlight of the PDF (app/highlights.py)
            page_lines.append(line)
            page_decisions.append((line, "kept"))
        info = infos[n]
        info.char_count = sum(len(line.text) for line in page_lines)
        forced = rules.pages.get(n)
        if forced == "exclude":
            info.excluded = "user"
        elif n in texts or n in kept_texts:
            info.read = True
            if n in kept_texts:  # only the passages the user circled, read by the model, in their order
                blocks = read_blocks("\n\n".join(kept_texts[n]), n)
                for b in blocks:
                    b.circled = True
            else:
                text = texts[n]
                for passage in marked.get(n, ()):
                    text = highlights.mark_passage(text, passage) or text
                blocks = read_blocks(text, n)
            info.char_count = sum(len(b.text) for b in blocks)
            kept.extend(blocks)
            kept.extend(figure_lines(figures.get(n, ()), n))
            decisions[n] = [(line, "read") for line, _ in page_decisions]
            continue
        elif forced != "include":
            if is_toc_page(not_repeated) and not any(line.marks for line in page_lines):  # bare page numbers are what gives a TOC away
                info.excluded = "toc"
            elif info.char_count < NEEDS_OCR_MAX_CHARS:
                if info.image_count:
                    info.needs_ocr = True
                elif not page_lines:
                    info.excluded = "blank"
        if not info.excluded and not info.needs_ocr:
            kept.extend(page_lines)
        if n in figures and info.excluded != "user":  # what the user validated wins over "blank" or "no text"
            info.needs_ocr = False
            info.excluded = None if info.excluded == "blank" else info.excluded
            kept.extend(figure_lines(figures[n], n))
        decisions[n] = page_decisions

    body = body_style([line for line in kept if line.read is None])
    alone = rules.mark_cuts(kept)
    dropped: list[Line] = []
    sections, headings, parts = build_sections(kept, body, doc.page_count, rules.auto_parts, rules.first_part_rule(), dropped)
    if dropped:  # shown in the preparation: out of the zones circled
        out = {id(line) for line in dropped}
        decisions = {n: [(line, "unmarked" if id(line) in out else d) for line, d in ds] for n, ds in decisions.items()}
    title = guess_title(doc, raw.get(1, []), next((b.text for b in kept if b.read), fallback_title))
    if parts[0].auto is None:  # the first part, before any cut
        first = next((s for s in sections if s.part == 0 and s.path), None)
        parts[0].name = part_name(rules.first_part_name() or (first.path[0] if first else title))
    used: list[int] = []
    chunks = build_chunks(sections, target_tokens, parts, used)
    if rules.strict_parts and len(used) > 1:
        chunks, used = _strict_chunks(sections, target_tokens, parts, used)
    unread = {n for n, i in infos.items() if i.needs_ocr}
    chunks, parts = _with_empty_parts(chunks, parts, used, alone, kept, unread, rules.first_part_name() or title)
    for p in parts:
        if p.auto is None:  # the first part: the user's page-0 rule
            p.follow(rules.first_part_rule())
    heading_level = {(h.page, h.text): h.level for h in headings}
    layout = [layout_page(n, sizes[n], infos[n], decisions[n], heading_level, chunks, parts) for n in raw]
    return Extraction(
        title=title,
        page_count=doc.page_count,
        pages=list(infos.values()),
        chunks=chunks,
        headings=headings,
        parts=parts,
        removed_lines=[f"{text} (×{n})" for text, n in removed.most_common(20)],
        body_style=f"{body[1]} {body[0]} pt",
        layout=layout,
    )


def layout_page(n: int, size: tuple[float, float], info: PageInfo, decisions: list[tuple[Line, str]],
                heading_level: dict[tuple[int, str], int], chunks: list[Chunk], parts: list[Part] = ()) -> dict:
    """One page for the preparation viewer: its size (points), why it is excluded, each line's box and
    decision (kept, repeated, page_number, user; "page" when the whole page is set aside), headings,
    and the chunks it belongs to."""
    page_out = bool(info.excluded or info.needs_ocr)
    return {
        "page": n, "width": round(size[0], 1), "height": round(size[1], 1),
        "excluded": info.excluded, "needs_ocr": info.needs_ocr, "read": info.read,
        "chunks": [c.idx for c in chunks if c.page_start <= n <= c.page_end],
        "parts": [{"no": i, **asdict(p)} for i, p in enumerate(parts) if p.page == n],  # those starting on this page
        "lines": [
            {"x0": round(line.x0, 1), "y0": round(line.y0, 1), "x1": round(max(line.x1, line.x0 + 1), 1),
             "y1": round(line.y1, 1), "text": line.text[:200],
             "decision": "page" if (page_out and d == "kept") else d,
             "heading": heading_level.get((n, line.text)) if d == "kept" and not page_out else None}
            for line, d in decisions
        ],
    }


def extract_file(path: str, *, target_tokens: int, max_pages: int, fallback_title: str = "Document",
                 rules: Rules | None = None, texts: dict[int, str] | None = None,
            figures: dict[int, list[str]] | None = None, kept_passages: dict[int, list[str]] | None = None,
                 marked: dict[int, list[str]] | None = None, illustrations: dict[int, list[str]] | None = None) -> Extraction:
    try:
        doc = pymupdf.open(path, filetype="pdf")
    except Exception as exc:  # pymupdf raises several exception types on broken files
        raise ExtractionError(f"PDF illisible : {exc}") from None
    with doc:
        if doc.page_count > max_pages:
            raise ExtractionError(f"trop de pages ({doc.page_count} > {max_pages})")
        if doc.page_count == 0:
            raise ExtractionError("PDF vide")
        return extract(doc, target_tokens=target_tokens, fallback_title=fallback_title, rules=rules, texts=texts,
                       figures=figures, kept_passages=kept_passages, marked=marked, illustrations=illustrations)
