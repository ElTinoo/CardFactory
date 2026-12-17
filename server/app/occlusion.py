"""Image Occlusion: figures whose labels are hidden, one card per mask (docs/design.md §7 and §8).

The user draws a zone around a figure; the vision model locates its labels (an `ocr` job, so any worker does it), and where
the PDF has text, the exact position of the text replaces the model's. The user corrects the masks and validates: that is the
review. A validated figure then goes to Anki like the kept cards (app/anki_export.py, app/anki_package.py).

Everything (the model, the mask editor, Anki) works on the same rendered image, so masks are fractions of that image.
"""

import json
import sqlite3
from pathlib import Path
from typing import Any

from app import documents, profiles, queue, reading
from app.config import Settings
from app.llm.request import LLMRequest, Message
from app.pipeline.extractor import layout_path
from app.pipeline.generation import parse_content
from app.pipeline.render import render_page
from app.queue import InvalidResult

MAX_FIGURES = 200
MAX_MASKS = 100
MAX_LABEL_CHARS = 200
MAX_TITLE_CHARS = 200
MIN_SIDE = 0.004  # of the figure
MODEL_MARGIN = 0.012  # around the model's boxes: on drawn figures, enough to cover every label entirely
TEXT_MARGIN = 0.005  # around the exact boxes of the PDF's text
MAX_TOKENS = 6144
SCHEMA = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "labels": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "label": {"type": "string"},
                    "bbox_2d": {"type": "array", "items": {"type": "integer"}, "minItems": 4, "maxItems": 4},
                    "worth": {"type": "boolean"},
                },
                "required": ["label", "bbox_2d", "worth"],
            },
        },
    },
    "required": ["title", "labels"],
}
ACTIVE = "status IN ('pending', 'leased')"
# Validated and not entirely in Anki yet, its image included.
WAITING = "validated = 1 AND (anki_state != 'synced' OR media_synced = 0)"


class OcclusionError(ValueError):
    """A figure cannot be created or changed; message fit for the UI."""


# --- figures and their jobs -----------------------------------------------------------------------


def get(conn: sqlite3.Connection, occlusion_id: int) -> sqlite3.Row:
    row = conn.execute("SELECT * FROM occlusions WHERE id = ?", (occlusion_id,)).fetchone()
    if row is None:
        raise LookupError(occlusion_id)
    return row


def _layout(settings: Settings, doc: sqlite3.Row, page: int) -> dict | None:
    path = layout_path(settings, doc["sha256"])
    pages = json.loads(path.read_text(encoding="utf-8")) if path.exists() else []
    return pages[page - 1] if 1 <= page <= len(pages) else None


def create(conn: sqlite3.Connection, doc: sqlite3.Row, page: int, box: tuple[float, float, float, float],
           settings: Settings, now: int) -> int:
    """A figure drawn by the user (PDF points): the model is asked for its labels."""
    reading.prompt("occlusion")  # fails before anything is written
    layout = _layout(settings, doc, page)
    if layout:  # the rendered image stops at the page's edges: so must the zone
        x0, y0, x1, y1 = box
        box = (max(0.0, x0), max(0.0, y0), min(layout["width"], x1), min(layout["height"], y1))
    if box[2] - box[0] < 20 or box[3] - box[1] < 20:
        raise OcclusionError("zone trop petite")
    if conn.execute("SELECT COUNT(*) FROM occlusions WHERE document_id = ?", (doc["id"],)).fetchone()[0] >= MAX_FIGURES:
        raise OcclusionError(f"trop de schémas (au plus {MAX_FIGURES} par document)")
    occlusion_id = conn.execute("INSERT INTO occlusions (document_id, page_no, x0, y0, x1, y1, updated_at)"
                                " VALUES (?, ?, ?, ?, ?, ?, ?)", (doc["id"], page, *box, now)).lastrowid
    locate(conn, occlusion_id, settings, now)
    return occlusion_id


