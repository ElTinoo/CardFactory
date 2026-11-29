"""Build small PDFs for tests (no copyrighted material in the repository)."""

from dataclasses import dataclass, field

import pymupdf

LOREM = (
    "Carrier landings demand precise airspeed control and a stable approach path. "
    "The landing signal officer grades every pass and reports deviations to the pilot. "
    "A wave-off is mandatory when the deck is fouled or the approach is unsafe. "
)


_counter = 0


def _letters(n: int) -> str:
    out = ""
    while True:
        n, r = divmod(n, 26)
        out = chr(97 + r) + out
        if n == 0:
            return "q" + out


@dataclass
class PageSpec:
    items: list[tuple] = field(default_factory=list)  # (x, y, text, size, font)
    y: float = 60.0
    image: bool = False

    def text(self, text: str, size: float = 11, font: str = "helv", x: float = 50, gap: float = 0.0):
        self.y += gap
        self.items.append((x, self.y, text, size, font))
        self.y += size * 1.3
        return self

    def heading(self, text: str, size: float = 18, font: str = "hebo"):
        return self.text(text, size, font, gap=10)

    def paragraph(self, sentences: int = 3, size: float = 11, words_per_line: int = 12, tag: str = ""):
        global _counter
        _counter += 1
        # A unique word per line: real documents do not repeat body lines from page to page.
        words = (tag + " " + LOREM * sentences).split()
        # Letters, not digits: line normalization turns digits into "#".
        lines = [
            " ".join(words[i : i + words_per_line]) + " " + _letters(_counter * 1000 + i)
            for i in range(0, len(words), words_per_line)
        ]
        self.y += 8  # paragraph spacing
        for line in lines:
            self.text(line, size)
        return self

    def at(self, x: float, y: float, text: str, size: float = 11, font: str = "helv"):
        self.items.append((x, y, text, size, font))
        return self


def build(pages: list[PageSpec], *, width: float = 595, height: float = 842) -> pymupdf.Document:
    doc = pymupdf.open()
    for spec in pages:
        page = doc.new_page(width=width, height=height)
        for x, y, text, size, font in spec.items:
            page.insert_text((x, y), text, fontsize=size, fontname=font)
        if spec.image:
            pix = pymupdf.Pixmap(pymupdf.csRGB, pymupdf.IRect(0, 0, 64, 64), False)
            pix.clear_with(180)
            page.insert_image(pymupdf.Rect(100, 100, 400, 400), pixmap=pix)
    return doc


def to_bytes(doc: pymupdf.Document, **save_options) -> bytes:
    return doc.tobytes(**save_options)


def with_footer(pages: list[PageSpec], footer: str = "Confidential training material", numbers: bool = True):
    for n, spec in enumerate(pages, start=1):
        spec.at(50, 810, footer, size=7)
        if numbers:
            spec.at(540, 825, str(n), size=7)  # own line (on the footer's line it merges into one row)
    return pages
