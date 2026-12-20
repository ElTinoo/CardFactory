---
title: Web UI (PWA)
tags: [server, web, ui]
sources: [server/web/]
updated: 2026-12-20
---

# Web UI (PWA)

Plain HTML, CSS and ES modules in `server/web/`, **no framework and no build step**. Served by the app; strings in French.

## Files
| File | Role |
|---|---|
| `index.html` | shell: header with nav (`#/`, `#/status`), `#banner`, `#main`; loads `static/app.js` as a module |
| `login.html` + `static/login.js` | password form → `POST /api/auth/login` → `/` |
| `static/api.js` | JSON client: `api(method, path, body)`, `get`, `post`, `patch`, `del`, `upload(file, onProgress)` (XHR, for progress) |
| `static/masks.js` | `maskEditor`: the masks over a figure ([Figures with hidden labels](occlusion.md)) |
| `static/cardpop.js` | `cardPop`: the cards behind a passage ([Cards on the page](placement.md)) |
| `static/viewer.js` | `pageViewer`: a page full screen ("Agrandir" on each page of the Document view; the dialog itself scrolls), the others with ‹ › or the arrow keys, sizes "Page entière", "Largeur" (1440 px JPEG), "Zoom ×2" (2400 px; + and −); a modal `<dialog>`, Escape closes |
| `static/ui.js` | DOM helpers: `el(tag, attrs, ...children)`, `clear`, `cardView(draft)` (with `figureImage` under the answer when the card has a figure; `figureControls` in `app.js`: "Ajouter / Changer / Retirer le schéma", a picker of the document's described figures, those of the card's pages first, in the review and the cards of the document view; a thumbnail on the mini cards), `clozeNodes`, `badge`, `STATUS_LABELS`, `ago`, `toast` |
| `static/app.js` | router, status pills and views |
| `static/fonts/` | Inter and Space Grotesk (woff2, Latin subset) and their OFL licenses |
| `static/app.css` | styles (light and dark) |
| `sw.js` | service worker |
| `manifest.webmanifest`, `static/icon*` | installable PWA |

## API client (`api.js`)
Same-origin requests with the session cookie, prefix `/api`. A network error marks the app **offline**
(`offline.value`, listeners) and throws `ApiError(0, "Serveur injoignable")`. 401 → redirect to `/login`.
Other errors → `ApiError(status, detail)`.

## Look
Direction "fiches" (design mockups, 2026-11-30): everything is a card (`.fiche`) with a colored band telling the stage
(`stage-running` blue, `stage-review` amber, `stage-ready` violet, `stage-anki` green, `stage-error` red). Titles in
Space Grotesk, text in Inter, both **served by the app** (`static/fonts/`, SIL OFL licenses alongside): no third-party
request, and the CSP needs nothing more. Colors are CSS variables on `:root`, redefined for `prefers-color-scheme:
dark` (automatic dark theme). No inline `style` attribute (the CSP forbids them): classes only; runtime values go
through the CSSOM (`element.style.width`), which the CSP allows.

## Router and views (`app.js`)
Hash routing; `route()` clears the polling timer and the keyboard handler of the previous view.

