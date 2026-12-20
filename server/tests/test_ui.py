"""The PWA in a real browser (Playwright + Chromium), against a live server and a fake worker.

Skipped when Playwright's Chromium is not installed (python -m playwright install chromium).
"""

import os
import json
import re
import threading
import time
import urllib.request

import pymupdf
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


def until(page, script, timeout=20000):
    """Wait until the async `script` (run in the page) is true. (wait_for_function would take its promise for a value.)"""
    deadline = time.monotonic() + timeout / 1000
    while not page.evaluate(script):
        assert time.monotonic() < deadline, f"still false after {timeout} ms: {script}"
        page.wait_for_timeout(200)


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



SETTINGS = ("Préparation", "Génération", "Texte découpé", "Avancé")


def section(page, name, timeout=None):
    """A tab of a document; the settings' ones are under "Réglages"."""
    kw = {"timeout": timeout} if timeout else {}
    if name in SETTINGS:
        page.click(".doc-tabs a:has-text('Réglages')", **kw)
        page.click(f".sub-tabs a:has-text('{name}')", **kw)
    else:
        page.click(f".doc-tabs a:has-text('{name}')", **kw)

def login(page):
    page.goto("/")
    page.wait_for_url(re.compile(r"/login$"))
    page.fill("#password", "wrong")
    page.click("#submit")
    page.wait_for_selector("text=Mot de passe incorrect.")
    page.fill("#password", PASSWORD)
    page.click("#submit")
    page.wait_for_selector("h1:has-text('Vos documents')")


def upload_and_generate(page, base, tmp_path, tag, name="doc.pdf"):
    """Upload a one-section PDF, start the generation from the document page, let the fake worker answer."""
    p = PageSpec()
    p.heading("1. Recovery", 16).paragraph(4, tag=tag)
    pdf_path = tmp_path / name
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    page.click("button:has-text('Générer les cartes')", timeout=30000)  # the document card's main action
    page.click("button:has-text('Lancer la génération')")
    expect(page.locator("text=/0 \\/ \\d+ morceaux/").first).to_be_visible()
    expect(page.locator("text=/En attente : \\d+ morceau/")).to_be_visible()
    worker_answers(base, cards_answer())
    # no reload: the progress notices the end and the page is rebuilt
    expect(page.locator("text=Génération terminée.")).to_be_visible(timeout=15000)


def counter(page):
    return page.locator(".review-head .small")


def test_upload_generate_and_review(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "UI", "carrier ops.pdf")
    expect(page.locator(".doc-head .doc-stage")).to_have_text("À relire")
    page.click("button[aria-label='Renommer le document']")
    page.fill("#doc-title", "Appontage")
    page.keyboard.press("Enter")
    expect(page.locator(".doc-title")).to_have_text("Appontage")

    # review screen
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")
    expect(counter(page)).to_have_text("Relecture · carte 1 sur 4")
    assert page.text_content(".card-face .q") == "Which calls report fuel state? (2)"
    assert page.locator(".card-face .a").first.inner_text() == "- Joker\n- Bingo"  # one line per list item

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
    page.click("button[aria-label^='Rejeter']")  # reject again, with the round button
    expect(question(page)).to_have_text("Third question?")

    page.keyboard.press("m")  # edit
    page.fill("textarea[name='Back']", "")
    page.click("button:has-text('Enregistrer et garder')")
    page.wait_for_selector("text=réponse vide")  # refused by the server rules
    page.fill("textarea[name='Back']", "- one\n- two")
    page.fill("textarea[name='Front']", "Third question, better? (2)")
    page.keyboard.press("Control+Enter")

    page.wait_for_selector(".card-face .deletion")  # the cloze card, deletion highlighted
    assert page.text_content(".card-face .deletion") == "wave-off"
    page.click("button[aria-label^='Garder']")
    page.wait_for_selector("h1:has-text('Relecture terminée')")

    # back on the document: statuses as decided
    page.click("button:has-text('Retour au document')")
    page.wait_for_selector("h2:has-text('Cartes')")
    expect(page.locator(".doc-head .doc-stage")).to_have_text("Relu, à télécharger")
    page.click("button.chip:has-text('Toutes')")
    tags = page.locator(".mini .row .tag:first-child")
    expect(tags).to_have_count(4)
    assert sorted(tags.all_inner_texts()) == ["Gardée", "Gardée", "Modifiée", "Rejetée"]
    assert page.errors == []


def test_swipe_decides(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "SWIPE", "swipe.pdf")
    page.click("button:has-text('Relire 4 cartes')")
    card = page.locator(".review-card")
    card.wait_for()
    box = card.bounding_box()
    y = box["y"] + 40
    page.mouse.move(box["x"] + box["width"] / 2, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 + 60, y, steps=4)  # too short: the card comes back
    page.mouse.up()
    expect(counter(page)).to_have_text("Relecture · carte 1 sur 4")
    page.mouse.move(box["x"] + box["width"] / 2, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 + 200, y, steps=8)  # to the right: keep
    page.mouse.up()
    expect(counter(page)).to_have_text("Relecture · carte 2 sur 4")
    page.mouse.move(box["x"] + box["width"] / 2, y)
    page.mouse.down()
    page.mouse.move(box["x"] + box["width"] / 2 - 200, y, steps=8)  # to the left: reject
    page.mouse.up()
    expect(counter(page)).to_have_text("Relecture · carte 3 sur 4")
    page.click("a[aria-label='Retour au document']")
    page.click("button.chip:has-text('Toutes')")
    tags = sorted(page.locator(".mini .row .tag:first-child").all_inner_texts())
    assert tags == ["Gardée", "Rejetée", "À relire", "À relire"]
    assert page.errors == []


def test_bulk_selection_and_status_panel(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "BULK", "launch.pdf")
    section(page, "Cartes")
    page.click("button:has-text('Tout sélectionner')")
    expect(page.locator(".bulk-bar")).to_contain_text("4 cartes sélectionnées")
    page.click(".bulk-bar button:has-text('Rejeter')")
    expect(page.locator(".doc-head .doc-stage")).to_have_text("Relu")
    page.click("button.chip:has-text('Rejetées')")
    expect(page.locator(".mini")).to_have_count(4)

    # the document card on the documents page
    page.click("header nav a:has-text('Documents')")
    expect(page.locator(".doc-card .eyebrow")).to_have_text("Relu")

    # the status panel replaces the old status page
    page.click("button.pill[aria-label^='Worker']")
    panel = page.locator(".status-panel")
    expect(panel).to_contain_text("ui-test")  # the fake worker's last visit
    expect(panel).to_contain_text("Synchro non configurée")
    panel.locator("button:has-text('Se déconnecter')").click()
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
    upload_and_generate(page, base, tmp_path, "ANKI", "fuel.pdf")
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")
    for n, key in enumerate(("g", "r", "r"), start=2):  # keep the list card, reject two, then the cloze
        page.keyboard.press(key)
        expect(counter(page)).to_have_text(f"Relecture · carte {n} sur 4")
    page.keyboard.press("g")
    page.wait_for_selector("h1:has-text('Relecture terminée')")
    page.click("button:has-text('Retour au document')")
    page.click("button:has-text('Envoyer 2 cartes vers Anki')")
    expect(page.locator(".doc-head .doc-stage")).to_have_text("Dans Anki")
    expect(page.locator(".mini .tag.anki")).to_have_count(2)

    desktop.sync()
    fronts = sorted(desktop.col.get_note(i).fields[0] for i in desktop.col.find_notes("tag:ui"))
    assert fronts == ["A {{c1::wave-off}} is mandatory when the deck is fouled.", "Which calls report fuel state? (2)"]
    back = desktop.col.get_note(desktop.col.find_notes('"Front:Which calls*"')[0])["Back"]
    assert back == "<ul><li>Joker</li><li>Bingo</li></ul>"
    assert errors == []
    context.close()


def test_fast_double_press_does_not_skip_a_card(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "FAST", "fast.pdf")
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")
    page.keyboard.press("g")
    page.keyboard.press("g")  # pressed before the next card is shown: ignored
    expect(question(page)).to_have_text(re.compile(r"^Trap"))
    expect(counter(page)).to_have_text("Relecture · carte 2 sur 4")


def test_phone_layout(ui_browser, live, tmp_path):
    context = ui_browser.new_context(base_url=live, viewport={"width": 390, "height": 844}, has_touch=True)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    login(page)
    upload_and_generate(page, live, tmp_path, "PHONE", "phone.pdf")
    # nothing wider than the screen
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    keep = page.locator("button[aria-label^='Garder']").bounding_box()
    assert keep["width"] >= 44 and keep["height"] >= 44
    assert errors == []
    context.close()


def setting(page, base, key):
    """Read a setting through the API, with the page's session."""
    return next(x for x in page.request.get(f"{base}/api/settings").json()["settings"] if x["key"] == key)


def test_settings_page(page, live):
    login(page)
    page.click("header nav a:has-text('Paramètres')")
    page.wait_for_selector("h1:has-text('Paramètres')")
    # one section at a time, each with its subsections
    expect(page.locator(".settings-nav a")).to_have_text(
        ["Génération", "Documents", "Cartes proches", "Worker et GPU", "Connexion", "Serveur"], use_inner_text=True)
    expect(page.locator(".settings-form")).to_have_attribute("data-section", "generation")
    shots = os.environ.get("UI_SHOTS")
    if shots:
        page.screenshot(path=f"{shots}/settings-generation.png")
    page.click(".settings-nav a:has-text('Documents')")
    documents = page.locator("form[data-section=documents]")
    expect(documents.locator("h3")).to_have_text(["Import", "Découpage", "Extraction du texte", "Conservation"])
    save = documents.locator("button:has-text('Enregistrer')")
    expect(save).to_be_hidden()  # nothing to save yet

    # a value typed survives a look at another section
    documents.locator("input[name=max_upload_mb]").fill("7")
    page.click(".settings-nav a:has-text('Connexion')")
    expect(page.locator("form[data-section=sessions]")).to_be_visible()
    expect(page.locator(".settings-nav a:has-text('Documents') .unsaved")).to_be_visible()
    page.click(".settings-nav a:has-text('Documents')")
    expect(documents.locator("input[name=max_upload_mb]")).to_have_value("7")

    # saved, marked as changed here, and applied at once
    save.click()
    expect(page.locator("text=Paramètres enregistrés.")).to_be_visible()
    expect(documents.locator("text=modifié ici")).to_be_visible()
    expect(page.locator(".unsaved:visible")).to_have_count(0)
    assert setting(page, live, "max_upload_mb")["value"] == 7
    if shots:
        page.screenshot(path=f"{shots}/settings-documents.png", full_page=True)

    # back to the default
    documents.locator("button:has-text('Rétablir')").click()
    expect(documents.locator("text=modifié ici")).to_have_count(0)
    assert setting(page, live, "max_upload_mb")["value"] == 100

    # an invalid value is refused with the server's message; "Annuler" forgets it
    documents.locator("input[name=max_pages]").evaluate("el => el.removeAttribute('min')")
    documents.locator("input[name=max_pages]").fill("0")
    save.click()
    expect(page.locator(".toast-error", has_text="Nombre maximal de pages")).to_be_visible()
    documents.locator("button:has-text('Annuler')").click()
    expect(documents.locator("input[name=max_pages]")).not_to_have_value("0")

    # worker settings offer the vendors; secrets are shown as present, never their values
    page.click(".settings-nav a:has-text('Worker et GPU')")
    expect(page.locator("form[data-section=worker] select[name=worker_gpu_check] option")).to_have_count(5)
    if shots:
        page.screenshot(path=f"{shots}/settings-worker.png", full_page=True)
    page.set_viewport_size({"width": 390, "height": 844})
    page.reload()
    expect(page.locator(".settings-nav a.active")).to_be_in_viewport(ratio=1)
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    if shots:
        page.screenshot(path=f"{shots}/settings-phone.png")
    page.set_viewport_size({"width": 1280, "height": 720})
    page.click(".settings-nav a:has-text('Serveur')")
    expect(page.locator(".param", has_text="WORKER_TOKEN")).to_contain_text("configuré")
    if shots:
        page.screenshot(path=f"{shots}/settings-server.png", full_page=True)
    assert TOKEN not in page.content()
    assert page.errors == []