def locate(conn: sqlite3.Connection, occlusion_id: int, settings: Settings, now: int) -> int:
    """Queue the search for the labels (0: already queued). The masks are replaced when the answer comes."""
    version, system = reading.prompt("occlusion")
    with queue.immediate(conn):
        row = _changeable(conn, occlusion_id)
        if conn.execute(f"SELECT 1 FROM jobs WHERE occlusion_id = ? AND {ACTIVE}", (occlusion_id,)).fetchone():
            return 0
        request = LLMRequest(
            messages=[Message(role="system", content=system),
                      Message(role="user", content="Locate the labels of this figure.",
                              images=[f"occlusion:{occlusion_id}"])],
            output_schema=SCHEMA, num_ctx=min(reading.NUM_CTX, settings.generation_max_ctx),
            temperature=0, think=False, max_tokens=MAX_TOKENS)
        # The boxes of the PDF's text, as they are now: the answer's handling then needs the database only.
        texts = text_boxes(_layout(settings, documents.get(conn, row["document_id"]), row["page_no"]), row)
        job_id = queue.enqueue(conn, "ocr", settings.generation_model, request, now,
                               context={"prompt_version": version, "texts": texts})
        # document_id stays NULL: the readings of the pages are counted, cancelled… by it
        conn.execute("UPDATE jobs SET occlusion_id = ? WHERE id = ?", (occlusion_id, job_id))
    return 1


def cancel(conn: sqlite3.Connection, doc_id: int) -> int:
    return conn.execute(f"DELETE FROM jobs WHERE {ACTIVE} AND occlusion_id IN"
                        " (SELECT id FROM occlusions WHERE document_id = ?)", (doc_id,)).rowcount


def _changeable(conn: sqlite3.Connection, occlusion_id: int) -> sqlite3.Row:
    row = get(conn, occlusion_id)
    if row["anki_state"] != "none":
        raise OcclusionError("schéma déjà ajouté à Anki : il ne se modifie plus ici")
    return row


# --- masks -------------------------------------------------------------------------------------


def text_boxes(layout: dict | None, zone: Any) -> list[list[float]]:
    """The PDF's text lines whose centre is in the zone, as fractions of it."""
    out = []
    w, h = zone["x1"] - zone["x0"], zone["y1"] - zone["y0"]
    for line in (layout or {}).get("lines", []):
        cx, cy = (line["x0"] + line["x1"]) / 2, (line["y0"] + line["y1"]) / 2
        if zone["x0"] <= cx <= zone["x1"] and zone["y0"] <= cy <= zone["y1"]:
            out.append([round(v, 4) for v in ((line["x0"] - zone["x0"]) / w, (line["y0"] - zone["y0"]) / h,
                                              (line["x1"] - zone["x0"]) / w, (line["y1"] - zone["y0"]) / h)])
    return out


def _grow(box: tuple, margin: float) -> tuple[float, float, float, float]:
    return max(0.0, box[0] - margin), max(0.0, box[1] - margin), min(1.0, box[2] + margin), min(1.0, box[3] + margin)


def _snap(box: tuple, texts: list[list[float]]) -> tuple[float, float, float, float]:
    """The box of the PDF's text found where the model saw the label, else the model's box with a margin."""
    near = _grow(box, MODEL_MARGIN)
    found = [t for t in texts if near[0] <= (t[0] + t[2]) / 2 <= near[2] and near[1] <= (t[1] + t[3]) / 2 <= near[3]]
    if found:
        union = (min(t[0] for t in found), min(t[1] for t in found), max(t[2] for t in found), max(t[3] for t in found))
        # a line running far beyond the label (two labels side by side, a caption) would hide too much
        if (union[2] - union[0]) <= 1.6 * (near[2] - near[0]) and (union[3] - union[1]) <= 1.6 * (near[3] - near[1]):
            return _grow(union, TEXT_MARGIN)
    return near


