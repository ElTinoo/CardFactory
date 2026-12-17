"""Highlighted passages: what the learner marked in the document counts more (docs/design.md §7).

A chunk's text carries them as <mark>…</mark>, put there by the PDF extraction (annotations) or by the vision model
(a page read from its image). The prompt asks to cover them; the server makes sure the selection drops none:
- a fact taken from a highlighted passage has at least BOOST as importance, whatever the model answered;
- a passage no fact covers becomes a fact itself;
- the limit of cards per chunk cuts the other cards first.
The rest of the page follows the usual rules.
"""

import re
import unicodedata
from dataclasses import dataclass
from difflib import SequenceMatcher

OPEN, CLOSE = "<mark>", "</mark>"
BOOST = 4  # "important, used regularly"; a 5 stays the model's choice
TOUCH_WORDS = 3  # a quote shares at least these words with a passage (or all of it, when shorter)
COVER_RATIO = 0.8
MAX_PASSAGE_CHARS = 900

TAG = re.compile(r"</?mark>")
MARKED = re.compile(r"<mark>(.*?)</mark>", re.DOTALL)
# One passage over several lines or list items: "• a</mark>\n\n<mark>• b", "a</mark> <mark>b".
SAME_PASSAGE = re.compile(r"</mark>(?:([ \t]*\n?[ \t]*)|(\s*(?:[•·|*–-]\s+)?))<mark>(?=(\s*(?:[•·|*–-]\s))?)")
SENTENCE_END = re.compile(r"[.!?…](?=\s)|\n")
CUTS = re.compile(r"\[\s*(?:…|\.{3})\s*\]|\(\s*(?:…|\.{3})\s*\)|…|\.{3}")


def strip(text: str) -> str:
    return TAG.sub("", text)


def letters(text: str) -> tuple[str, list[int]]:
    """Letters and digits only, without case nor accents, and where each one comes from: spaces, punctuation, list markers,
    hyphens at the end of a line and <mark> tags differ between two readings of the same words."""
    out, at, i = [], [], 0
    while i < len(text):
        tag = next((t for t in (OPEN, CLOSE) if text.startswith(t, i)), None)
        if tag:
            i += len(tag)
            continue
        for c in unicodedata.normalize("NFKD", text[i]).casefold():
            if c.isalnum():
                out.append(c)
                at.append(i)
        i += 1
    return "".join(out), at


FIND_SHARE = 0.8  # of an important passage that must be found in the page's text


def mark_passage(text: str, passage: str) -> str | None:
    """The page's text (Markdown read by the model) with `passage` (the same words, read again from a zone the user
    circled) between <mark> and </mark>; None when it is not there."""
    key, at = letters(text)
    want = letters(passage)[0]
    if len(want) < 2 or not key:
        return None
    start, size = key.find(want), len(want)
    if start < 0:
        m = SequenceMatcher(None, key, want, autojunk=False).find_longest_match()
        if m.size < FIND_SHARE * len(want):
            return None
        start, size = m.a, m.size
    a, b = at[start], at[start + size - 1] + 1
    return f"{text[:a]}{OPEN}{text[a:b]}{CLOSE}{text[b:]}"


@dataclass(frozen=True)
class Passage:
    text: str  # the highlighted words
    sentence: str  # with the rest of the sentences they are in
    words: range  # position among the words of the chunk


def _words(text: str) -> list[str]:
    return re.findall(r"\w+", text.lower())


def _join(m: re.Match) -> str:
    same = m[1] is not None or re.search(r"[•·|*–-]", m[2] or "") or m[3]
    return (m[1] or m[2] or "") if same else m[0]


def passages(marked: str) -> list[Passage]:
    marked = SAME_PASSAGE.sub(_join, marked)
    plain = strip(marked)
    out = []
    removed = 0  # characters of tags before the current match
    for m in MARKED.finditer(marked):
        start = m.start() - removed
        end = start + len(m[1])
        removed += len(OPEN) + len(CLOSE)
        text = m[1].strip(" \t\n•·|*–-")
        if len("".join(_words(text))) < 2:
            continue
        before = [e.end() for e in SENTENCE_END.finditer(plain, 0, start + 1) if e.end() <= start]
        after = SENTENCE_END.search(plain, max(start, end - 1))
        sentence = plain[before[-1] if before else 0 : after.end() if after else len(plain)].strip()
        first = len(_words(plain[:start]))
        out.append(Passage(text, sentence if len(sentence) <= MAX_PASSAGE_CHARS else text[:MAX_PASSAGE_CHARS],
                           range(first, first + len(_words(m[1])))))
    return out


class Highlights:
    """The highlighted passages of a chunk, and which of them a quote comes from."""

    def __init__(self, marked: str):
        self.passages = passages(marked)
        self._chunk = _words(strip(marked)) if self.passages else []

    def touched(self, excerpt: str, statement: str = "") -> set[int]:
        """Passages that `excerpt` quotes, or whose words are nearly all in `statement`."""
        if not self.passages:
            return set()
        quoted: set[int] = set()
        for piece in CUTS.split(excerpt):
            words = _words(piece)
            blocks = SequenceMatcher(None, self._chunk, words, autojunk=False).get_matching_blocks()
            for b in blocks:
                if b.size and b.size >= min(TOUCH_WORDS, len(words)):
                    quoted.update(range(b.a, b.a + b.size))
        stated = set(_words(statement))
        out = set()
        for i, p in enumerate(self.passages):
            own = {self._chunk[w] for w in p.words}
            if len(quoted & set(p.words)) >= min(TOUCH_WORDS, len(p.words)) \
                    or len(own & stated) >= max(TOUCH_WORDS, COVER_RATIO * len(own)):
                out.add(i)
        return out