def test_preparation(page, live, tmp_path):
    login(page)
    specs = []
    for i in range(3):
        p = PageSpec()
        p.heading(f"{i + 1}. Part P{i}", 16).paragraph(4, tag=f"PREP{i}")
        specs.append(p)
    from tests.pdf_factory import with_footer
    pdf_path = tmp_path / "prep.pdf"
    pdf_path.write_bytes(to_bytes(build(with_footer(specs, "Confidential training material"))))
    page.set_input_files("#file-input", str(pdf_path))
    # a new document opens on its preparation, once chunked
    page.wait_for_selector(".prep-page", timeout=30000)
    expect(page.locator(".prep-page")).to_have_count(3)
    expect(page.locator(".prep-page img").first).to_have_js_property("complete", True)
    assert page.locator(".prep-page img").first.evaluate("i => i.naturalWidth") > 0  # rendered by the server
    assert page.locator(".prep-line.removed").count() >= 3  # the repeated footer, page after page
    assert page.locator(".prep-line.heading").count() >= 3

    # large format: the same pages and tools across the screen, from the page enlarged
    page.click("button[aria-label='Agrandir la page 3']")
    expect(page.locator("body")).to_have_class(re.compile("prep-wide"))
    expect(page.locator(".doc-head")).to_be_hidden()  # the large format keeps only the table of contents
    expect(page.locator(".toc")).to_be_visible()
    expect(page.locator(".prep-page").nth(2).locator(".prep-head")).to_be_in_viewport()
    expect(page.locator(".prep-page img").first).to_have_attribute("src", re.compile(r"w=1440"))
    assert page.locator(".prep-page").first.bounding_box()["width"] > 900  # beside the table of contents
    if shots := os.environ.get("UI_SHOTS"):
        page.locator(".prep-page").nth(2).screenshot(path=f"{shots}/prep-wide.png")
    # zoom: − and + by 25 %, the slider, back to 100 % on its value
    sheet3 = page.locator(".prep-page").nth(2).locator(".prep-sheet")
    width = sheet3.bounding_box()["width"]
    page.click("button[aria-label='Zoomer']")
    expect(page.locator(".zoom-value")).to_have_text("125 %")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/zoom.png")
    assert abs(sheet3.bounding_box()["width"] - width * 1.25) < 3
    assert page.locator(".prep-page").nth(2).locator(".prep-view").evaluate("e => e.scrollWidth > e.clientWidth")
    page.locator("#prep-zoom").evaluate("e => { e.value = '50'; e.dispatchEvent(new Event('input')); e.dispatchEvent(new Event('change')); }")
    expect(page.locator(".zoom-value")).to_have_text("50 %")
    assert abs(sheet3.bounding_box()["width"] - width / 2) < 3
    page.click("button[aria-label='Dézoomer']")
    expect(page.locator(".zoom-value")).to_have_text("50 %")  # the minimum
    page.click(".zoom-value")
    expect(page.locator(".zoom-value")).to_have_text("100 %")
    before = page.evaluate("scrollY")
    page.mouse.move(640, 500)
    page.mouse.wheel(0, 500)
    page.wait_for_function(f"() => scrollY > {before}")  # the wheel scrolls the pages

    # exclude page 2, draw an excluded zone on page 3
    page.locator(".prep-page").nth(1).locator("button:has-text('Exclure la page')").click()
    page.click("button.chip:has-text('Exclure une zone')")
    sheet = page.locator(".prep-page").nth(2).locator(".prep-overlay")
    sheet.evaluate("el => el.scrollIntoView({block: 'center'})")  # clear of the sticky tools and save bar
    b = sheet.bounding_box()
    page.mouse.move(b["x"] + b["width"] * 0.1, b["y"] + b["height"] * 0.45)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] * 0.9, b["y"] + b["height"] * 0.62, steps=5)
    page.mouse.up()
    expect(page.locator(".prep-zone.exclude")).to_have_count(1)
    expect(page.locator(".prep-bar")).to_contain_text("non enregistré")
    page.click("button:has-text('Enregistrer et redécouper')")

    # re-chunked with the rules: page 2 excluded, the zone kept
    expect(page.locator(".prep-page").nth(1).locator(".tag")).to_have_text("exclue par vous", timeout=30000)
    expect(page.locator(".prep-zone.exclude")).to_have_count(1)
    expect(page.locator(".prep-bar")).not_to_contain_text("non enregistré")
    expect(page.locator("body")).to_have_class(re.compile("prep-wide"))  # kept after the re-chunking
    page.click("#prep-wide")
    expect(page.locator("body")).not_to_have_class(re.compile("prep-wide"))
    expect(page.locator(".prep-page img").first).to_have_attribute("src", re.compile(r"w=960"))
    page.click("#prep-wide")  # on again: left when the preparation is
    page.goto(re.sub(r"#/doc/(\d+).*", r"#/doc/\1/text", page.url))
    expect(page.locator("body")).not_to_have_class(re.compile("prep-wide"))
    page.wait_for_selector(".chunk-text", state="attached")
    texts = " ".join(page.locator(".chunk-text").all_text_contents())
    assert "PREP1" not in texts and "PREP0" in texts
    assert page.errors == []


def test_profiles(page, live, tmp_path):
    login(page)
    page.click("header nav a:has-text('Profils')")
    expect(page.locator(".doc-card .title", has_text="ui")).to_be_visible()  # the profile from the file
    page.click("button:has-text('+ Nouveau profil')")
    page.fill("#pf-name", "Mauvais Nom")
    page.fill("#pf-goal", "Un pilote qui doit appliquer les procédures d'appontage.")
    page.click("button:has-text('Créer le profil')")
    assert page.locator("#pf-name").evaluate("el => el.validity.valid") is False  # caught by the form
    page.fill("#pf-name", "appontage")
    page.fill("#pf-deck", "DCS::Appontage")
    page.click("button:has-text('+ Ajouter un exemple')")
    page.fill("textarea[aria-label='Front']", "Quel appel annonce le carburant minimal ?")
    page.fill("textarea[aria-label='Back']", "Bingo")
    page.click("button:has-text('Créer le profil')")
    expect(page.locator(".doc-card .title", has_text="appontage")).to_be_visible()

    # edit: a server-side refusal is shown, then a valid change is saved
    page.locator(".doc-card", has_text="appontage").locator("button:has-text('Modifier')").click()
    expect(page.locator("textarea[aria-label='Back']")).to_have_value("Bingo")
    page.fill("#pf-goal", "court")
    page.click("button:has-text('Enregistrer')")
    expect(page.locator(".toast-error")).to_contain_text("goal")
    page.fill("#pf-goal", "Un pilote qui doit appliquer les procédures d'appontage, sans exception.")
    page.fill("#pf-min_importance", "4")
    page.click("button:has-text('Enregistrer')")
    expect(page.locator(".doc-card .title", has_text="appontage")).to_be_visible()

    # duplicate, then use the new profile for a generation
    page.locator(".doc-card", has_text="DCS::Appontage").first.locator("button:has-text('Dupliquer')").click()
    expect(page.locator("#pf-name")).to_have_value("appontage-copie")
    p = PageSpec()
    p.heading("1. Recovery", 16).paragraph(4, tag="PROF")
    pdf_path = tmp_path / "prof.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.click("header nav a:has-text('Documents')")
    page.set_input_files("#file-input", str(pdf_path))
    page.click("button:has-text('Générer les cartes')", timeout=30000)
    expect(page.locator("#profile option")).to_have_count(3)  # ui, appontage, appontage-copie
    options = page.locator("#profile option").all_inner_texts()
    assert any(o.startswith("appontage —") for o in options) and any(o.startswith("appontage-copie") for o in options)
    assert page.errors == []


def test_laboratory(page, live, tmp_path):
    login(page)
    p = PageSpec()
    p.heading("1. Recovery", 16).paragraph(4, tag="LAB1")
    p.heading("2. Launch", 16).paragraph(4, tag="LAB2")
    pdf_path = tmp_path / "lab.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_selector(".prep-page", timeout=30000)  # chunked

    # a test set, drawn at random
    page.click("header nav a:has-text('Laboratoire')")
    page.click('button:has-text("Créer un jeu d\'essai")')
    page.fill("#set-name", "Appontage")
    page.check("input[id^='set-doc-']")
    page.fill("#set-size", "2")
    page.click('button:has-text("Créer le jeu d\'essai")')
    expect(page.locator(".doc-card .title", has_text="Appontage")).to_be_visible()

    # a draft of the "ui" profile
    page.click(".lab-tabs a:has-text('Brouillons')")
    page.click("button:has-text('+ Nouveau brouillon')")
    page.fill("#pf-label", "Consignes courtes")
    page.fill("#pf-instructions", "Des réponses de trois mots au plus.")
    page.click("button:has-text('Enregistrer')")
    expect(page.locator(".doc-card .title", has_text="Consignes courtes")).to_be_visible()

    # an A/B trial: the profile against the draft
    page.click(".lab-tabs a:has-text('Essais')")
    page.fill("#trial-name", "Courtes ou pas")
    page.select_option("#trial-b", label="Consignes courtes")
    page.click('button:has-text("Lancer l\'essai")')
    page.wait_for_url(re.compile(r"#/lab/trials/\d+$"))
    worker_answers(live, cards_answer())
    expect(page.locator('button:has-text("Lever l\'aveugle")')).to_be_visible(timeout=15000)
    expect(page.locator(".lab-column h3", has_text="Jeu 1").first).to_be_visible()
    assert page.locator("text=Consignes courtes").count() == 0  # blind

    # rate the first item: keep everything in column 1, reject in column 2, prefer column 1
    item = page.locator(".lab-item").first
    for button in item.locator(".lab-column").nth(0).locator(".rate-keep").all():
        button.click()
    for button in item.locator(".lab-column").nth(1).locator(".rate-reject").all():
        button.click()
    item.locator("button.chip:has-text('Jeu 1')").click()
    expect(item.locator("button.chip:has-text('Jeu 1')")).to_have_attribute("aria-pressed", "true")
    page.on("dialog", lambda d: d.accept())  # "not every item is rated: reveal anyway?"
    page.click('button:has-text("Lever l\'aveugle")')
    expect(page.locator("table.scores")).to_be_visible()
    expect(page.locator("table.scores thead")).to_contain_text("Brouillon Consignes courtes")
    page.click("button:has-text('Adopter la variante 2')")
    expect(page.locator(".toast")).to_contain_text("Brouillon adopté")
    assert page.errors == []


def test_a_scanned_pdf(page, live, tmp_path):
    import pymupdf

    from tests.test_reading import image

    login(page)
    expect(page.locator(".app-version")).to_contain_text("CardFactory 0.")
    doc = pymupdf.open()
    for i in range(12):
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=image(f"scan {i}"))
    doc.save(tmp_path / "scan.pdf")
    page.set_input_files("#file-input", str(tmp_path / "scan.pdf"))
    page.wait_for_selector(".prep-page", timeout=30000)
    expect(page.locator(".doc-head .doc-stage")).to_have_text("Texte à lire")  # not "ready": there is no text yet
    expect(page.locator("#reading-panel")).to_contain_text("Ce document est scanné")
    expect(page.locator(".prep-sheet.out")).to_have_count(0)  # to read, not excluded
    # the next step: read the pages, in the reader, from the first one without text
    page.locator(".next-step button:has-text('Lire les pages')").click()
    page.wait_for_url(re.compile(r"/read/1$"))
    expect(page.locator(".reader-todo")).to_contain_text("12 pages sans texte")  # drawn: the preparation is gone
    page.goto(page.url.split("#")[0] + "#/doc/" + re.search(r"#/doc/(\d+)", page.url).group(1) + "/prepare")
    page.wait_for_selector("#read-count")

    expect(page.locator(".tag", has_text="à lire par le modèle")).to_have_count(12)
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/scanned.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=f"{shots}/scanned-phone.png")
        page.set_viewport_size({"width": 1280, "height": 720})
    expect(page.locator("#reading-panel")).to_contain_text("pages des 12 restantes")
    page.fill("#read-count", "3")
    page.click("#reading-panel button:text-is('Lire')")
    expect(page.locator(".tag", has_text="lecture en attente")).to_have_count(3)
    expect(page.locator("#reading-panel")).to_contain_text("9 pages sans texte à lire")

    # the worker takes a page: the pill follows it, the model loading first
    def call(path, body):
        req = urllib.request.Request(live + path, data=json.dumps(body).encode(), method="POST",
                                     headers={**AUTH, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=10) as r:
            return json.loads(r.read())

    call("/api/worker/heartbeat", {"worker_id": "ui-test", "gpu_free": True})
    job = call("/api/worker/lease?max=1&kinds=ocr", {"worker_id": "ui-test"})["jobs"][0]
    call("/api/worker/activity", {"worker_id": "ui-test", "job_id": job["id"], "phase": "loading"})
    pill = page.locator(".pill").first
    expect(pill).to_contain_text("chargement du modèle", timeout=10000)
    expect(pill).to_have_attribute("aria-label", re.compile(r"chargement du modèle en mémoire, pour la lecture de la page 1 de « scan »"))
    if shots := os.environ.get("UI_SHOTS"):
        pill.click()
        page.screenshot(path=f"{shots}/worker-loading.png", clip={"x": 600, "y": 0, "width": 680, "height": 260})
        pill.click()
    call("/api/worker/activity", {"worker_id": "ui-test", "job_id": job["id"], "phase": "running"})
    expect(pill).to_contain_text("au travail", timeout=10000)
    expect(pill.locator("progress.pill-bar")).to_have_attribute("max", "3")
    # its panel: the queue, the reading of « scan » first, nothing measured yet
    pill.click()
    queue = page.locator(".status-panel .queue")
    expect(queue.locator(".queue-item")).to_have_count(1)
    expect(queue).to_contain_text("Lecture de « scan »")
    expect(queue).to_contain_text("0 / 3 tâches")
    expect(queue).to_contain_text("Estimation du temps après quelques tâches mesurées.")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/worker-queue.png", clip={"x": 600, "y": 0, "width": 680, "height": 360})
    # stopped: the pages are to read again
    page.once("dialog", lambda d: d.accept())
    queue.locator("button:has-text('Arrêter')").click()
    expect(page.locator(".toast").last).to_contain_text("3 tâches arrêtées")
    expect(page.locator(".tag", has_text="lecture en attente")).to_have_count(0)
    expect(pill).not_to_contain_text("au travail", timeout=10000)

    # a long queue scrolls, and stays where it was scrolled to when the panel is redrawn
    doc_id = int(re.search(r"#/doc/(\d+)", page.url).group(1))
    page.evaluate("""async (id) => { for (let n = 1; n <= 12; n++) await fetch(`/api/documents/${id}/reading`,
        { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ pages: [n] }) }); }""", doc_id)
    items = page.locator(".status-panel .queue-item")  # the panel is still open: it follows
    expect(items).to_have_count(12, timeout=10000)
    box = page.locator(".status-panel .queue-list")
    assert box.evaluate("e => e.scrollHeight > e.clientHeight")
    box.evaluate("e => { e.scrollTop = e.scrollHeight; }")
    top = box.evaluate("e => e.scrollTop")
    page.wait_for_timeout(5000)  # a redraw or two
    assert page.locator(".status-panel .queue-list").evaluate("e => e.scrollTop") == top > 0
    expect(items.last).to_be_in_viewport()


def test_read_scanned_pages(page, live, tmp_path):
    from tests.test_reading import BLOCKS, image

    login(page)
    paths = []
    for i in (2, 1):
        paths.append(tmp_path / f"scan{i}.jpg")
        paths[-1].write_bytes(image(f"scan {i}"))
    page.set_input_files("#file-input", [str(p) for p in paths])
    page.wait_for_selector(".prep-page", timeout=30000)
    expect(page.locator(".prep-page")).to_have_count(2)  # the two photos make one document
    page.click("button:has-text('Lire les 2 pages sans texte')")
    expect(page.locator(".tag", has_text="lecture en attente")).to_have_count(2)
    worker_answers(live, raw({**BLOCKS, "blocks": BLOCKS["blocks"] + [{"type": "paragraph", "level": 0, "text": XSS}]}))
    area = page.locator("textarea.read-text").first
    expect(area).to_be_visible(timeout=10000)
    expect(page.locator("#reading-panel")).to_contain_text("2 textes lus à valider")
    area.fill(area.input_value().replace("558", "CORRIGE"))
    page.locator(".prep-page").first.locator("button:has-text('Valider ce texte')").click()
    expect(page.locator(".tag", has_text="lue par le modèle, validée")).to_have_count(1)
    expect(page.locator("#reading-panel")).to_contain_text("1 texte lu à valider")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/reading.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=f"{shots}/reading-phone.png")
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        page.set_viewport_size({"width": 1280, "height": 800})

    section(page, "Génération")
    expect(page.locator(".warn", has_text="1 texte lu à valider")).to_be_visible(timeout=15000)
    section(page, "Texte découpé")
    expect(page.locator("summary .tag")).to_have_text("lu par le modèle : p. 1")
    assert "CORRIGE" in page.locator(".chunk-text").first.text_content()

    # during a generation: the page not validated can be read again, the validated one cannot; nothing to validate
    doc_id = int(re.search(r"#/doc/(\d+)", page.url).group(1))
    status = page.evaluate("""async (id) => {
        const profiles = await (await fetch('/api/profiles')).json();
        const r = await fetch(`/api/documents/${id}/generate`, { method: 'POST', headers: { 'Content-Type': 'application/json' },
            body: JSON.stringify({ profile_id: profiles[0].id }) });
        return r.status; }""", doc_id)
    assert status == 200
    page.goto(f"{live}/#/doc/{doc_id}/prepare")
    expect(page.locator(".busy-parts")).to_contain_text("peuvent quand même être lues")  # its part only (strict parts)
    pages = page.locator(".prep-page")
    expect(pages.nth(1).locator("button:has-text('Relire avec le modèle')")).to_be_visible()
    expect(pages.nth(0).locator("button:has-text('Relire avec le modèle')")).to_have_count(0)
    expect(pages.nth(1).locator("button:has-text('Valider ce texte')")).to_have_count(0)
    assert page.errors == []


