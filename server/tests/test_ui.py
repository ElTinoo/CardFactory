"""The PWA in a real browser (Playwright + Chromium), against a live server and a fake worker.

Skipped when Playwright's Chromium is not installed (python -m playwright install chromium).
"""

import json
import re
import threading
import time
import urllib.request

import pytest

from app.anki_bridge.bridge import Deck, Snapshot
from app.config import Settings
from app.main import create_app
from tests.anki_server import free_port
from tests.conftest import AUTH, PASSWORD, TOKEN
from tests.gen_helpers import NOTE_TYPES, pretend_downloaded, raw
from tests.pdf_factory import PageSpec, build, to_bytes

playwright_api = pytest.importorskip("playwright.sync_api")
expect = playwright_api.expect
pytestmark = pytest.mark.ui

XSS = '<img src=x onerror="window.__xss=1">'

PROFILE = """name: ui
deck: UI
language: en
goal: A pilot who must fly carrier recoveries by the book.
strategy: single
tags: [ui]
"""


@pytest.fixture(scope="module")
def ui_browser():
    with playwright_api.sync_playwright() as p:
        try:
            b = p.chromium.launch()
        except Exception as exc:  # browser not downloaded
            pytest.skip(f"Chromium for Playwright unavailable: {exc}")
        yield b
        b.close()


@pytest.fixture
def live(settings, tmp_path):
    import uvicorn

    pdir = tmp_path / "profiles"
    pdir.mkdir()
    (pdir / "ui.yaml").write_text(PROFILE, encoding="utf-8")
    s = Settings(**{**settings.model_dump(), "profiles_dir": pdir, "extractor_enabled": True})
    app = create_app(s)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 10
    while not server.started:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    pretend_downloaded(app.state.anki, Snapshot([Deck(1, "Default")], list(NOTE_TYPES)))
    yield f"http://127.0.0.1:{port}"
    server.should_exit = True
    thread.join(5)


@pytest.fixture
def page(ui_browser, live):
    context = ui_browser.new_context(base_url=live)
    pg = context.new_page()
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    # HTTP errors on purpose (wrong password, refused edit) are logged by the browser too: not JS errors.
    pg.on("console", lambda m: m.type == "error" and not m.text.startswith("Failed to load resource")
          and pg.errors.append(m.text))
    yield pg
    context.close()