| Hash | View | Does |
|---|---|---|
| `#/` | `documentsView` | grid of document cards (`docCard`): stage, title, pages, parts and cards (no chunks nor file name), the **progress of its parts** (`progressBar`: a bar in segments, à préparer / prêtes à générer / en génération / à relire / relues / dans Anki, from `progress` of `GET /api/documents`, and how many are out of the plan) or, for a document of one part, a big number (cards to review, percentage generated, cards to send, cards in Anki), and **one** action for the stage (Générer les cartes, Choisir quoi générer, Relire, Envoyer vers Anki); upload button and drop anywhere on the page; the version and revision at the bottom (`GET /api/overview`); polls while something runs (not while a card is moved). The cards can be put in any order (`sortable`): see below |
| `#/doc/<id>[/<section>]` | `documentView` | the head (`docHead`): the stage, the name editable in place ("Renommer"), pages, cards and deck, the progress of the parts (`progressBar`), and **the next step** (`nextStep`): one sentence and one button, the most useful first (cards to review "Relire N cartes", texts read to check, pages to read, parts ready "Choisir les parties", "Générer les cartes", an update, cards to send or download, parts to prepare), with "Reprendre la lecture p. N", the readings that failed and the `.apkg` file as links. Then **four tabs** (`TABS`): Lire (the reader), Parties, Cartes, Réglages; Réglages has its own chips (`SETTINGS`): Préparation, Génération, Texte découpé, Avancé. The sections: `cards` (filter chips, mini cards, selection and bulk bar), `generation` (profile choice and "Lancer la génération", or per-chunk progress), `text` (chunks), `advanced` (pages excluded or without text, purge, re-chunking, deletion), and `prepare` (below), whose table of contents takes the side column (empty, hidden, elsewhere); without a section in the address, the parts when there are several, else `prepare` until cards exist, then `cards` |
| `#/doc/<id>/prepare` | `prepareSection` | also the [pages read by the model](reading.md): panel of pages to read and to validate (a scanned document, without any text, gets a note, its stage is "Texte à lire" and its pages are not shown as excluded; past 10 pages, "Lire N pages des M restantes" reads the first N pages still without text, and reading them all asks first), text editor next to the image, tool "Décrire un schéma" and the figures under the page; polled every 3 s while readings run, only changed pages are redrawn; "Préparer le texte" (next step), already there, goes back to the top of the section (`toPreparation`); **large format** ("Agrandir" on a page, or "Grand format" in the tools; `body.prep-wide`, kept in `localStorage`): the head and the tabs hidden, the pages across the screen (up to 1800 px, images at 1440 px), the text read beside them, the same tools, to read a document and mark it at first sight; the router drops it outside the preparation; a **zoom** (− / slider / +, 50 to 300 %, the value resets to 100 %; `--prep-zoom` on the body, kept in `localStorage`) widens the pages, which scroll sideways past their column, and loads sharper images (1440 or 2400 px) when the screen needs them |
| `#/review/<id>` | `reviewView` | review of **one document**, one card at a time |
| `#/profiles`, `#/profiles/<id|new>` | `profilesView`, `profileEditor` | [profiles](profiles.md#editing-in-the-ui): list, create, modify, duplicate, delete |
| `#/lab[/trials|/sets|/drafts]`, `#/lab/trials/<id>`, `#/lab/sets/<new|id>`, `#/lab/drafts/<id>` | `labView`, `trialView`, `testSetEditor`, `testSetView`, `profileEditor(null, draftId)` | the [Laboratory](laboratory.md) |
| `#/settings[/<section>]` | `settingsView` | the [settings page](settings.md) |

**Status pills** (header, every page): Worker and Anki, colored dot (`ok`, `waiting`, `down`, `busy` pulsing; orange
while the model loads), refreshed every 20 s, every 4 s while the worker works, jobs wait or the view polls, and on each
view from `GET /api/overview`. While a job runs, the Worker pill says "chargement du modèle" or "au travail", and its panel
what it works on (page, document, for how long), with a small bar (the first launch of the queue) and the time left of the
whole queue. Clicking one opens a panel: worker state and GPU reason, jobs, the **queue** (each launch in the worker's
order: "Cartes de « … »", "Lecture de « … »", "Essai « … »"…, its bar, "3 / 12 tâches", the time left, rounded:
"environ 15 min", by 5 min past 20 min; "Estimation du temps après quelques tâches mesurées." until then, and "Arrêter" after a confirmation that says what
becomes of the work; the panel and the queue scroll, and keep their scroll when redrawn), Anki state
and "Synchroniser maintenant", logout. It replaces the former status page (`#/status` opens the panel). The banner
still shows what needs attention (jobs waiting for an absent worker, Anki sync error).

While a document generates, only the progress (`#generation-panel` and the head) refreshes (`refreshGenerating`); the page
is rebuilt once when the generation ends.

### The deck (`deckEditor`, generation form)
The generation form proposes the profile's deck, editable; the document's card then shows it with "Changer".
Suggestions (`deckNames`) are the collection's decks and those of the other documents.

### Preparation (`prepareSection`)
The pages as images (`loading="lazy"`), with an overlay drawn from `GET /layout`: lines removed by the extraction in
red, headings in blue, the user's zones dashed (red exclude, green keep only, violet restore) with a × to remove them;
pages out are greyed and hatched, with their reason. Tools: Consulter, Exclure une zone, Ne garder que, Réintégrer une
zone, Parties (a click puts a cut at the next line; each part shows a bar with Renommer and ×, to merge it with the
previous one; `partMarkers`) (draw with mouse or finger: `touch-action: none` only while a drawing tool is on), page toggle (exclude, force
in, undo the rule), "Ne garder que les pages a à b". With "Ne garder que", the rest of the page is hatched
as in the reader (`keepVeil`); on a page read by the model, or without text, a rule would do nothing: the zone is sent at once
(`POST /zones {kind: keep}`) and read by the model. The other changes stay local until "Enregistrer et redécouper"
(`PUT /preparation`), then the view follows the re-chunking. Read-only while cards are generated (with strict parts, only the pages of the parts being generated) and once the PDF is purged. Once cards exist, `changesPanel` (Génération) says what an update will do, then does it
([Changing the text after the generation](changes.md)). Overlay positions are set in %
through the CSSOM.

Readings that failed (`failureNote`, `failures`): a page, figure or label search whose reading failed says so above it,
with the number of attempts, what the error likely means (lease expired, engine error, answer cut by the length limit,
answer not in the expected form) and, folded, the last answer of the model (as text). The reading panel lists them all,
in page order ("N lectures en échec : voir où et pourquoi"): a click scrolls to the page or the figure and flashes it
(`goToFailure`; a page of another part opens that part's preparation), and "Relire les N pages en échec" reads the
pages again. The documents list and the part cards count them, with a link that opens the list (`failuresOpen`; a part
card also scrolls to its first failure, `prepScroll`).

### The reader (`readerSection`)
`#/doc/<id>/read[/<page>]`, the section "Lire": the document a page at a time, at the width of the column (JPEG, 1440
pixels; the next page loaded ahead). ← → (and Page Up/Down, Space, Shift+Space), the buttons, a slider, the page field,
and on a phone a swipe when no tool draws turn the page; the address follows (`history.replaceState`, no new view) and
the page is saved (`PUT /reader`, at most every 600 ms): the documents list offers "Reprendre la lecture p. N". The bar
(sticky) shows the part of the page (`layout.parts`), "hors plan", and "Seulement ce que j'entoure" (`marked_only`, on
the rule where the part starts, made if none). One tool: "Entourer" Garder / Important / Image / Aucun (by default, Garder in a
part where only the circled counts, Important elsewhere; Aucun on a touch screen). A zone drawn on a page with its own
text is a rule (`keep` / `important`); on a page read by the model, or without text, it is a zone of its own
(`POST /zones {kind}`), read by the model, shown under the page with its state, the text to validate (Garder) or whether it
is found in the page's text (Important). Once a zone is kept on the page, the rest is hatched (`veil`, a CSS mask with a
hole per zone kept and per image circled, which is still used; lighter than a page excluded, to go on reading). **Image** (any page): a form under the page (`newFigurePanel`) asks what it is
for (`purposeChips`: "Illustrer le texte" by default, "Apprendre l'image") and a caption ("Enregistrer avec cette
légende", Enter) or the model's description ("Faire décrire par le modèle"); each figure of the page then has its panel
(`figureCard`): its purpose (changed at once), its description to validate or correct, "Retirer". The preparation's
figure panels have the same choice. "Nouvelle partie ici" (a cut at the top of the page, named), "Exclure la page". **A scanned document is read and
checked here** (0.10.0): the bar says how many pages of the part have no text, "Les lire (N)" reads them all (`POST
/reading {pages}`; past 10 pages, the time it takes is asked first), then how many texts are left to check, with "Aller à la
page N" (`toCheck`). The text read by the model is beside the image on a wide screen, under it otherwise
(`pageTextPanel`): corrected, then "Valider et page suivante à vérifier →" (`PUT /pages/{n}/text`), "Enregistrer la
correction" once validated, "Relire avec le modèle"; what is typed survives the redraws, and a redraw waits while the
text has the focus; the arrow keys do not turn the page while typing. The head's next step follows the readings
(`refreshFiche` when their counts change): "Lire les pages" and "Vérifier" open the reader at the first page without
text, or to check; so does the action of a part to prepare in the Parties view.
The rules are saved by themselves 1.5 s after the last change, when the page is turned and when the view is left; the
layout is read again a moment later (the parts as cut again). A page of a part being generated is read only. On the
last page of a part, "Générer cette partie" (`generateForm`, with the part's fresh state). The preparation shows these
zones too (`interestPanel`, a passage kept validated with `textEditor`), and the lines `unmarked`.

### Navigation and late answers
Each navigation has a number (`routeSeq`, `here()`): a view still loading from before, such as a refresh of a document
being generated answered after another document was opened, draws nothing (`documentsView`, `documentView`,
`refreshGenerating`, `refreshParts`, the Laboratory), and a refresh scheduled by `poll` does not run on another page.

### Moving a document (`sortable`)
On the home page, a card is moved with the mouse past 6 px (a click stays a click, and the click ending a move opens
nothing), with a long press (400 ms) on a touch screen (a touch that moves sooner scrolls the page), or with Alt + arrows
on a focused card. While it moves, the card is `position: fixed` under the pointer (`.dragging`), a dashed placeholder
(`.doc-placeholder`) takes the place where it will land, and the other cards slide there (`slide`, FLIP animations, none
with `prefers-reduced-motion`). The place is read from the layout (`offsetLeft/Top` in the grid), not from the cards
being animated. Near the top or bottom of the window the page scrolls. Escape cancels. On release, the whole order is
saved (`PUT /api/documents/order`). The documents view does not rebuild the page during a move (`docDrag`). The parts
cards are not movable: their order is the document's.

### Parts view (`partsSection`)
**How the document is cut** (`partsSource`, above the timeline): a new document is one part; a box offers "Depuis les
grands titres" (`PUT /preparation` with `auto_parts: true`), "Écrire le plan" (`planForm`) and "Couper sur la frise"
(the timeline, its "Couper" pressed). Once cut, a line says how ("Les grands titres du document créent des parties",
with "Ne plus couper aux grands titres"; or "Parties découpées à la main", with "Couper aussi aux grands titres"); a
confirmation when the document has cards. The next step of a single-part document of 4 pages or more links to it
("Découper en parties").

`#/doc/<id>/parts`, the tab Parties, the landing view of a document of two parts or more. A **table of contents**, a line
per part (`partLine`): a checkbox, its number, its name (to its cards, or to the reader at its first page), its pages and
cards, what is left to read or check, its state with the colour of its step (`PART_STATE`, `PHASE_OF`;
[Parts](parts.md#the-state-of-a-part--partsoverview)), **one** plain button for its state (Générer, Mettre à jour,
Relire N, Préparer, Vérifier, Relancer, Envoyer), and a menu "⋯" (Lire, Préparer, Voir les cartes, Régénérer, Mettre hors
plan / dans le plan). Chips filter the lines (Toutes, À faire, À relire, Terminées); the parts out of the plan are folded
in a group under the list. **Chosen parts** (checkboxes, or "Choisir les N prêtes") get one bar at the bottom: Générer
(`generateManyForm`: one profile, and the deck the first time, for all of them), Mettre hors plan, Mettre dans le plan
(`setPartsFlag`: one `PUT /preparation` for all), Annuler; the choice survives the view being drawn again (`partsChosen`).
**The timeline** (`timeline`, above the list). An **overview** of the whole document: a segment per part (the colour of
its step, hatched out of the plan; one starting inside a page starts half a page in), and a **frame** where the strip
below is; a click or a drag on it moves the strip there. The **strip**: every page small (160 px images, loaded as they
scroll into view), grouped by part under its name and pages (a page shared by two parts shows in the first one); a
group and the part's line are highlighted together. A page opens the reader there; a part's name goes to its line (it
flashes), Shift + click chooses it. "✂ Couper": a click on a page asks a name and starts a part at its top (`cutAt`).
Between two groups, a **border** (a slider for the keyboard: arrows, Page Up/Down, Enter, Escape) is dragged onto
another page, between the start of the part before and the end of its own (the strip scrolls near its edges); the pages
that would change part are outlined and the new ranges written under the strip; a confirmation when either part has
cards. `moveStart`: the user's cut is moved; a heading's part gets a rule `cut: false` at its heading and a cut at the
top of the page, with its name and flags. The parts being generated keep their borders; a purged document's timeline
only shows.

**A part unfolded** (the arrow of its line, `partPages`; kept open while the view is drawn again): its pages larger (320 px
images), 24 at a time ("Voir les N pages suivantes"), each with its number and its state (exclue, à lire, en lecture,
lue, lue à vérifier, lecture en échec); a page opens the reader; "✂" starts a new part from that page.

The page images of these views (`GET …/pages/{n}/image?w=160|320&f=jpg`) are rendered three at a time at most
(`render.RENDERING`), and cached on disk like the others.

"Générer", "Mettre à jour" and "Régénérer" of one part open a form under its line (`generateForm`): the profile, and the
deck the first time; how many cards will be deleted and which stay. "Séparer les parties" shows on a document without
strict parts. The sub-deck checkbox (`PATCH {subdecks}`) is under the list. While a part is generated, the view follows
it (`refreshGenerating` → `refreshParts`, not while a form is open).

**Plan des parties** (`planForm`, also in the preparation's Parties tool): a line per subject, "Pages a à b, name", filled
with the current parts, or pasted as a list (`parsePlan`: `15-17 Météo`, `18 à 21 : Navigation`, `22 Immatriculation`).
`planRules` checks the ranges (in the document, not overlapping) and writes the cuts: one at the top of each range's
first page (`y` 10 on a page read by the model), one `aside` at the top of each gap ("Hors plan, p. a–b"), the page-0 rule
for the first part, and `auto_parts: false`; a confirmation says how many subjects and gaps, and that cards not reviewed
of the passages that move will be generated again. A part out of the plan shows "Hors plan", "Générer" (`generateForm`)
and, in its menu, "Mettre dans le plan"; a part without cards "Mettre hors plan" (`setPartsFlag`, on the rule where the
part starts, made if it has none). In the preparation, the part markers and the table of contents say "hors plan"
and toggle it; the Parties tool has "Les grands titres créent des parties" (`auto_parts`).

A document of one part keeps the panel above its cards (`partsPanel`): "Relire" and "Régénérer". A select filters the list
of cards by part.

### Table of contents of the preparation (`drawToc`)
Like Word's navigation pane, in the side column (sticky; in the large format it is all the column shows; folded by
default on a narrow screen): the parts (numbered, with their first page; merged ones struck through, new ones "à
enregistrer") and, under each, the headings of levels 1 to 3 found by the extraction. A click scrolls to the line
(`goTo`, under the sticky tools); a heading of a page not shown (another part's preparation) opens that part, at that
place (`prepScroll`). The entry of the place being read is highlighted (`markCurrent`, on scroll; the clicked entry stays
highlighted until the user scrolls by himself: `tocPinned`). A part folds (▾/▸), is renamed (✎) or merged with the one
before (×); "+" on a heading starts a part there, named after it (`addCut`). It is drawn again with every rule changed
(`refreshBar`). The markers on the pages and the table of contents share `partOps`.

### Adding a part
- In the preparation: the Parties tool (a click just above a line; at the top of a page without a kept line), "+" in the
  table of contents, or "Couper toutes les N pages". With the tool on, a hint says how (`partsHint`).
- In the Parties view: "+ Ajouter une partie" (`addPartForm`): a part from the top of page N with a name (the layout's
  rules plus a cut, `PUT /preparation`), or "Placer dans la préparation", which opens it with the Parties tool on
  (`prepTool`).

### Preparation of one part
`#/doc/<id>/prepare/part/<no>`: only the pages of the part (`layout.parts`), with "← previous · partie i / n · next →" and
a link to the whole document; "Lire les pages" and "Tout valider" (`?first=&last=`) stay in the part. The pages of a part
being generated (`layout.busy_pages`, with the page on each side) are read-only (`lockedAt`): no rule, zone, cut or text
change there, the rest of the document is open; a panel names the part. "Couper toutes les N pages" (outside a part) puts
a cut at the top of every N-th page, read or not, named "Pages a–b" (the first part too). A click with the Parties tool
on a page without a kept line cuts at its top (`y` 0).

### Chunk text (`highlight`)
Shows the learner's highlights (`<mark>` tags, underlined) and the card's quote (yellow background), as text nodes only.

### Similar cards (`similarBox`)
The closest cards are shown under the card during the review and in the list, which gets a "Doublons possibles" filter
when there are some (`maybeDuplicate`: not for a rejected card, nor for a reviewed one only close to rejected ones).

### Review view
- Header: back button, document title, "Relecture · carte N sur M", progress bar.
- The card: note type, importance, the fields (Cloze deletions highlighted, list lines kept), the source excerpt in
  a collapsible block (open when `excerpt_found` is false, with a warning) and the full chunk with the excerpt marked.
- Decide with the round buttons (Rejeter, Modifier, Garder), the keyboard (`G`/`→`, `M`, `R`/`←`, `U` undo), or a
  **swipe** (pointer events; ≥ 110 px right keeps, left rejects; shorter, the card comes back; labels fade in while
  dragging). "Annuler la dernière décision" stays available.
- A `busy` flag ignores further input while a decision is saved. A refused edit keeps its form open.
- Keyboard hints are hidden on touch screens (`pointer: coarse`).

### The journal
`journalPanel(docId)`: under the head of a document, folded ("Voir le journal des tâches", kept open from one tab to the
next), and for every document at `#/journal`, from the worker's panel. It asks `GET /journal` every 2.5 s while tasks wait
or run, else every 6 s, until it leaves the page; it is not redrawn when nothing changed (a selection stays), and follows
the end of the list unless the user went up. Above the list, what the worker is on, or why nothing starts (`workerState`,
and the models the worker does not have).
- **Simple**: one line per event (`simpleLines`). **"Détaillé"** (kept in `localStorage`): one line per request, with its
  place `[12/40]`, the start of the passage and the result; unfolded, its measures, events and the model's last answer
  (as text).
- "Problèmes seulement"; "Copier" (as text, without the documents' text unless "Inclure les extraits").

## Safety rules
- **Card text is never parsed as HTML**: `el()` and the helpers set `textContent` only. No `innerHTML` with data.
- No inline script or style: the CSP (`script-src 'self'`) would block it. Event handlers are attached in JS.

## Service worker (`sw.js`)
Cache `cardfactory-shell-v2` with the shell (`/`, CSS, JS, icon, fonts). **Network first**, cache as a fallback offline;
`/api/*` and non-GET requests are never cached; redirected responses (expired session) are not stored.
Bump the cache name when the shell's file list changes.

## Tests
`tests/test_ui.py` drives Chromium with Playwright against a real server and a fake worker; any JavaScript error
fails the test. See [Testing](../testing.md).