def test_readings_that_failed(page, live, tmp_path):
    from tests.test_reading import BLOCKS, image

    login(page)
    paths = []
    for i in (1, 2, 3):
        paths.append(tmp_path / f"scan{i}.jpg")
        paths[-1].write_bytes(image(f"scan {i}"))
    page.set_input_files("#file-input", [str(p) for p in paths])
    page.wait_for_selector(".prep-page", timeout=30000)
    pages = page.locator(".prep-page")
    pages.nth(0).locator("button:has-text('Lire avec le modèle')").click()
    expect(pages.nth(0).locator(".tag", has_text="lecture en attente")).to_be_visible()
    worker_answers(live, raw(BLOCKS))
    page.click("button:has-text('Lire les 2 pages sans texte')")
    expect(page.locator(".tag", has_text="lecture en attente")).to_have_count(2)
    worker_answers(live, raw(f"blocks blocks blocks {XSS}", done_reason="length"))  # cut by the length limit, 3 times

    # the reading panel lists them, each one leads to its page, which says why
    summary = page.locator("#reading-panel .failures summary")
    expect(summary).to_have_text("2 lectures en échec : voir où et pourquoi", timeout=10000)
    summary.click()
    page.locator(".failure-list button", has_text="Page 3").click()
    third = pages.nth(2)
    expect(third).to_have_class(re.compile("flash"))
    expect(third).to_be_in_viewport()
    expect(third.locator(".failure")).to_contain_text("La lecture a échoué après 3 essais")
    expect(third.locator(".failure")).to_contain_text("longueur maximale")
    third.locator(".model-answer summary").click()
    expect(third.locator(".model-answer pre")).to_have_text(f"blocks blocks blocks {XSS}")  # as text
    expect(page.locator("#reading-panel button", has_text="Relire les 2 pages en échec")).to_be_visible()
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/reading-failed.png")
        page.locator("#reading-panel").scroll_into_view_if_needed()
        page.screenshot(path=f"{shots}/reading-failed-list.png")

    # from the home page: the card counts them and opens the list
    page.goto(f"{live}/#/")
    page.click(".doc-card a:has-text('2 lectures en échec')")
    expect(page.locator("#reading-panel .failures[open] .failure-list li")).to_have_count(2)
    page.click("#reading-panel button:has-text('Relire les 2 pages en échec')")
    expect(page.locator(".tag", has_text="lecture en attente")).to_have_count(2)
    expect(page.locator("#reading-panel .failures")).to_have_count(0)
    assert page.errors == []


def test_describe_a_figure(page, live, tmp_path):
    login(page)
    pdf_path = tmp_path / "figure.pdf"
    pdf_path.write_bytes(to_bytes(build([PageSpec().heading("1. Zones", 16).paragraph(4, tag="TEXTE")])))
    page.set_input_files("#file-input", str(pdf_path))
    page.wait_for_selector(".prep-page", timeout=30000)
    page.click("button.chip:has-text('Décrire un schéma')")
    sheet = page.locator(".prep-overlay")
    sheet.evaluate("el => el.scrollIntoView({block: 'center'})")
    b = sheet.bounding_box()
    page.mouse.move(b["x"] + b["width"] * 0.2, b["y"] + b["height"] * 0.45)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] * 0.7, b["y"] + b["height"] * 0.6, steps=5)
    page.mouse.up()
    expect(page.locator(".figure .tag")).to_have_text("description en attente")
    expect(page.locator(".prep-zone.describe .zone-label")).to_have_text("schéma 1")
    expect(page.locator(".prep-bar")).to_be_hidden()  # not a rule to save
    worker_answers(live, raw({"description": f"Deux cylindres {XSS}\n\n- hauteur : 2500 FT"}))
    area = page.locator(".figure textarea")
    expect(area).to_be_visible(timeout=10000)
    area.fill(area.input_value().replace("2500", "2600"))
    if shots := os.environ.get("UI_SHOTS"):
        page.locator(".figure").scroll_into_view_if_needed()
        page.screenshot(path=f"{shots}/figure.png")
    page.click(".figure button:has-text('Valider ce texte')")
    expect(page.locator(".figure .tag")).to_have_text("validé")
    section(page, "Texte découpé")
    expect(page.locator(".chunk-text", has_text="hauteur : 2600 FT")).to_have_count(1, timeout=15000)
    text = page.locator(".chunk-text").first.text_content()
    assert "TEXTE" in text and "[Figure] Deux cylindres" in text
    assert page.errors == []


def test_download_the_cards_without_a_sync_server(page, live, tmp_path):
    from anki.collection import Collection, ImportAnkiPackageOptions, ImportAnkiPackageRequest

    login(page)
    upload_and_generate(page, live, tmp_path, "APKG")
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")
    for n in range(2, 5):
        page.keyboard.press("g")
        expect(counter(page)).to_have_text(f"Relecture · carte {n} sur 4")
    page.keyboard.press("g")
    page.wait_for_selector("h1:has-text('Relecture terminée')")
    page.click("button:has-text('Retour au document')")
    expect(page.locator(".doc-head .doc-stage")).to_have_text("Relu, à télécharger")
    expect(page.locator("button:has-text('vers Anki')")).to_have_count(0)  # no server to send to
    with page.expect_download() as info:
        page.click("button.primary:has-text('Télécharger pour Anki')")
    assert info.value.suggested_filename.endswith(".apkg")
    expect(page.locator(".doc-head .doc-stage")).to_have_text("Exporté")
    expect(page.locator(".mini .tag.anki")).to_have_count(4)
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/apkg.png")
    path = tmp_path / "cards.apkg"
    info.value.save_as(path)
    col = Collection(str(tmp_path / "user.anki2"))
    col.import_anki_package(ImportAnkiPackageRequest(package_path=str(path), options=ImportAnkiPackageOptions()))
    assert col.note_count() == 4
    col.close()
    page.click("a:has-text('Vos documents')")
    expect(page.locator(".doc-card .eyebrow")).to_have_text("Exporté")
    expect(page.locator(".doc-card")).to_contain_text("cartes exportées")
    assert page.errors == []


def test_choose_the_deck(page, live, tmp_path):
    login(page)
    p = PageSpec()
    p.heading("1. Recovery", 16).paragraph(4, tag="DECK")
    pdf_path = tmp_path / "deck.pdf"
    pdf_path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(pdf_path))
    page.click("button:has-text('Générer les cartes')", timeout=30000)
    expect(page.locator("#deck")).not_to_have_value("")  # the profile's
    page.fill("#deck", "Cours::{document}")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/deck-form.png")
    page.click("button:has-text('Lancer la génération')")
    expect(page.locator(".deck-line strong")).to_have_text("Cours::1. Recovery")
    worker_answers(live, cards_answer())
    expect(page.locator("text=Génération terminée.")).to_be_visible(timeout=15000)
    page.click("button[aria-label='Changer le paquet Anki']")
    expect(page.locator("#deck-names option[value='Cours::1. Recovery']")).to_have_count(1)
    page.fill("#doc-deck", f"Mer:: {XSS}")
    if shots:
        page.screenshot(path=f"{shots}/deck-edit.png")
    page.click(".doc-head button:has-text('Enregistrer')")
    expect(page.locator(".deck-line strong")).to_have_text(f"Mer::{XSS}")
    assert page.evaluate("window.__xss") is None and page.errors == []


def test_similar_cards_are_flagged(page, live, tmp_path):
    import httpx

    from tests.conftest import AUTH
    from tests.test_similar import vector

    login(page)
    upload_and_generate(page, live, tmp_path, "SIM1", "one.pdf")
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")
    expect(page.locator(".similar")).to_have_count(0)  # nothing computed yet: as before
    page.keyboard.press("r")
    expect(counter(page)).to_have_text("Relecture · carte 2 sur 4")
    page.goto("/#/")
    upload_and_generate(page, live, tmp_path, "SIM2", "two.pdf")  # the same four cards again
    for _ in range(5):
        jobs = httpx.post(f"{live}/api/worker/lease?kinds=embed", headers=AUTH,
                          json={"worker_id": "ui-test", "models": ["qwen3-embedding:4b"]}).json()["jobs"]
        for job in jobs:
            httpx.post(f"{live}/api/worker/jobs/{job['id']}/result", headers=AUTH,
                       json={"embeddings": [vector(t) for t in job["request"]["body"]["input"]]}).raise_for_status()
    page.reload()
    section(page, "Cartes")
    page.click("button.chip:has-text('Doublons possibles 4')")
    expect(page.locator(".mini .similar")).to_have_count(4)
    if shots := os.environ.get("UI_SHOTS"):
        page.locator(".mini .similar summary").nth(1).click()
        page.screenshot(path=f"{shots}/similar-cards.png")
    page.click("button:has-text('Relire 4 cartes')")
    expect(page.locator(".review-card .similar summary")).to_contain_text("Ressemble à une carte déjà rejetée")
    expect(page.locator(".similar-card")).to_contain_text("100 % · déjà rejetée · document")
    if shots:
        page.screenshot(path=f"{shots}/similar-review.png")
        page.set_viewport_size({"width": 390, "height": 844})
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
    page.keyboard.press("g")
    expect(page.locator(".review-card .similar")).to_contain_text("onerror")  # shown as text
    assert page.evaluate("window.__xss") is None and page.errors == []


def test_highlighted_passages_are_shown(page, live, tmp_path):
    from tests.test_highlights import make

    login(page)
    path = tmp_path / "marked.pdf"
    path.write_bytes(make().tobytes())
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    expect(page.locator("button:has-text('Générer les cartes')").first).to_be_visible(timeout=30000)
    section(page, "Texte découpé")
    expect(page.locator("summary .warn-tag")).to_have_text("passages surlignés")
    page.locator(".panel summary").first.click()
    expect(page.locator(".chunk-text mark.learner")).to_have_text("800 feet")
    expect(page.locator(".chunk-text")).not_to_contain_text("<mark>")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/highlights.png")
    assert page.errors == []


def drag(page, start, end):
    page.mouse.move(*start)
    page.mouse.down()
    page.mouse.move(*end, steps=5)
    page.mouse.up()