def worker_answers(base, answer):
    """Fake worker: lease every pending job and answer it."""
    def call(path, body):
        req = urllib.request.Request(base + path, data=json.dumps(body).encode(), method="POST",
                                     headers={**AUTH, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    call("/api/worker/heartbeat", {"worker_id": "ui-test", "gpu_free": True})
    while jobs := call("/api/worker/lease?max=10", {"worker_id": "ui-test"})["jobs"]:
        for job in jobs:
            call(f"/api/worker/jobs/{job['id']}/result", answer)


def cards_answer():
    return raw({
        "Basic": [
            {"Front": "Which calls report fuel state? (2)", "Back": "- Joker\n- Bingo", "importance": 5,
             "source_excerpt": "Carrier landings demand precise airspeed control"},
            {"Front": f"Trap {XSS}?", "Back": f"answer {XSS}", "importance": 4,
             "source_excerpt": "not in the passage at all, invented"},
            {"Front": "Third question?", "Back": "third", "importance": 3,
             "source_excerpt": "Carrier landings demand precise airspeed control"},
        ],
        "Cloze": [{"Text": "A {{c1::wave-off}} is mandatory when the deck is fouled.", "Back Extra": "",
                   "importance": 5, "source_excerpt": "Carrier landings demand precise airspeed control"}],
    })


def question(page):
    return page.locator(".card-face .q")


def login(page):
    page.goto("/")
    page.wait_for_url(re.compile(r"/login$"))
    page.fill("#password", "wrong")
    page.click("#submit")
    page.wait_for_selector("text=Mot de passe incorrect.")
    page.fill("#password", PASSWORD)
    page.click("#submit")
    page.wait_for_selector("h1:has-text('Documents')")


def test_upload_generate_and_review(page, live, tmp_path):
    login(page)

    # upload a PDF; extraction runs in the background
    p = PageSpec()
    p.heading("1. Recovery", 16).paragraph(4, tag="UI")
    pdf_path = tmp_path / "carrier ops.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    page.wait_for_selector("button:has-text('Générer les cartes')", timeout=30000)

    # generate with the profile; a fake worker answers
    page.click("button:has-text('Générer les cartes')")
    expect(page.locator("text=/0 \\/ \\d+ morceaux/")).to_be_visible()
    expect(page.locator("text=/En attente : \\d+ morceau/")).to_be_visible()
    worker_answers(live, cards_answer())
    # no reload: the progress panel notices the end and the page shows the cards
    expect(page.locator("text=Génération terminée.")).to_be_visible(timeout=15000)
    page.wait_for_selector("button:has-text('Relire')")
    assert page.locator(".badge", has_text="À relire").count() >= 1

    # review screen
    page.click("button:has-text('Relire')")
    page.wait_for_selector(".card")
    first = page.text_content(".card-face .q")
    assert first == "Which calls report fuel state? (2)"
    answer = page.locator(".card-face .a").first
    assert answer.inner_text() == "- Joker\n- Bingo"  # one line per list item

    page.keyboard.press("g")  # keep
    expect(question(page)).to_have_text(re.compile(r"^Trap"))
    # the trap card is shown as text, its markup never runs
    assert XSS in page.text_content(".card-face .q")
    assert page.evaluate("window.__xss") is None
    assert page.locator(".card-face img").count() == 0
    assert page.is_visible("text=Extrait non retrouvé")
    page.keyboard.press("r")  # reject

    expect(question(page)).to_have_text("Third question?")
    page.keyboard.press("u")  # undo: back to the trap card
    expect(question(page)).to_have_text(re.compile(r"^Trap"))
    page.keyboard.press("ArrowLeft")  # reject again
    expect(question(page)).to_have_text("Third question?")

    page.keyboard.press("m")  # edit
    page.fill("textarea[name='Back']", "")
    page.click("button:has-text('Enregistrer')")
    page.wait_for_selector("text=réponse vide")  # refused by the server rules
    page.fill("textarea[name='Back']", "- one\n- two")
    page.fill("textarea[name='Front']", "Third question, better? (2)")
    page.keyboard.press("Control+Enter")

    page.wait_for_selector(".card-face .deletion")  # the cloze card, deletion highlighted
    assert page.text_content(".card-face .deletion") == "wave-off"
    page.click("button:has-text('Garder')")
    page.wait_for_selector("h1:has-text('Relecture terminée')")

    # back on the document: statuses as decided
    page.click("button:has-text('Retour au document')")
    page.wait_for_selector("h2:has-text('Cartes')")
    assert page.locator(".row .badge", has_text="Validé").count() == 1
    rows = page.locator("tbody tr")
    assert rows.count() == 4
    statuses = sorted(rows.nth(i).locator(".badge").inner_text() for i in range(4))
    assert statuses == ["Gardée", "Gardée", "Modifiée", "Rejetée"]
    assert page.errors == []


def test_bulk_selection_and_status_page(page, live, tmp_path):
    login(page)
    p = PageSpec()
    p.heading("1. Launch", 16).paragraph(4, tag="BULK")
    pdf_path = tmp_path / "launch.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_selector("button:has-text('Générer les cartes')", timeout=30000)
    page.click("button:has-text('Générer les cartes')")
    page.wait_for_selector("text=/\\d+ \\/ \\d+ morceaux/")
    worker_answers(live, cards_answer())
    page.reload()
    page.wait_for_selector("tbody tr")
    page.check("thead input[type=checkbox]")
    page.click("button:has-text('rejeter')")
    page.wait_for_selector(".row .badge:has-text('Validé')")
    assert page.locator("tbody .badge", has_text="Rejetée").count() == 4

    page.click("header nav a:has-text('État')")
    page.wait_for_selector("h2:has-text('Worker')")
    assert page.is_visible("text=ui-test")  # the fake worker's last visit
    assert page.is_visible("text=Synchro non configurée")
    page.click("button:has-text('Se déconnecter')")
    page.wait_for_url(re.compile(r"/login$"))
    assert page.errors == []


def test_upload_of_a_non_pdf_shows_an_error(page, tmp_path):
    login(page)
    bad = tmp_path / "notes.pdf"
    bad.write_bytes(b"not a pdf")
    page.set_input_files("#file-input", str(bad))
    page.wait_for_selector(".toast-error")
    assert "not a PDF" in page.text_content(".toast-error")


@pytest.fixture
def live_anki(settings, tmp_path):
    """A live app connected to a real sync server whose collection comes from a 'desktop'."""
    import uvicorn

    from tests.anki_server import PASSWORD as SYNC_PASSWORD
    from tests.anki_server import USER as SYNC_USER
    from tests.anki_server import Desktop, SyncServer

    sync = SyncServer(tmp_path / "sync")
    desktop = Desktop(tmp_path / "desktop" / "collection.anki2", sync.endpoint)
    desktop.add("Seed")
    desktop.sync()
    pdir = tmp_path / "profiles"
    pdir.mkdir()
    (pdir / "ui.yaml").write_text(PROFILE, encoding="utf-8")
    s = Settings(**{**settings.model_dump(), "profiles_dir": pdir, "extractor_enabled": True,
                    "anki_sync_endpoint": sync.endpoint, "anki_sync_username": SYNC_USER,
                    "anki_sync_password": SYNC_PASSWORD, "anki_sync_on_startup": False})
    app = create_app(s)
    port = free_port()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    while not server.started:
        time.sleep(0.05)
    app.state.anki.sync()
    yield f"http://127.0.0.1:{port}", desktop
    server.should_exit = True
    thread.join(5)
    desktop.close()
    sync.stop()


def test_send_reviewed_cards_to_anki(ui_browser, live_anki, tmp_path):
    base, desktop = live_anki
    context = ui_browser.new_context(base_url=base)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    login(page)
    p = PageSpec()
    p.heading("1. Fuel", 16).paragraph(4, tag="ANKI")
    pdf_path = tmp_path / "fuel.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_selector("button:has-text('Générer les cartes')", timeout=30000)
    page.click("button:has-text('Générer les cartes')")
    page.wait_for_selector("text=/\\d+ \\/ \\d+ morceaux/")
    worker_answers(base, cards_answer())
    page.reload()
    page.click("button:has-text('Relire')")
    page.wait_for_selector(".card")
    for key in ("g", "r", "r"):  # keep the list card, reject two, then the cloze
        before = page.text_content(".card .meta")
        page.keyboard.press(key)
        expect(page.locator(".card .meta")).not_to_have_text(before)
    page.keyboard.press("g")
    page.wait_for_selector("h1:has-text('Relecture terminée')")
    page.click("button:has-text('Retour au document')")
    page.click("button:has-text('Envoyer vers Anki (2)')")
    page.wait_for_selector(".row .badge:has-text('Dans Anki')")
    assert page.locator("tbody .badge-in_anki").count() == 2

    desktop.sync()
    fronts = sorted(desktop.col.get_note(i).fields[0] for i in desktop.col.find_notes("tag:ui"))
    assert fronts == ["A {{c1::wave-off}} is mandatory when the deck is fouled.", "Which calls report fuel state? (2)"]
    back = desktop.col.get_note(desktop.col.find_notes('"Front:Which calls*"')[0])["Back"]
    assert back == "<ul><li>Joker</li><li>Bingo</li></ul>"
    assert errors == []
    context.close()


def test_fast_double_press_does_not_skip_a_card(page, live, tmp_path):
    login(page)
    p = PageSpec()
    p.heading("1. Fast", 16).paragraph(4, tag="FAST")
    pdf_path = tmp_path / "fast.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_selector("button:has-text('Générer les cartes')", timeout=30000)
    page.click("button:has-text('Générer les cartes')")
    page.wait_for_selector("text=/\\d+ \\/ \\d+ morceaux/")
    worker_answers(live, cards_answer())
    page.reload()
    page.click("button:has-text('Relire')")
    page.wait_for_selector(".card")
    page.keyboard.press("g")
    page.keyboard.press("g")  # pressed before the next card is shown: ignored
    expect(question(page)).to_have_text(re.compile(r"^Trap"))
    expect(page.locator(".card .meta")).to_contain_text("2 / 4")


def setting(page, base, key):
    """Read a setting through the API, with the page's session."""
    return next(x for x in page.request.get(f"{base}/api/settings").json()["settings"] if x["key"] == key)


def test_settings_page(page, live):
    login(page)
    page.click("header nav a:has-text('Paramètres')")
    page.wait_for_selector("h1:has-text('Paramètres')")
    documents = page.locator("form[data-section=documents]")
    expect(documents.locator("text=Taille maximale d'un PDF")).to_be_visible()

    # change a setting: it is saved, marked as changed here, and applies at once
    documents.locator("input[name=max_upload_mb]").fill("7")
    documents.locator("button:has-text('Enregistrer')").click()
    expect(page.locator("text=Paramètres enregistrés.")).to_be_visible()
    expect(documents.locator("text=modifié ici")).to_be_visible()
    assert setting(page, live, "max_upload_mb")["value"] == 7

    # back to the default
    documents.locator("button:has-text('Rétablir')").click()
    expect(documents.locator("text=modifié ici")).to_have_count(0)
    assert setting(page, live, "max_upload_mb")["value"] == 100

    # an invalid value is refused with the server's message
    documents.locator("input[name=max_pages]").evaluate("el => el.removeAttribute('min')")
    documents.locator("input[name=max_pages]").fill("0")
    documents.locator("button:has-text('Enregistrer')").click()
    expect(page.locator(".toast-error", has_text="Nombre maximal de pages")).to_be_visible()

    # worker settings offer the vendors; secrets are shown as present, never their values
    expect(page.locator("form[data-section=worker] select[name=worker_gpu_check] option")).to_have_count(5)
    expect(page.locator("text=WORKER_TOKEN configuré")).to_be_visible()
    assert TOKEN not in page.content()
    assert page.errors == []