def masks_from(data: dict, texts: list[list[float]]) -> list[dict]:
    labels = data.get("labels")
    if not isinstance(labels, list):
        raise InvalidResult('clé "labels" absente ou invalide')
    found = []
    for item in labels:
        if not isinstance(item, dict) or not isinstance(item.get("label"), str):
            continue
        b = item.get("bbox_2d")
        if not isinstance(b, list) or len(b) != 4 or not all(isinstance(v, (int, float)) for v in b):
            continue
        x0, x1 = sorted(min(1.0, max(0.0, v / 1000)) for v in (b[0], b[2]))
        y0, y1 = sorted(min(1.0, max(0.0, v / 1000)) for v in (b[1], b[3]))
        if x1 - x0 < MIN_SIDE or y1 - y0 < MIN_SIDE:
            continue
        found.append((bool(item.get("worth", True)), " ".join(item["label"].split())[:MAX_LABEL_CHARS],
                      _snap((x0, y0, x1, y1), texts)))
    if any(worth for worth, _, _ in found):
        found = [f for f in found if f[0]]
    out = []
    for _, label, box in found:
        mask = {"label": label, **{k: round(v, 4) for k, v in zip(("x0", "y0", "x1", "y1"), box)}}
        if mask not in out:
            out.append(mask)
    return out[:MAX_MASKS]


def handle_result(conn: sqlite3.Connection, job: sqlite3.Row, raw: Any, now: int) -> None:
    """Result hook of the `ocr` jobs of a figure (runs inside queue.complete()'s transaction)."""
    data = parse_content(raw)
    context = json.loads(job["context_json"] or "{}")
    masks = masks_from(data, context.get("texts", []))
    title = data.get("title") if isinstance(data.get("title"), str) else ""
    conn.execute(  # a title the user typed stays; nothing changes once the figure is in Anki
        "UPDATE occlusions SET masks_json = ?, title = CASE WHEN title = '' THEN ? ELSE title END, validated = 0,"
        " model = ?, prompt_version = ?, exported_at = NULL, updated_at = ? WHERE id = ? AND anki_state = 'none'",
        (json.dumps(masks, ensure_ascii=False), " ".join(title.split())[:MAX_TITLE_CHARS], job["model"],
         context.get("prompt_version"), now, job["occlusion_id"]))


def save(conn: sqlite3.Connection, occlusion_id: int, masks: list[dict], title: str, hide_all: bool, validated: bool,
         settings: Settings, now: int) -> None:
    """The user's masks: a search still running is dropped. The first validated figure gives the document a deck."""
    for m in masks:
        if not (0 <= m["x0"] < m["x1"] <= 1 and 0 <= m["y0"] < m["y1"] <= 1):
            raise OcclusionError("cache hors de l'image")
        if m["x1"] - m["x0"] < MIN_SIDE or m["y1"] - m["y0"] < MIN_SIDE:
            raise OcclusionError("cache trop petit")
    if validated and not masks:
        raise OcclusionError("aucun cache : placez-en au moins un")
    masks = [{"label": " ".join(m["label"].split()), **{k: round(m[k], 4) for k in ("x0", "y0", "x1", "y1")}} for m in masks]
    new = (json.dumps(masks, ensure_ascii=False), " ".join(title.split()), int(hide_all), int(validated))
    with queue.immediate(conn):
        row = _changeable(conn, occlusion_id)
        conn.execute(f"DELETE FROM jobs WHERE occlusion_id = ? AND {ACTIVE}", (occlusion_id,))
        same = new == (row["masks_json"], row["title"], row["hide_all"], row["validated"])
        conn.execute("UPDATE occlusions SET masks_json = ?, title = ?, hide_all = ?, validated = ?, updated_at = ?,"
                     " exported_at = CASE WHEN ? THEN exported_at END WHERE id = ?", (*new, now, same, occlusion_id))
        doc = documents.get(conn, row["document_id"])
        if validated and not doc["deck"]:
            conn.execute("UPDATE documents SET deck = ? WHERE id = ?", (_default_deck(conn, doc, settings), doc["id"]))