def test_hide_the_labels_of_a_figure(page, live, tmp_path):
    from anki.collection import Collection, ImportAnkiPackageOptions, ImportAnkiPackageRequest

    import pymupdf

    login(page)
    photo = pymupdf.open()  # a photo without text: no chunk, nothing to generate, yet cards are possible
    sheet = photo.new_page(width=600, height=400)
    sheet.draw_polyline([(150, 320), (300, 60), (300, 320), (150, 320)], width=2)
    for x, y, name in ((200, 250, "Foc"), (310, 70, "Mat"), (260, 370, "Coque")):
        sheet.insert_text((x, y), name, fontsize=16)
    path = tmp_path / "voilier.png"
    path.write_bytes(sheet.get_pixmap(dpi=150).tobytes("png"))
    page.set_input_files("#file-input", str(path))
    page.wait_for_selector(".prep-page", timeout=30000)

    page.click("button.chip:has-text('Cacher les étiquettes')")
    overlay = page.locator(".prep-overlay")
    overlay.evaluate("el => el.scrollIntoView({block: 'center'})")
    b = overlay.bounding_box()
    drag(page, (b["x"] + b["width"] * 0.05, b["y"] + b["height"] * 0.3), (b["x"] + b["width"] * 0.95, b["y"] + b["height"] * 0.98))
    expect(page.locator(".occlusion .tag")).to_have_text("repérage en attente")
    worker_answers(live, raw({"title": f"Voilier {XSS}", "labels": [
        {"label": f"Foc {XSS}", "bbox_2d": [300, 400, 400, 480], "worth": True},
        {"label": "Coque", "bbox_2d": [420, 850, 560, 940], "worth": True},
        {"label": "Fig. 1", "bbox_2d": [0, 0, 100, 50], "worth": False}]}))
    masks = page.locator(".occlusion .mask")
    expect(masks).to_have_count(2, timeout=10000)
    expect(page.locator(".occlusion .tag")).to_have_text("à valider")

    page.click("button.chip:has-text('Consulter')")
    page.locator(".mask-sheet").evaluate("el => el.scrollIntoView({block: 'center'})")
    page.locator(".mask-sheet img").evaluate("i => i.decode()")
    m, s = masks.first.bounding_box(), page.locator(".mask-sheet").bounding_box()
    middle = (m["x"] + m["width"] / 2, m["y"] + m["height"] / 2)
    drag(page, middle, (middle[0] + 40, middle[1] + 20))  # move
    moved = masks.first.bounding_box()
    assert moved["x"] == pytest.approx(m["x"] + 40, abs=2) and moved["width"] == pytest.approx(m["width"], abs=2)
    h = page.locator(".mask.selected .mask-handle").bounding_box()
    drag(page, (h["x"] + 9, h["y"] + 9), (h["x"] + 39, h["y"] + 9))  # resize
    assert masks.first.bounding_box()["width"] == pytest.approx(m["width"] + 30, abs=2)
    page.keyboard.press("ArrowLeft")
    assert masks.first.bounding_box()["x"] == pytest.approx(moved["x"] - s["width"] * 0.01, abs=2)

    page.click("button.chip:has-text('Ajouter des caches')")
    drag(page, (s["x"] + s["width"] * 0.55, s["y"] + 30), (s["x"] + s["width"] * 0.65, s["y"] + 60))
    expect(masks).to_have_count(3)
    page.click("button.chip:has-text('Ajouter des caches')")
    masks.nth(1).click()
    expect(page.locator(".occlusion")).to_contain_text("« Coque »")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/occlusion.png")
    page.keyboard.press("Delete")
    expect(masks).to_have_count(2)

    # changes not saved survive a visit to another section
    section(page, "Avancé")
    section(page, "Préparation")
    expect(masks).to_have_count(2)
    page.click(".occlusion button:has-text('Valider : 2 cartes')")
    expect(page.locator(".occlusion .tag").first).to_have_text("validé : 2 cartes")
    expect(page.locator(".doc-head .deck-line")).to_be_visible()  # the deck can be chosen

    with page.expect_download() as info:
        page.click("button:has-text('Télécharger pour Anki')")
    path = tmp_path / "figure.apkg"
    info.value.save_as(path)
    col = Collection(str(tmp_path / "user.anki2"))
    col.import_anki_package(ImportAnkiPackageRequest(package_path=str(path), options=ImportAnkiPackageOptions()))
    assert (col.note_count(), col.card_count()) == (1, 2)
    col.close()
    page.goto(re.sub(r"(#/doc/\d+).*", r"\1/cards", page.url))
    expect(page.locator(".doc-main")).to_contain_text("2 cartes sur schéma")
    if shots := os.environ.get("UI_SHOTS"):
        page.set_viewport_size({"width": 390, "height": 800})
        page.goto(page.url.replace("/cards", "/prepare"))
        page.locator(".mask-sheet img").evaluate("i => i.decode()")
        page.locator(".occlusion").evaluate("el => el.scrollIntoView()")
        page.screenshot(path=f"{shots}/occlusion-phone.png")
    page.goto("/#/")
    expect(page.locator(".doc-grid")).to_contain_text("cartes sur schéma")
    assert page.errors == []


def test_the_cards_on_the_page_they_come_from(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "PLACE")
    page.click("button:has-text('Relire 4 cartes')")
    page.click("a:has-text('Vue document')")
    page.wait_for_selector(".prep-page")
    # a page full screen: the wheel to scroll, three sizes
    page.click("button[aria-label='Agrandir la page 1']")
    viewer = page.locator("dialog.viewer")
    expect(viewer).to_be_visible()
    expect(viewer.locator(".viewer-at")).to_contain_text("Page 1 · 1 / ")
    page.wait_for_function("() => document.querySelector('dialog.viewer img').naturalWidth === 1440")
    page.mouse.move(640, 400)
    page.mouse.wheel(0, 600)
    page.wait_for_function("() => document.querySelector('dialog.viewer').scrollTop > 0")
    expect(viewer.locator("button[aria-label='Page suivante']")).to_be_disabled()  # a one-page document
    viewer.locator("button:has-text('Zoom ×2')").click()
    page.wait_for_function("() => document.querySelector('dialog.viewer img').naturalWidth === 2400")
    assert viewer.evaluate("e => e.scrollWidth > e.clientWidth")
    viewer.locator("button:has-text('Largeur')").click()
    page.keyboard.press("Escape")
    expect(page.locator("dialog.viewer")).to_have_count(0)
    expect(page.locator(".doc-tabs a.active")).to_contain_text("Cartes")
    expect(page.locator("button.chip[aria-pressed=true]").first).to_have_text("Toutes 4")
    lines, pop = page.locator(".prep-line.card"), page.locator(".card-pop")
    expect(lines.first).to_have_class(re.compile("to_review"))
    expect(page.locator(".doc-main")).to_contain_text("1 carte sans passage retrouvé")

    lines.first.evaluate("el => el.scrollIntoView({block: 'center'})")
    lines.first.hover()
    expect(pop).to_be_visible()
    expect(pop.locator(".pop-card")).to_have_count(3)  # three cards quote this sentence
    passage, b = lines.first.bounding_box(), pop.bounding_box()
    assert b["y"] >= passage["y"] + passage["height"] or b["y"] + b["height"] <= passage["y"]  # beside it, not over it
    assert b["y"] >= 64 and b["y"] + b["height"] <= 720
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/cards-page.png")
    page.mouse.move(5, 5)
    expect(pop).to_be_hidden()

    lines.first.click()  # kept open
    page.mouse.move(5, 5)
    page.wait_for_timeout(400)
    expect(pop).to_be_visible()
    first = pop.locator(".pop-card").first
    first.locator("button:has-text('Modifier')").click()
    first.locator("textarea").nth(1).fill(f"corrigée {XSS}")
    first.locator("button:has-text('Enregistrer et garder')").click()
    expect(first.locator(".card-tag")).to_have_text("Modifiée")
    expect(first).to_contain_text("corrigée <img")
    pop.locator(".pop-card").nth(1).locator("button:has-text('Rejeter')").click()
    expect(pop.locator(".card-tag").nth(1)).to_have_text("Rejetée")
    expect(page.locator(".doc-head")).to_contain_text("Relecture : 2 / 4 cartes")
    expect(lines.first).to_have_class(re.compile("to_review"))  # the third one still waits
    pop.locator(".pop-card").nth(2).locator("button:has-text('Garder')").click()
    expect(lines.first).to_have_class(re.compile("edited"))
    page.keyboard.press("Escape")
    expect(pop).to_be_hidden()

    page.click("button.chip:has-text('Rejetées 1')")
    expect(lines.first).to_have_class(re.compile("rejected"))
    page.click("button.chip:has-text('À relire 1')")  # the card whose passage was not found
    expect(lines).to_have_count(0)
    page.click("button.chip:has-text('Toutes')")
    lines.first.focus()  # with the keyboard
    page.keyboard.press("Enter")
    expect(pop).to_be_visible()
    page.keyboard.press("Escape")

    page.set_viewport_size({"width": 390, "height": 800})
    lines.first.evaluate("el => el.scrollIntoView({block: 'center'})")
    lines.first.click()
    b = pop.bounding_box()
    assert b["x"] >= 0 and b["x"] + b["width"] <= 390 and b["y"] + b["height"] <= 800
    passage = lines.first.bounding_box()
    assert passage["y"] + passage["height"] <= b["y"]  # not behind the panel
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/cards-phone.png")
    page.locator(".card-pop-close").click()
    page.click("a.chip:has-text('Liste')")
    expect(page.locator(".mini")).to_have_count(1)  # the list opens on those to review
    section(page, "Préparation")  # for the text only
    page.wait_for_selector(".prep-page")
    expect(lines).to_have_count(0)
    page.click("a:has-text('Voir les cartes sur le document')")
    expect(lines.first).to_be_visible()
    assert page.errors == []


def test_changing_the_text_after_the_generation(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "CHANGE")
    section(page, "Cartes")
    page.locator(".mini input[type=checkbox]").first.check()
    page.click(".bulk-bar button:has-text('Garder')")
    expect(page.locator(".doc-head")).to_contain_text("Relecture : 1 / 4 cartes")

    section(page, "Préparation")
    expect(page.locator(".doc-main")).to_contain_text("Des cartes existent déjà")
    page.click("button.chip:has-text('Exclure une zone')")
    line = page.locator(".prep-sheet").first
    line.evaluate("el => window.scrollBy(0, el.getBoundingClientRect().top - 250)")  # its top below the sticky tools
    b = line.bounding_box()
    page.mouse.move(b["x"] + b["width"] * .05, b["y"] + b["height"] * .20)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] * .95, b["y"] + b["height"] * .24, steps=5)
    page.mouse.up()
    page.click("button:has-text('Enregistrer et redécouper')")
    page.click("a:has-text('Mettre à jour les cartes')", timeout=20000)

    panel = page.locator("#changes-panel")
    expect(panel).to_contain_text("3 cartes pas encore relues")
    expect(panel).to_contain_text("1 carte déjà relue")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/changes.png")
    asked = []
    page.once("dialog", lambda d: (asked.append(d.message), d.dismiss()))
    panel.locator("button").click()
    assert asked == ["3 cartes pas encore relues viennent de l'ancien texte et seront supprimées. Continuer ?"]
    expect(page.locator(".doc-head .doc-meta")).to_contain_text("4 cartes")  # refused: nothing happened
    page.once("dialog", lambda d: d.accept())
    panel.locator("button:has-text('Générer 1 morceau modifié')").click()
    expect(panel).to_have_count(0)
    section(page, "Cartes")
    page.click("button.chip:has-text('Toutes')")
    expect(page.locator(".mini:has-text('ancien texte')")).to_have_count(1)
    assert page.errors == []


@pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0
def test_parts_of_a_document(page, live, tmp_path):
    login(page)
    p1 = PageSpec().heading("1. Engines", 18).paragraph(10, tag="ENG")
    p2 = PageSpec().heading("2. Radio", 18).paragraph(9, tag="RADA").paragraph(9, tag="RADB")
    path = tmp_path / "parts.pdf"
    path.write_bytes(to_bytes(build([p1, p2])))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    expect(page.locator(".part-item")).to_have_count(2, timeout=30000)  # several parts: the document opens on them
    section(page, "Préparation")
    page.wait_for_selector(".prep-page")
    labels = page.locator(".part-label")
    expect(labels).to_have_count(2)
    expect(labels.nth(1)).to_contain_text("Partie 2 : 2. Radio")

    page.click("button.chip:has-text('Parties')")
    sheet = page.locator(".prep-page").nth(1).locator(".prep-overlay")
    sheet.evaluate("el => el.scrollIntoView({block: 'center'})")
    layout = json.loads(page.evaluate("async () => JSON.stringify(await (await fetch('/api/documents/1/layout')).json())"))
    line = next(x for x in layout["pages"][1]["lines"] if "RADB" in x["text"])
    b = sheet.bounding_box()
    page.mouse.click(b["x"] + b["width"] * 0.5, b["y"] + b["height"] * (line["y0"] - 2) / layout["pages"][1]["height"])
    expect(page.locator(".part-cut.pending")).to_have_count(1)
    page.once("dialog", lambda d: d.accept("Radio, suite"))
    page.locator(".part-cut.pending button:has-text('Renommer')").click()
    page.once("dialog", lambda d: d.accept("Moteurs"))
    labels.nth(0).locator("button:has-text('Renommer')").click()
    expect(page.locator(".prep-bar")).to_contain_text("2 changements de partie")
    page.click("button:has-text('Enregistrer et redécouper')")
    expect(labels).to_have_count(3, timeout=20000)
    expect(labels.nth(0)).to_contain_text("Moteurs")
    expect(labels.nth(2)).to_contain_text("Partie 3 : Radio, suite")
    if shots := os.environ.get("UI_SHOTS"):
        sheet.evaluate("el => el.scrollIntoView({block: 'center'})")
        page.screenshot(path=f"{shots}/parts.png")

    chunks = json.loads(page.evaluate("async () => JSON.stringify(await (await fetch('/api/documents/1/chunks')).json())"))
    assert [c["part"] for c in chunks] == ["Moteurs", "2. Radio", "Radio, suite"]
    assert "RADB" in chunks[2]["text"] and "RADA" not in chunks[2]["text"]

    page.click("button.chip:has-text('Parties')")
    labels.nth(1).locator("button[aria-label='Fusionner avec la partie précédente']").click()
    expect(page.locator(".part-cut.merged")).to_have_count(1)
    page.click("button:has-text('Enregistrer et redécouper')")
    expect(labels).to_have_count(2, timeout=20000)
    expect(labels.nth(1)).to_contain_text("Partie 2 : Radio, suite")
    assert page.errors == []


@pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0
def test_parts_prepared_and_generated_one_by_one(page, live, tmp_path):
    login(page)
    pages = [PageSpec().heading(f"{i}. {name}", 18).paragraph(10, tag=name.upper()[:3])
             for i, name in ((1, "Engines"), (2, "Radio"), (3, "Fuel"))]
    path = tmp_path / "three.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    cards = page.locator(".part-item")
    expect(cards).to_have_count(3, timeout=30000)
    expect(cards.nth(0)).to_contain_text("Prête à générer")
    expect(cards.nth(2)).to_contain_text("3. Fuel")

    # the first part: the profile and the deck of the document
    cards.nth(0).locator("button:has-text('Générer')").click()
    expect(page.locator("#part-deck-0")).to_be_visible()
    cards.nth(0).locator(".part-form button.primary").click()
    expect(cards.nth(0)).to_contain_text("Génération en cours")

    # meanwhile: the last part is prepared, the one next to the part being generated is locked
    cards.nth(2).locator(".part-menu summary").click()
    cards.nth(2).locator(".menu a:has-text('Préparer')").click()
    page.wait_for_url(re.compile(r"#/doc/\d+/prepare/part/2$"))
    expect(page.locator(".prep-page")).to_have_count(1)
    expect(page.locator(".part-nav")).to_contain_text("partie 3 / 3")
    expect(page.locator(".busy-parts")).to_contain_text("« 1. Engines »")
    page.locator(".part-nav a:has-text('2. Radio')").click()
    expect(page.locator(".prep-page[aria-label='Page 2'] button:has-text('Exclure la page')")).to_have_count(0)
    page.locator(".part-nav a:has-text('3. Fuel')").click()
    page.locator(".prep-page[aria-label='Page 3'] button:has-text('Exclure la page')").click()
    page.click("button:has-text('Enregistrer et redécouper')")
    section(page, "Parties")
    expect(cards).to_have_count(2, timeout=15000)  # part 3 excluded, part 1 still being generated
    expect(cards.nth(0)).to_contain_text("Génération en cours")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/parts-view.png")

    worker_answers(live, cards_answer())
    expect(cards.nth(0)).to_contain_text("À relire", timeout=15000)
    expect(cards.nth(0).locator(".part-act")).to_have_text("Relire 4")
    cards.nth(1).locator("button:has-text('Générer')").click()
    expect(cards.nth(1).locator(".part-form")).to_be_visible()
    expect(page.locator("#part-deck-1")).to_have_count(0)  # the document has its deck
    cards.nth(1).locator(".part-form button.primary").click()
    expect(cards.nth(1)).to_contain_text("Génération en cours")
    worker_answers(live, cards_answer())
    expect(cards.nth(1).locator(".part-act")).to_have_text("Relire 4", timeout=15000)

    cards.nth(1).locator("button:has-text('Relire')").click()
    expect(page.locator(".review-head")).to_contain_text("Partie : 2. Radio")
    expect(counter(page)).to_have_text("Relecture · carte 1 sur 4")
    expect(page.locator(".review-card")).to_be_visible()  # the card loaded, its keys ready
    page.keyboard.press("g")  # keep
    expect(counter(page)).to_have_text("Relecture · carte 2 sur 4")
    page.locator(".review-head a.back").click()
    expect(cards).to_have_count(2)

    cards.nth(1).locator(".part-menu summary").click()
    cards.nth(1).locator(".menu button:has-text('Régénérer')").click()
    expect(cards.nth(1)).to_contain_text("3 cartes pas encore relues seront supprimées. 1 carte déjà relue reste")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/parts-regenerate.png")
    cards.nth(1).locator("button:has-text('Régénérer et remplacer 3 cartes')").click()
    expect(cards.nth(1)).to_contain_text("Génération en cours")
    worker_answers(live, cards_answer())
    expect(cards.nth(1).locator(".part-act")).to_have_text("Relire 4", timeout=15000)
    expect(cards.nth(1)).to_contain_text("5 cartes")
    expect(cards.nth(0).locator(".part-act")).to_have_text("Relire 4")  # the other part did not move
    page.check("#subdecks")
    expect(page.locator("#subdecks")).to_be_checked()
    doc = json.loads(page.evaluate("async () => JSON.stringify(await (await fetch('/api/documents/1')).json())"))
    assert doc["subdecks"] is True
    page.click("a:has-text('← Vos documents')")
    expect(page.locator(".doc-card")).to_contain_text("2 parties")
    assert page.errors == []


def test_cut_every_n_pages(page, live, tmp_path):
    login(page)
    pages = [PageSpec().heading("1. Manual", 18).paragraph(6, tag="P1")] + [PageSpec().paragraph(6, tag=f"P{i}") for i in range(2, 6)]
    path = tmp_path / "manual.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    page.wait_for_selector(".prep-page", timeout=30000)  # one part: the preparation, as before
    page.fill("#cut-every", "2")
    page.click("button:has-text('Ajouter les coupures')")
    expect(page.locator(".part-cut.pending")).to_have_count(2)
    page.click("button:has-text('Enregistrer et redécouper')")
    section(page, "Parties", timeout=20000)
    cards = page.locator(".part-item")
    expect(cards).to_have_count(3)
    for i, (name, pages_) in enumerate((("Pages 1–2", "p. 1–2"), ("Pages 3–4", "p. 3–4"), ("Page 5", "p. 5"))):
        expect(cards.nth(i)).to_contain_text(name)
        expect(cards.nth(i)).to_contain_text(pages_)
    assert page.errors == []


def test_a_figure_under_the_answer(page, live, tmp_path):
    """The model shows a described figure under a card's answer; the user removes it, then adds it again."""
    login(page)
    p = PageSpec()
    p.heading("1. Holding", 16).paragraph(4, tag="HOLD")
    (tmp_path / "doc.pdf").write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(tmp_path / "doc.pdf"))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    page.wait_for_selector(".prep-page", timeout=30000)

    def fetch(method, path, body=None):
        return page.evaluate("""async ([method, path, body]) => {
            const r = await fetch('/api' + path, {method, headers: {'Content-Type': 'application/json'},
                                                  body: body === null ? undefined : JSON.stringify(body)});
            return r.status === 204 ? null : await r.json(); }""", [method, path, body])

    zone = fetch("POST", "/documents/1/zones", {"page": 1, "x0": 50, "y0": 300, "x1": 250, "y1": 400})["id"]
    worker_answers(live, raw(json.dumps({"description": "Holding pattern: a left-hand racetrack."})))
    fetch("PUT", f"/documents/1/zones/{zone}/text", {"text": "Holding pattern: a left-hand racetrack.", "validated": True})
    deadline = time.monotonic() + 20
    while "[Figure]" not in "".join(c["text"] for c in fetch("GET", "/documents/1/chunks")):
        assert time.monotonic() < deadline
        time.sleep(0.2)
    profile = fetch("GET", "/profiles")[0]["id"]
    assert "error" not in str(fetch("POST", "/documents/1/generate", {"profile_id": profile}))
    worker_answers(live, raw({"cards": [{"note_type": "Basic", "Front": "Which way do you turn in the hold?", "Back": "Left",
                                         "importance": 4, "source_excerpt": "x", "figure": 1}]}))

    page.goto(f"{live}/#/review/1")
    figure = page.locator(".review-card img.card-figure")
    expect(figure).to_be_visible()
    assert figure.evaluate("img => img.complete && img.naturalWidth") > 0  # rendered, not broken
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/figure-review.png", full_page=True)
    page.click("button:has-text('Retirer le schéma')")
    expect(figure).to_have_count(0)
    page.click("button:has-text('Ajouter un schéma')")
    page.click(".figure-choice")
    expect(figure).to_be_visible()
    page.keyboard.press("g")
    expect(page.locator(".review-head")).not_to_contain_text("carte 1 sur")  # kept, with its figure
    page.goto(f"{live}/#/doc/1/cards")
    expect(page.locator(".mini .mini-figure img")).to_be_visible()
    assert page.errors == []


def test_a_figure_described_after_the_cards(page, live, tmp_path):
    """A figure validated once the cards exist: the model proposes it; the user adds it to one card, ignores it on another."""
    login(page)
    p = PageSpec()
    p.heading("1. Holding", 16).paragraph(4, tag="HOLD")
    (tmp_path / "doc.pdf").write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(tmp_path / "doc.pdf"))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    page.wait_for_selector(".prep-page", timeout=30000)

    def fetch(method, path, body=None):
        return page.evaluate("""async ([method, path, body]) => {
            const r = await fetch('/api' + path, {method, headers: {'Content-Type': 'application/json'},
                                                  body: body === null ? undefined : JSON.stringify(body)});
            return r.status === 204 ? null : await r.json(); }""", [method, path, body])

    profile = fetch("GET", "/profiles")[0]["id"]
    assert "error" not in str(fetch("POST", "/documents/1/generate", {"profile_id": profile}))
    worker_answers(live, raw({"cards": [
        {"note_type": "Basic", "Front": "Which way do you turn in the hold?", "Back": "Left", "importance": 4, "source_excerpt": "x"},
        {"note_type": "Basic", "Front": "How long is the inbound leg?", "Back": "1 minute", "importance": 4, "source_excerpt": "x"}]}))
    zone = fetch("POST", "/documents/1/zones", {"page": 1, "x0": 50, "y0": 300, "x1": 250, "y1": 400})["id"]
    worker_answers(live, raw(json.dumps({"description": "Holding pattern: a left-hand racetrack."})))
    got = fetch("PUT", f"/documents/1/zones/{zone}/text", {"text": "Holding pattern: a left-hand racetrack.", "validated": True})
    assert got == {"proposed_to": 2}
    worker_answers(live, raw(json.dumps({"cards": [1, 2]})))

    page.goto(f"{live}/#/doc/1/cards")
    expect(page.locator(".mini .tag:has-text('schéma proposé')")).to_have_count(2)
    page.goto(f"{live}/#/review/1")
    proposal = page.locator(".review-card .figure-proposal")
    expect(proposal).to_be_visible()
    expect(proposal.locator("img.card-figure")).to_have_js_property("complete", True)
    assert proposal.locator("img.card-figure").evaluate("img => img.naturalWidth") > 0
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/figure-proposed.png", full_page=True)
    page.click("button:has-text('Ajouter sous la réponse')")
    expect(proposal).to_have_count(0)
    expect(page.locator(".review-card img.card-figure")).to_be_visible()
    page.keyboard.press("g")
    expect(proposal).to_be_visible()  # the second card
    page.click("button:has-text('Ignorer')")
    expect(proposal).to_have_count(0)
    expect(page.locator(".review-card img.card-figure")).to_have_count(0)
    page.goto(f"{live}/#/doc/1/cards")
    page.click(".chip:has-text('Toutes')")
    expect(page.locator(".mini .mini-figure img")).to_have_count(1)
    expect(page.locator(".mini .tag:has-text('schéma proposé')")).to_have_count(0)
    assert page.errors == []


def test_lessons_from_the_review(page, live, tmp_path):
    """An edit and a rejection become lessons of the profile, by the user's choice only."""
    login(page)
    upload_and_generate(page, live, tmp_path, "LS")
    page.click("button:has-text('Relire 4 cartes')")
    page.wait_for_selector(".review-card")

    page.keyboard.press("m")  # edit, and learn from it
    page.fill("textarea[name='Front']", "Which two calls report fuel? (2)")
    page.check(".lesson-field input[type=checkbox]")
    page.fill(".lesson-field .lesson-reason", "trop longue")
    page.click("button:has-text('Enregistrer et garder')")
    expect(question(page)).to_have_text(re.compile(r"^Trap"))
    page.keyboard.press("r")  # reject: why, in one tap
    offer = page.locator(".lesson-offer")
    expect(offer).to_contain_text("Carte rejetée")
    offer.locator("button", has_text="hors sujet").click()
    expect(offer).to_contain_text("Leçon retenue : « hors sujet »")
    page.keyboard.press("r")  # rejected without a lesson: the offer moves on to this card
    expect(offer).to_contain_text("Carte rejetée")
    page.keyboard.press("g")
    expect(offer).to_have_count(0)

    lessons = json.loads(page.evaluate("""async () => {
        const profiles = await (await fetch('/api/profiles')).json();
        return JSON.stringify(await (await fetch(`/api/profiles/${profiles[0].id}/lessons`)).json()); }"""))["lessons"]
    assert [(x["kind"], x["reason"]) for x in lessons] == [("reject", "hors sujet"), ("edit", "trop longue")]
    assert lessons[1]["after"]["Front"] == "Which two calls report fuel? (2)"

    # the profile's lessons: seen by the model, switched off, deleted
    profile = json.loads(page.evaluate("async () => JSON.stringify(await (await fetch('/api/profiles')).json())"))[0]["id"]
    page.goto(f"{live}/#/profiles/{profile}")
    panel = page.locator("#lessons-panel")
    expect(panel.locator(".lesson")).to_have_count(2)
    expect(panel.locator(".lesson").first).to_contain_text("hors sujet")
    expect(panel.locator(".lesson").nth(1)).to_contain_text("Which two calls report fuel? (2)")
    expect(panel).to_contain_text("vue par le modèle")
    if shots := os.environ.get("UI_SHOTS"):
        panel.screenshot(path=f"{shots}/lessons.png")
    panel.locator(".lesson").first.locator("input[type=checkbox]").uncheck()
    expect(panel.locator(".lesson.off")).to_have_count(1)
    page.on("dialog", lambda d: d.accept())
    panel.locator(".lesson").nth(1).locator("button:has-text('Supprimer')").click()
    expect(panel.locator(".lesson")).to_have_count(1)
    assert page.errors == []