def _default_deck(conn: sqlite3.Connection, doc: sqlite3.Row, settings: Settings) -> str:
    """The default profile's deck: the user can change it on the document page."""
    decks = {spec.name: spec.deck for _, spec in profiles.list_all(conn)}
    name = profiles.default_name(list(decks), settings.default_profile)
    return profiles.deck_path(decks[name] if name else "CardFactory", doc["title"] or doc["filename"])


def delete(conn: sqlite3.Connection, occlusion_id: int) -> None:
    with queue.immediate(conn):
        _changeable(conn, occlusion_id)
        conn.execute("DELETE FROM occlusions WHERE id = ?", (occlusion_id,))


def state(conn: sqlite3.Connection, doc_id: int) -> list[dict[str, Any]]:
    """The document's figures and where the search for their labels stands."""
    rows = conn.execute(
        "SELECT o.*, j.status AS job_status, j.error AS job_error,"
        " j.attempts AS job_attempts, j.result_json AS job_result FROM occlusions o LEFT JOIN jobs j ON j.id ="
        " (SELECT MAX(id) FROM jobs WHERE occlusion_id = o.id) WHERE o.document_id = ? ORDER BY o.page_no, o.y0, o.x0, o.id",
        (doc_id,)).fetchall()
    return [reading.with_job({
        "id": r["id"], "page": r["page_no"], **{k: r[k] for k in ("x0", "y0", "x1", "y1", "title", "anki_state", "exported_at")},
        "masks": json.loads(r["masks_json"]) if r["masks_json"] else None, "hide_all": bool(r["hide_all"]),
        "validated": bool(r["validated"]), "media_synced": bool(r["media_synced"]),
    }, None if r["job_status"] is None else {"status": r["job_status"], "error": r["job_error"],
                                               "attempts": r["job_attempts"], "result_json": r["job_result"]}) for r in rows]


# --- the note -------------------------------------------------------------------------------------


def to_send(conn: sqlite3.Connection, doc_id: int) -> list[sqlite3.Row]:
    return conn.execute("SELECT o.*, d.deck, d.sha256, COALESCE(d.title, d.filename) AS doc_title"
                        " FROM occlusions o JOIN documents d ON d.id = o.document_id"
                        " WHERE o.document_id = ? AND o.validated = 1 ORDER BY o.page_no, o.y0, o.x0, o.id", (doc_id,)).fetchall()


def guid_for(instance: str, occlusion_id: int) -> str:
    return f"cf-{instance}-f{occlusion_id}"


def image_name(instance: str, occlusion_id: int) -> str:
    """In the user's media folder, shared by all their notes: the instance keeps it unique."""
    return f"cf-{instance}-f{occlusion_id}.jpg"


def image_file(settings: Settings, row: Any) -> Path:
    """The figure as the model, the editor and Anki see it (RenderError when impossible)."""
    return render_page(settings, row["sha256"], row["page_no"], reading.IMAGE_WIDTH, fmt="jpg",
                       timeout=reading.RENDER_TIMEOUT, clip=tuple(row[k] for k in ("x0", "y0", "x1", "y1")))


def occlusion_text(masks: list[dict], hide_all: bool) -> str:
    """Anki's own notation: one cloze, hence one card, per rectangle; oi=1 also hides the others on the question."""
    def rect(m: dict) -> str:
        sides = {"left": m["x0"], "top": m["y0"], "width": m["x1"] - m["x0"], "height": m["y1"] - m["y0"]}
        return ":".join(f"{k}={v:.4f}" for k, v in sides.items())
    return "".join(f"{{{{c{i}::image-occlusion:rect:{rect(m)}{':oi=1' if hide_all else ''}}}}}<br>"
                   for i, m in enumerate(masks, 1))


def tags(row: Any) -> list[str]:
    return [f"src::{profiles.slug(row['doc_title'])}"]


def source(row: Any) -> str:
    return f"{row['doc_title']} — p. {row['page_no']}"