def test_export_and_import(page, live, tmp_path):
    login(page)
    upload_and_generate(page, live, tmp_path, "EXP")
    doc_url = page.url
    # the document, from "Avancé"
    section(page, "Avancé")
    with page.expect_download() as info:
        page.click("button:has-text('Exporter le document')")
    exported = tmp_path / info.value.suggested_filename
    info.value.save_as(exported)
    assert exported.suffix == ".cardfactory"
    # dropped on the documents page like a PDF: a copy, with its cards
    page.goto(f"{live}/#/")
    page.set_input_files("#file-input", str(exported))
    expect(page.locator(".toast").last).to_contain_text("(copie) » importé, avec le profil")
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    assert page.url != doc_url
    expect(page.locator(".doc-title")).to_contain_text("(copie)")
    expect(page.locator(".doc-head .doc-meta")).to_contain_text("cartes")

    # a profile: exported, imported again under another name
    page.goto(f"{live}/#/profiles")
    with page.expect_download() as info:
        page.locator(".doc-grid > *").first.locator("button:has-text('Exporter')").click()
    profile_file = tmp_path / info.value.suggested_filename
    info.value.save_as(profile_file)
    count = page.locator(".doc-grid > *").count()
    page.set_input_files("#profile-file", str(profile_file))
    expect(page.locator(".toast").last).to_contain_text("importé")
    expect(page.locator(".doc-grid > *")).to_have_count(count + 1)
    assert page.errors == []


def three_documents(page, tmp_path):
    paths = []
    for name in ("Alpha", "Bravo", "Charlie"):
        path = tmp_path / f"{name}.pdf"
        path.write_bytes(to_bytes(build([PageSpec().heading(name, 16).paragraph(2, tag=name.upper())])))
        paths.append(str(path))
    page.set_input_files("#file-input", paths)
    titles = page.locator(".doc-card .title")
    expect(titles).to_have_count(3, timeout=20000)
    return titles


def server_order(page):
    return page.evaluate("async () => (await (await fetch('/api/documents')).json()).map((d) => d.title)")


def test_move_a_document_with_the_mouse(page, live, tmp_path):
    login(page)
    titles = three_documents(page, tmp_path)
    expect(titles).to_have_text(["Charlie", "Bravo", "Alpha"], timeout=20000)
    cards = page.locator(".doc-card")
    first, last = cards.nth(0).bounding_box(), cards.nth(2).bounding_box()
    # the last card onto the right half of the first: it lands just after it, following the pointer meanwhile
    page.mouse.move(last["x"] + 40, last["y"] + 40)
    page.mouse.down()
    page.mouse.move(last["x"] + 30, last["y"] + 30, steps=3)
    page.mouse.move(first["x"] + first["width"] * .75, first["y"] + 40, steps=12)
    moving = page.locator(".doc-card.dragging")
    expect(moving).to_have_count(1)
    expect(page.locator(".doc-placeholder")).to_have_count(1)
    box = moving.bounding_box()
    assert abs(box["x"] + 40 - (first["x"] + first["width"] * .75)) < 12  # it follows the pointer
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/move-document.png")
    page.mouse.up()
    expect(titles).to_have_text(["Charlie", "Alpha", "Bravo"])
    expect(page.locator(".doc-placeholder")).to_have_count(0)
    until(page, "async () => (await (await fetch('/api/documents')).json())[1].title === 'Alpha'")
    assert page.url.endswith("#/")  # the click that ends the move opened nothing
    page.reload()
    expect(titles).to_have_text(["Charlie", "Alpha", "Bravo"])

    # Escape: back to its place, nothing saved
    b = cards.nth(0).bounding_box()
    page.mouse.move(b["x"] + 40, b["y"] + 40)
    page.mouse.down()
    page.mouse.move(cards.nth(2).bounding_box()["x"] + 200, cards.nth(2).bounding_box()["y"] + 40, steps=10)
    page.keyboard.press("Escape")
    page.mouse.up()
    expect(titles).to_have_text(["Charlie", "Alpha", "Bravo"])
    assert server_order(page) == ["Charlie", "Alpha", "Bravo"]

    # the keyboard: Alt + arrows on a focused card
    titles.nth(2).focus()
    page.keyboard.press("Alt+ArrowLeft")
    expect(titles).to_have_text(["Charlie", "Bravo", "Alpha"])
    until(page, "async () => (await (await fetch('/api/documents')).json())[1].title === 'Bravo'")

    # a click is still a click
    titles.nth(0).click()
    page.wait_for_url(re.compile(r"#/doc/\d+"))
    assert page.errors == []


def test_move_a_document_on_a_touch_screen(ui_browser, live, tmp_path):
    context = ui_browser.new_context(base_url=live, viewport={"width": 390, "height": 844}, has_touch=True)
    page = context.new_page()
    errors = []
    page.on("pageerror", lambda e: errors.append(str(e)))
    login(page)
    titles = three_documents(page, tmp_path)
    expect(titles).to_have_text(["Charlie", "Bravo", "Alpha"], timeout=20000)
    cdp = context.new_cdp_session(page)
    touch = lambda kind, x, y: cdp.send("Input.dispatchTouchEvent", {  # noqa: E731
        "type": kind, "touchPoints": [] if kind == "touchEnd" else [{"x": x, "y": y}]})
    cards = page.locator(".doc-card")
    cards.nth(0).scroll_into_view_if_needed()
    a, c = cards.nth(0).bounding_box(), cards.nth(2).bounding_box()
    # one column on a phone: the first card, held, then dragged below the last one
    touch("touchStart", a["x"] + 60, a["y"] + 30)
    page.wait_for_timeout(600)  # the long press
    expect(page.locator(".doc-card.dragging")).to_have_count(1)
    for i in range(1, 13):
        touch("touchMove", a["x"] + 60, a["y"] + 30 + (c["y"] + c["height"] * .8 - a["y"] - 30) * i / 12)
        page.wait_for_timeout(20)
    touch("touchEnd", 0, 0)
    expect(titles).to_have_text(["Bravo", "Alpha", "Charlie"])
    until(page, "async () => (await (await fetch('/api/documents')).json())[2].title === 'Charlie'")
    assert errors == []
    context.close()


def test_a_late_refresh_does_not_open_another_document(page, live, tmp_path):
    """A document being generated refreshes itself; its answer, late, must not replace the document opened meanwhile."""
    login(page)
    upload_and_generate(page, live, tmp_path, "DONE", "done.pdf")  # document 1, at rest
    page.goto(f"{live}/#/")
    p = PageSpec().heading("1. Running", 16).paragraph(4, tag="RUN")
    path = tmp_path / "running.pdf"
    path.write_bytes(to_bytes(build([p])))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/2$"))
    page.click("button:has-text('Générer les cartes')", timeout=30000)
    page.click("button:has-text('Lancer la génération')")
    expect(page.locator("text=/En attente : \\d+ morceau/")).to_be_visible()

    # the next refresh of document 2 answers late: document 1 is opened meanwhile, and document 2 finishes
    page.evaluate("""() => {
        const real = window.fetch;
        window.lateSeen = false;
        window.fetch = async (url, opts) => {
            if (!window.lateSeen && String(url).endsWith('/documents/2/generation')) { window.lateSeen = true; await new Promise((ok) => setTimeout(ok, 2500)); }
            return real(url, opts);
        };
    }""")
    page.wait_for_function("() => window.lateSeen", timeout=10000)
    page.evaluate("location.hash = '#/doc/1/cards'")
    expect(page.locator(".doc-title")).to_have_text("1. Recovery")
    worker_answers(live, cards_answer())
    page.wait_for_timeout(4000)
    expect(page.locator(".doc-title")).to_have_text("1. Recovery")
    assert page.url.endswith("#/doc/1/cards")


def chapters_pdf(tmp_path):
    pages = []
    for i, name in enumerate(("Engines", "Radio", "Fuel"), 1):
        p = PageSpec().heading(f"{i}. {name}", 20).paragraph(5, tag=f"{name.upper()[:3]}A")
        p.heading(f"{i}.1 {name} checks", 14).paragraph(5, tag=f"{name.upper()[:3]}B")
        pages.append(p)
    path = tmp_path / "chapters.pdf"
    path.write_bytes(to_bytes(build(pages)))
    return path


@pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0
def test_table_of_contents_of_the_preparation(page, live, tmp_path):
    login(page)
    page.set_input_files("#file-input", str(chapters_pdf(tmp_path)))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    expect(page.locator(".part-item")).to_have_count(3, timeout=30000)
    section(page, "Préparation")
    toc = page.locator(".toc")
    expect(toc.locator(".toc-part")).to_have_count(3)
    expect(toc.locator(".toc-part").nth(1)).to_contain_text("2. Radio")
    expect(toc.locator(".toc-h3, .toc-h2")).to_have_count(3)  # the sections under the chapters

    # a click goes there, and the place being read is highlighted
    toc.locator(".toc-go", has_text="3.1 Fuel checks").click()
    page.wait_for_function("() => window.scrollY > 300")
    expect(toc.locator("li.current")).to_contain_text("3.1 Fuel checks", timeout=5000)
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/toc.png")
    toc.locator(".toc-go", has_text="1. Engines").click()
    expect(toc.locator("li.current")).to_contain_text("Engines", timeout=5000)

    # fold a part
    toc.locator(".toc-part").nth(0).locator(".toc-fold").click()
    expect(toc.locator(".toc-go", has_text="1.1 Engines checks")).to_have_count(0)
    toc.locator(".toc-part").nth(0).locator(".toc-fold").click()

    # a new part at a heading
    toc.locator("li", has_text="2.1 Radio checks").locator(".toc-add").click()
    expect(toc.locator(".toc-new")).to_contain_text("2.1 Radio checks")
    expect(page.locator(".part-cut.pending")).to_have_count(1)
    page.click("button:has-text('Enregistrer et redécouper')")
    expect(toc.locator(".toc-part")).to_have_count(4, timeout=20000)
    section(page, "Parties")
    expect(page.locator(".part-item")).to_have_count(4)
    expect(page.locator(".part-item").nth(2)).to_contain_text("2.1 Radio checks")

    # the table of contents of one part's preparation: another part's heading opens that part, at that place
    page.locator(".part-item").nth(0).locator(".part-menu summary").click()
    page.locator(".part-item").nth(0).locator(".menu a:has-text('Préparer')").click()
    page.wait_for_url(re.compile(r"/prepare/part/0$"))
    expect(page.locator(".prep-page")).to_have_count(1)
    toc.locator(".toc-go", has_text="3.1 Fuel checks").click()
    page.wait_for_url(re.compile(r"/prepare/part/3$"))
    expect(toc.locator("li.current")).to_contain_text("3.1 Fuel checks", timeout=5000)
    assert page.errors == []


@pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0
def test_add_a_part_from_the_parts_view(page, live, tmp_path):
    login(page)
    page.set_input_files("#file-input", str(chapters_pdf(tmp_path)))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    cards = page.locator(".part-item")
    expect(cards).to_have_count(3, timeout=30000)
    page.click("#add-part")
    page.fill("#new-part-page", "2")
    page.fill("#new-part-name", "Déjà là")
    page.click(".part-add button:has-text('Ajouter')")
    expect(page.locator(".toast", has_text="commence déjà")).to_be_visible()  # page 2 starts with a chapter
    page.click("#add-part")
    page.click(".part-add button:has-text('Placer dans la préparation')")
    page.wait_for_url(re.compile(r"/prepare$"))
    expect(page.locator("button.chip[aria-pressed=true]")).to_have_text("Parties")
    expect(page.locator(".parts-hint")).to_be_visible()
    assert page.errors == []


def test_add_a_part_at_a_page(page, live, tmp_path):
    login(page)
    pages = [PageSpec().heading("1. Manual", 18).paragraph(6, tag="P1")] + [PageSpec().paragraph(6, tag=f"P{i}") for i in range(2, 5)]
    path = tmp_path / "manual.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    page.wait_for_selector(".prep-page", timeout=30000)
    section(page, "Génération")  # one part: no Parties view; from the preparation's table of contents
    section(page, "Préparation")
    page.click("button.chip:has-text('Parties')")
    sheet = page.locator(".prep-page").nth(2).locator(".prep-overlay")
    sheet.evaluate("el => window.scrollBy(0, el.getBoundingClientRect().top - 300)")
    b = sheet.bounding_box()
    page.mouse.click(b["x"] + b["width"] / 2, b["y"] + 5)  # the top of page 3
    expect(page.locator(".toc .toc-new")).to_contain_text("p. 3")
    page.click("button:has-text('Enregistrer et redécouper')")
    section(page, "Parties", timeout=20000)
    cards = page.locator(".part-item")
    expect(cards).to_have_count(2)
    page.click("#add-part")
    page.fill("#new-part-page", "4")
    page.fill("#new-part-name", "Annexe")
    page.click(".part-add button:has-text('Ajouter')")
    expect(cards).to_have_count(3, timeout=20000)
    expect(cards.nth(2)).to_contain_text("Annexe")
    expect(cards.nth(2)).to_contain_text("p. 4")
    expect(cards.nth(1)).to_contain_text("p. 3")
    assert page.errors == []


@pytest.mark.usefixtures("heading_parts")  # new documents cut at their headings, as before 0.10.0
def test_the_plan_of_the_parts(page, live, tmp_path):
    login(page)
    pages = [(PageSpec().heading(f"{n}. Chapitre", 18) if n in (1, 5) else PageSpec()).paragraph(6, tag=f"P{n}") for n in range(1, 9)]
    path = tmp_path / "plan.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    cards = page.locator(".part-item")
    expect(cards).to_have_count(2, timeout=30000)  # the headings' parts
    page.click("#plan-parts")
    rows = page.locator(".plan-row")
    expect(rows).to_have_count(2)  # the current parts
    page.click("button:has-text('Coller une liste')")
    page.fill("#plan-paste", "3-4 Météo\n5 à 6 : Navigation\nbad line")
    page.click("button:has-text('Utiliser cette liste')")
    expect(page.locator(".toast", has_text="Ligne illisible")).to_be_visible()
    page.fill("#plan-paste", "3-4 Météo\n5 à 6 : Navigation")
    page.click("button:has-text('Utiliser cette liste')")
    expect(rows).to_have_count(2)
    expect(rows.nth(1).locator(".plan-name")).to_have_value("Navigation")
    said = []
    page.once("dialog", lambda d: (said.append(d.message), d.accept()))
    page.click("button:has-text('Enregistrer le plan')")
    expect(cards).to_have_count(4, timeout=20000)
    assert said[0].startswith("2 sujets, 2 plages hors plan.")
    in_plan = page.locator(".part-list[aria-label='Parties dans le plan'] .part-item")
    expect(in_plan.locator(".pl-name")).to_have_text(["Météo", "Navigation"])
    aside = page.locator(".aside-parts")
    expect(aside.locator("> summary")).to_have_text("2 parties hors plan · 4 pages")  # folded
    aside.locator("> summary").click()
    expect(aside.locator(".pl-name")).to_have_text(["Hors plan, p. 1–2", "Hors plan, p. 7–8"])
    expect(aside.locator(".part-state").first).to_have_text("Hors plan")

    # two parts chosen: one form for both, with the deck of the document (its first generation)
    page.click("button:has-text('Choisir les 2 prêtes')")
    bar = page.locator(".parts-bar")
    expect(bar).to_contain_text("2 parties choisies")
    bar.locator("button:has-text('Générer')").click()
    expect(page.locator("#parts-deck")).to_be_visible()
    expect(page.locator(".part-form")).to_contain_text("Météo, Navigation (4 pages)")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/plan-parts.png", full_page=True)
    page.click(".part-form button:has-text('Annuler')")
    bar.locator("button:has-text('Annuler')").click()
    expect(bar).to_be_hidden()

    # a part put back in the plan, then out again
    aside.locator(".part-item").nth(1).locator(".part-menu summary").click()
    aside.locator(".part-item").nth(1).locator(".menu button:has-text('Mettre dans le plan')").click()
    expect(in_plan).to_have_count(3, timeout=20000)
    expect(in_plan.nth(2)).to_contain_text("Prête à générer")
    in_plan.nth(2).locator(".part-menu summary").click()
    in_plan.nth(2).locator(".menu button:has-text('Mettre hors plan')").click()
    expect(in_plan).to_have_count(2, timeout=20000)

    # the preparation: the table of contents says it, the headings no longer start parts
    section(page, "Préparation")
    expect(page.locator(".toc .toc-aside")).to_have_count(2)
    expect(page.locator("#auto-parts")).not_to_be_checked()
    page.click("#prep-plan")
    expect(page.locator(".plan-row")).to_have_count(2)
    assert page.errors == []


def test_the_reader(page, live, tmp_path):
    from tests.test_reading import image

    login(page)
    pages = [PageSpec().heading("1. Météo", 18).paragraph(5, tag="UN"), PageSpec().paragraph(5, tag="DEUX"), PageSpec().paragraph(5, tag="TROIS")]
    path = tmp_path / "reader.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    doc_id = int(re.search(r"#/doc/(\d+)", page.url).group(1))
    section(page, "Lire")
    page.wait_for_url(re.compile(r"/read/1$"))
    expect(page.locator("#reader-page")).to_have_value("1")
    page.keyboard.press("ArrowRight")
    expect(page.locator("#reader-page")).to_have_value("2")
    page.wait_for_url(re.compile(r"/read/2$"))

    # page 2 has its own text: a zone "Important" is a rule, saved by itself
    page.click(".reader-tools button.chip:has-text('Important')")
    sheet = page.locator(".reader-overlay")
    b = sheet.bounding_box()
    page.mouse.move(b["x"] + 20, b["y"] + 40)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] - 20, b["y"] + b["height"] / 3, steps=5)
    page.mouse.up()
    expect(sheet.locator(".prep-zone.important")).to_have_count(1)
    expect(page.locator(".reader-saved")).to_have_text("Enregistré", timeout=10000)
    layout = page.evaluate(f"async () => (await (await fetch('/api/documents/{doc_id}/layout')).json()).rules")
    assert layout["zones"][0]["mode"] == "important" and layout["zones"][0]["page"] == 2

    # a new part from page 3, where only what is circled counts
    page.keyboard.press("ArrowRight")
    page.once("dialog", lambda d: d.accept("Suite"))
    page.click("button:has-text('Nouvelle partie ici')")
    expect(page.locator(".reader-saved")).to_have_text("Enregistré", timeout=10000)
    expect(page.locator(".reader-part strong")).to_have_text("Suite", timeout=10000)
    page.check("#marked-only")
    expect(page.locator(".reader-tools button.chip[aria-pressed=true]")).to_have_text("Important")  # chosen before: kept
    page.click(".reader-tools button.chip:has-text('Garder')")
    expect(page.locator(".reader-saved")).to_have_text("Enregistré", timeout=10000)
    expect(page.locator(".reader-end")).to_contain_text("Fin de « Suite »")
    page.click(".reader-end button:has-text('Générer cette partie')")
    expect(page.locator(".toast", has_text="Suite")).to_be_visible(timeout=10000)  # nothing circled: no text to generate
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/reader.png")
        page.emulate_media(color_scheme="dark")
        page.screenshot(path=f"{shots}/reader-dark.png")
        page.emulate_media(color_scheme="light")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=f"{shots}/reader-phone.png")
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        page.set_viewport_size({"width": 1280, "height": 800})

    # back on the home page: the reading goes on where it stopped
    page.goto(f"{live}/#/")
    page.click("a:has-text('Reprendre la lecture p. 3')")
    expect(page.locator("#reader-page")).to_have_value("3")

    # a scan: a zone "Garder" is read by the model, its text checked in the reader
    img = tmp_path / "scan.jpg"
    img.write_bytes(image("scan"))
    page.goto(f"{live}/#/")
    page.set_input_files("#file-input", str(img))
    page.wait_for_selector(".prep-page", timeout=30000)
    section(page, "Lire")
    expect(page.locator(".reader")).to_contain_text("Page sans texte")
    page.click(".reader-tools button.chip:has-text('Garder')")
    sheet = page.locator(".reader-overlay")
    b = sheet.bounding_box()
    page.mouse.move(b["x"] + 10, b["y"] + 10)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 4, steps=5)
    page.mouse.up()
    expect(page.locator(".interest")).to_contain_text("lecture en attente")
    worker_answers(live, raw({"blocks": [{"type": "paragraph", "level": 0, "text": f"Passage gardé {XSS}"}]}))
    area = page.locator(".interest textarea")
    expect(area).to_have_value(f"Passage gardé {XSS}", timeout=10000)
    page.click(".interest button:has-text('Valider ce texte')")
    expect(page.locator(".interest .tag", has_text="validée")).to_be_visible()
    assert page.errors == []


def hatched(page, x0, y0, x1, y1):
    """Whether the hatching shows in this area of the only page shown (shares of its size), on what is really painted."""
    sheet = page.locator(".prep-sheet")
    pix = pymupdf.Pixmap(sheet.screenshot())
    reds = 0
    for x in range(int(x0 * pix.width), int(x1 * pix.width)):
        for y in range(int(y0 * pix.height), int(y1 * pix.height)):
            r, g, _ = pix.pixel(x, y)[:3]
            reds += r - g > 20
    return reds > 20


def test_the_rest_of_a_page_is_hatched_once_a_zone_is_kept(page, live, tmp_path):
    from tests.test_reading import image

    def circle(x0, y0, x1, y1):
        b = page.locator(".reader-overlay").bounding_box()
        page.mouse.move(b["x"] + x0 * b["width"], b["y"] + y0 * b["height"])
        page.mouse.down()
        page.mouse.move(b["x"] + x1 * b["width"], b["y"] + y1 * b["height"], steps=5)
        page.mouse.up()

    page.set_viewport_size({"width": 1000, "height": 1800})
    login(page)
    path = tmp_path / "keep.pdf"
    path.write_bytes(to_bytes(build([PageSpec().heading("1. Météo", 18).paragraph(5, tag="UN")])))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    section(page, "Lire")
    veil, below = page.locator(".prep-veil"), (.3, .8, .6, .9)
    page.click(".reader-tools button.chip:has-text('Important')")
    circle(.1, .6, .4, .7)
    expect(page.locator(".prep-zone.important")).to_have_count(1)
    expect(veil).to_have_count(0)  # an important zone leaves the rest in
    page.click(".reader-tools button.chip:has-text('Garder')")
    circle(.1, .1, .6, .3)
    expect(page.locator(".prep-zone.keep")).to_have_count(1)
    expect(veil).to_have_count(1)
    assert hatched(page, *below) and hatched(page, .7, .15, .9, .25) and not hatched(page, .25, .15, .55, .28)
    circle(.65, .2, .9, .4)  # a second one, drawn over the hatching
    expect(page.locator(".prep-zone.keep")).to_have_count(2)
    assert hatched(page, *below) and not hatched(page, .7, .25, .85, .38) and not hatched(page, .25, .15, .55, .28)
    if shots := os.environ.get("UI_SHOTS"):
        page.locator(".reader-sheet").screenshot(path=f"{shots}/keep.png")
    while page.locator(".prep-zone.keep").count():
        page.locator(".prep-zone.keep .zone-remove").first.click()
    expect(veil).to_have_count(0)
    assert not hatched(page, *below)

    # a scan: the zones are the model's; an image circled stays clear, as it is used too
    img = tmp_path / "scan.jpg"
    img.write_bytes(image("scan"))
    page.goto(f"{live}/#/")
    page.set_input_files("#file-input", str(img))
    page.wait_for_selector(".prep-page", timeout=30000)
    section(page, "Lire")
    page.click(".reader-tools button.chip:has-text('Garder')")
    circle(.1, .1, .5, .3)
    expect(veil).to_have_count(1)
    assert hatched(page, .6, .6, .9, .8)
    page.click(".reader-tools button.chip:has-text('Image')")
    circle(.55, .5, .95, .9)
    expect(page.locator(".prep-zone.describe")).to_have_count(1)
    assert not hatched(page, .7, .6, .9, .8) and hatched(page, .1, .6, .4, .8)
    assert page.errors == []


def test_the_preparation_hatches_the_rest_too(page, live, tmp_path):
    from tests.test_reading import image

    def circle(x0, y0, x1, y1):
        page.locator(".prep-overlay").evaluate("e => e.scrollIntoView({block: 'center'})")
        b = page.locator(".prep-overlay").bounding_box()
        page.mouse.move(b["x"] + x0 * b["width"], b["y"] + y0 * b["height"])
        page.mouse.down()
        page.mouse.move(b["x"] + x1 * b["width"], b["y"] + y1 * b["height"], steps=5)
        page.mouse.up()

    page.set_viewport_size({"width": 1000, "height": 1800})
    login(page)
    path = tmp_path / "keep.pdf"
    path.write_bytes(to_bytes(build([PageSpec().heading("1. Météo", 18).paragraph(5, tag="UN")])))
    page.set_input_files("#file-input", str(path))
    page.wait_for_selector(".prep-page", timeout=30000)
    veil = page.locator(".prep-veil")
    page.click("button.chip:has-text('Ne garder que')")
    circle(.05, .05, .9, .2)
    expect(veil).to_have_count(1)  # at once, before saving
    assert hatched(page, .3, .6, .6, .7) and not hatched(page, .3, .12, .6, .18)
    page.click("button:has-text('Enregistrer et redécouper')")
    expect(page.locator(".prep-line.removed").first).to_be_attached(timeout=30000)  # cut again: the lines left out
    expect(veil).to_have_count(1)
    if shots := os.environ.get("UI_SHOTS"):
        page.locator(".prep-sheet").screenshot(path=f"{shots}/keep-prep.png")
    page.click("button:has-text('Exclure la page')")
    expect(veil).to_have_count(0)  # the page excluded has its own hatching
    page.click("button:has-text('Annuler la règle')")
    page.locator(".prep-zone.keep .zone-remove").click()
    expect(page.locator(".prep-zone.keep")).to_have_count(0)
    expect(veil).to_have_count(0)

    # a scan: a rule would do nothing, the passage is read by the model, as from the reader
    img = tmp_path / "scan.jpg"
    img.write_bytes(image("scan"))
    page.evaluate("onbeforeunload = null")
    page.once("dialog", lambda d: d.accept())
    page.goto(f"{live}/#/")
    page.set_input_files("#file-input", str(img))
    expect(page.locator(".prep-page .tag", has_text="sans texte")).to_be_visible(timeout=30000)
    page.click("button.chip:has-text('Ne garder que')")
    circle(.1, .1, .6, .3)
    expect(page.locator(".interest")).to_contain_text("lecture en attente")
    expect(page.locator(".prep-bar")).to_be_hidden()  # not a rule to save
    expect(veil).to_have_count(1)
    assert hatched(page, .6, .6, .9, .8)
    worker_answers(live, raw({"blocks": [{"type": "paragraph", "level": 0, "text": "Passage seul gardé"}]}))
    expect(page.locator(".interest textarea")).to_have_value("Passage seul gardé", timeout=10000)
    page.click(".interest button:has-text('Valider ce texte')")
    section(page, "Texte découpé")
    expect(page.locator(".chunk-text", has_text="Passage seul gardé")).to_have_count(1, timeout=15000)
    assert page.errors == []


def test_the_journal_of_the_tasks(page, live, tmp_path):
    from tests.test_reading import image

    page.context.grant_permissions(["clipboard-read", "clipboard-write"], origin=live)
    login(page)
    img = tmp_path / "scan.jpg"
    img.write_bytes(image("scan"))
    page.set_input_files("#file-input", str(img))
    page.wait_for_selector(".prep-page", timeout=30000)
    section(page, "Lire")
    expect(page.locator(".journal-panel")).to_have_count(0)  # folded
    page.click("summary:has-text('Voir le journal des tâches')")
    status, lines = page.locator(".journal-status"), page.locator(".journal-list > li")
    expect(status).to_have_text("Aucune tâche en cours.")
    page.click("#reader-read-part")
    expect(status).to_contain_text("1 tâche en attente", timeout=15000)
    expect(status).to_contain_text("Aucun worker ne s'est encore présenté")  # why nothing starts

    # three answers cut short: each attempt shows, live
    worker_answers(live, raw(f'{{"blocks": [{{"text": "{XSS}', done_reason="length"))
    expect(lines.filter(has_text="✗ Échec")).to_have_count(1, timeout=15000)
    expect(lines.filter(has_text="refusé")).to_have_count(2)
    expect(lines.filter(has_text="Essai 1 : envoyé au modèle")).to_have_count(1)
    expect(lines.filter(has_text="limite de tokens atteinte")).to_have_count(3)

    # detailed: a line per request, its measures, the model's last answer as text; kept unfolded when redrawn
    page.check("#journal-detailed")
    expect(page.locator(".journal-row")).to_have_count(3)
    last = page.locator(".journal-row").last
    expect(last).to_contain_text("[1/1]")
    last.locator("summary").click()
    expect(last).to_contain_text("Tokens reçus")
    last.locator("button:has-text('Voir la dernière réponse')").click()
    expect(last.locator("pre")).to_contain_text(XSS)
    page.click("#reader-read-part, button:has-text('Relire la page'), button:has-text('Réessayer'), button:has-text('Faire lire')")
    worker_answers(live, raw({"blocks": [{"type": "paragraph", "level": 0, "text": f"Les États contractants {XSS}"}]}))
    expect(page.locator(".journal-row", has_text="« Les États contractants")).not_to_have_count(0, timeout=15000)
    expect(page.locator(".journal-row").nth(2).locator("pre")).to_contain_text(XSS)
    if shots := os.environ.get("UI_SHOTS"):
        page.locator(".journal").screenshot(path=f"{shots}/journal-detailed.png")

    # the copy leaves the document's text out, unless asked
    page.click("#journal-copy")
    until(page, "async () => (await navigator.clipboard.readText()).includes('[1/1]')")
    assert "contractants" not in page.evaluate("navigator.clipboard.readText()")
    page.check("#journal-excerpts")
    page.click("#journal-copy")
    until(page, "async () => (await navigator.clipboard.readText()).includes('contractants')")
    page.check("#journal-problems")
    expect(page.locator(".journal-row")).to_have_count(3)

    # every document, from the worker's panel; the choice "Détaillé" is kept
    page.click(".pill >> nth=0")
    page.click(".status-panel a:has-text('Voir le journal')")
    expect(page.locator("h1")).to_have_text("Journal des tâches")
    expect(page.locator(".journal-row")).to_have_count(4)
    page.uncheck("#journal-detailed")
    expect(page.locator(".journal-row")).to_have_count(0)
    expect(lines.filter(has_text="✓ Terminé")).to_have_count(1)
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/journal.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=f"{shots}/journal-phone.png")
    page.set_viewport_size({"width": 390, "height": 844})
    assert page.evaluate("document.documentElement.scrollWidth") <= 390
    assert page.errors == []


def test_the_timeline_of_the_parts(page, live, tmp_path):
    login(page)
    pages = [(PageSpec().heading(f"{n}. Chapitre", 18) if n in (1, 5) else PageSpec()).paragraph(6, tag=f"P{n}") for n in range(1, 9)]
    path = tmp_path / "timeline.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    groups, names = page.locator(".tl-group"), page.locator(".part-list .pl-name")
    lines = page.locator(".part-list .part-line")
    # a new document is one part, until the user chooses how to cut it
    section(page, "Parties", timeout=30000)
    expect(groups).to_have_count(1, timeout=30000)
    source = page.locator(".parts-source")
    expect(source).to_contain_text("Tout le document forme une seule partie.")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/parts-choice.png")
    source.locator("button:has-text('Depuis les grands titres')").click()
    expect(groups).to_have_count(2, timeout=30000)
    expect(page.locator(".parts-source-line")).to_contain_text("Les grands titres du document créent des parties.")
    expect(page.locator(".tl-seg")).to_have_count(2)
    expect(page.locator(".tl-page")).to_have_count(8)  # every page, small, under the overview
    expect(page.locator(".tl-page img").first).to_have_js_property("complete", True)
    assert page.locator(".tl-page img").first.evaluate("i => i.naturalWidth") == 160
    expect(page.locator(".tl-frame")).to_be_visible()

    # cut at page 3
    page.click("#tl-cut")
    page.once("dialog", lambda d: d.accept("Trois"))
    page.click(".tl-page[data-page='3']")
    expect(groups).to_have_count(3, timeout=20000)
    expect(names).to_have_text(["1. Chapitre", "Trois", "5. Chapitre"])
    expect(lines.nth(1)).to_contain_text("p. 3–4")

    # a heading's part, its border dragged from page 5 to page 6: it keeps its name
    border = page.locator(".tl-border").nth(1)
    expect(border).to_have_attribute("aria-valuenow", "5")
    b, to = border.bounding_box(), page.locator(".tl-page[data-page='6']").bounding_box()
    page.mouse.move(b["x"] + b["width"] / 2, b["y"] + 40)
    page.mouse.down()
    page.mouse.move(to["x"] + 3, to["y"] + 40, steps=6)
    expect(page.locator(".tl-note")).to_contain_text("« 5. Chapitre » commencera à la page 6")
    expect(page.locator(".tl-page.moving")).to_have_count(1)  # page 5 changes part
    page.mouse.up()
    expect(lines.nth(2)).to_contain_text("p. 6–8", timeout=20000)
    expect(names).to_have_text(["1. Chapitre", "Trois", "5. Chapitre"])
    expect(lines.nth(1)).to_contain_text("p. 3–5")

    # the user's cut, moved with the keyboard
    border = page.locator(".tl-border").nth(0)
    border.focus()
    page.keyboard.press("ArrowLeft")
    expect(border).to_have_attribute("aria-valuenow", "2")
    page.keyboard.press("Enter")
    expect(lines.nth(1)).to_contain_text("p. 2–5", timeout=20000)

    # a part unfolded: its pages, larger; a new part from one of them
    page.locator(".part-fold").nth(1).click()
    shown = page.locator(".part-pages:visible .pp-page")
    expect(shown).to_have_count(4)
    expect(shown.first.locator("img")).to_have_js_property("complete", True)
    assert shown.first.locator("img").evaluate("i => i.naturalWidth") == 320
    expect(shown.first.locator(".pp-cut")).to_have_count(0)  # the part starts there already
    page.once("dialog", lambda d: d.accept("Quatre"))
    shown.nth(2).locator(".pp-cut").click()
    expect(names).to_have_text(["1. Chapitre", "Trois", "Quatre", "5. Chapitre"], timeout=20000)
    expect(page.locator(".part-pages:visible .pp-page")).to_have_count(2)  # still unfolded: "Trois", now p. 2-3

    # Shift + click on a part's name: chosen; a page opens the reader there
    groups.nth(3).locator(".tl-name").click(modifiers=["Shift"])
    expect(page.locator(".parts-bar")).to_contain_text("1 partie choisie")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/timeline.png")
        page.set_viewport_size({"width": 390, "height": 844})
        page.screenshot(path=f"{shots}/timeline-phone.png")
        assert page.evaluate("document.documentElement.scrollWidth") <= 390
        page.set_viewport_size({"width": 1280, "height": 800})
    page.click(".tl-page[data-page='7']")
    page.wait_for_url(re.compile(r"/read/7$"))
    expect(page.locator("#reader-page")).to_have_value("7")
    assert page.errors == []


def test_an_image_for_the_cards_from_the_reader(page, live, tmp_path):
    login(page)
    pages = [PageSpec().heading("1. Circuit", 18).paragraph(5, tag="UN"), PageSpec().paragraph(5, tag="DEUX")]
    path = tmp_path / "image.pdf"
    path.write_bytes(to_bytes(build(pages)))
    page.set_input_files("#file-input", str(path))
    page.wait_for_url(re.compile(r"#/doc/\d+$"))
    doc_id = int(re.search(r"#/doc/(\d+)", page.url).group(1))
    section(page, "Lire")
    page.wait_for_url(re.compile(r"/read/1$"))

    # circled with "Image": what it is for, and a caption
    page.click(".reader-tools button.chip:has-text('Image')")
    sheet = page.locator(".reader-overlay")
    b = sheet.bounding_box()
    page.mouse.move(b["x"] + 40, b["y"] + 60)
    page.mouse.down()
    page.mouse.move(b["x"] + b["width"] / 2, b["y"] + b["height"] / 3, steps=5)
    page.mouse.up()
    form = page.locator(".figure-new")
    expect(form.locator("button[aria-pressed='true']")).to_have_text("Illustrer le texte")
    expect(page.locator("#figure-caption")).to_be_focused()
    page.keyboard.press("Enter")  # no caption: asked for one
    expect(form).to_be_visible()
    page.fill("#figure-caption", "Circuit de piste main gauche")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/reader-image.png")
    form.locator("button:has-text('Enregistrer avec cette légende')").click()
    card = page.locator(".panel.figure")
    expect(card).to_contain_text("validée")
    expect(form).to_have_count(0)
    expect(sheet.locator(".prep-zone.describe")).to_have_count(1)
    chunks = lambda: page.evaluate(f"async () => (await (await fetch('/api/documents/{doc_id}/chunks')).json()).map((c) => c.text).join(' ')")  # noqa: E731
    expect_eventually = lambda want: until(  # noqa: E731
        page, f"async () => (await (await fetch('/api/documents/{doc_id}/chunks')).json()).some((c) => c.text.includes({want!r}))")
    expect_eventually("[Illustration] Circuit de piste main gauche")

    # learnt from, after all: its description gives cards of its own
    card.locator("button:has-text('Apprendre l')").click()
    expect(card.locator("button[aria-pressed='true']")).to_have_text("Apprendre l'image")
    expect_eventually("[Figure] Circuit de piste main gauche")
    assert "[Illustration]" not in chunks()

    # the caption corrected
    card.locator("textarea").fill("Circuit de piste main droite")
    card.locator("button:has-text('Enregistrer la correction')").click()
    expect_eventually("[Figure] Circuit de piste main droite")
    assert page.errors == []


def test_a_scanned_part_read_and_checked_in_the_reader(page, live, tmp_path):
    import pymupdf

    from tests.test_reading import image

    login(page)
    doc = pymupdf.open()
    for i in range(4):
        p = doc.new_page(width=595, height=842)
        p.insert_image(p.rect, stream=image(f"scan {i}"))
    doc.save(tmp_path / "scan.pdf")
    page.set_input_files("#file-input", str(tmp_path / "scan.pdf"))
    page.wait_for_url(re.compile(r"#/doc/\d+"))
    doc_id = int(re.search(r"#/doc/(\d+)", page.url).group(1))
    page.goto(page.url.split("#")[0] + f"#/doc/{doc_id}/read/1")
    todo = page.locator(".reader-todo")
    expect(todo).to_contain_text("4 pages sans texte dans cette partie", timeout=30000)
    step = page.locator(".doc-head .next-step")
    expect(step.locator("button.primary")).to_have_text("Lire les pages")  # to the reader, at the first page without text

    # the whole part read at once, from the reader
    todo.locator("#reader-read-part").click()
    expect(todo).to_contain_text("4 pages en lecture")
    worker_answers(live, raw({"blocks": [{"type": "heading", "level": 1, "text": "Titre lu"},
                                         {"type": "paragraph", "level": 0, "text": f"Le texte lu {XSS}"}]}))
    expect(todo).to_contain_text("4 textes à vérifier", timeout=15000)
    expect(step).to_contain_text("4 textes lus par le modèle à vérifier")  # the head follows
    expect(step.locator("button.primary")).to_have_text("Vérifier")

    # checked beside the image: corrected, validated, and on to the next page to check
    text = page.locator(".reader-read textarea")
    expect(text).to_have_value(f"# Titre lu\n\nLe texte lu {XSS}")
    expect(page.locator(".reader-read .tag").first).to_have_text("à vérifier")
    if shots := os.environ.get("UI_SHOTS"):
        page.screenshot(path=f"{shots}/reader-check.png")
    text.fill("# Titre lu\n\nLe texte corrigé")
    page.keyboard.press("ArrowRight")  # typing: the page does not turn
    expect(page.locator("#reader-page")).to_have_value("1")
    page.click("#reader-validate")
    expect(page.locator("#reader-page")).to_have_value("2")
    expect(todo).to_contain_text("3 textes à vérifier")
    page.click("#reader-validate")
    page.click("#reader-validate")
    expect(page.locator("#reader-page")).to_have_value("4")
    expect(page.locator("#reader-validate")).to_have_text("Valider ce texte")  # the last one
    page.click("#reader-validate")
    expect(todo).to_have_count(0)
    expect(page.locator(".reader-read .tag").first).to_have_text("validé")

    # going back: the correction is there; the document's text has it
    page.fill("#reader-page", "1")
    page.keyboard.press("Enter")
    expect(page.locator(".reader-read textarea")).to_have_value("# Titre lu\n\nLe texte corrigé")
    until(page, f"async () => (await (await fetch('/api/documents/{doc_id}/chunks')).json()).some((c) => c.text.includes('Le texte corrigé'))")
    assert page.errors == []

