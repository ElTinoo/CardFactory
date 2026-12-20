# Changelog

All notable changes are documented here. Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

## [0.11.0] — 2026-12-20

A journal of the tasks, to see what the model does and where a problem is. **Upgrading from 0.10.2**: back up, set
`CARDFACTORY_IMAGE_TAG=0.11.0` in `.env` and rebuild (`docs/deployment.md`, "Updates"). The database is migrated at the
first start (schema v28: a new table, nothing else changes); going back needs the backup. The workers of 0.9.0 to 0.10.2
keep working.

### Added
- **A journal of the tasks**: "Voir le journal des tâches" in a document, or from the worker's panel for every document.
  It shows live what each task does: attempts, time, tokens, why an answer was refused, and why nothing starts (worker
  away, GPU busy, model missing). "Détaillé" has a line per request, with its place in the launch and the start of the
  passage, and the model's last answer when it failed. "Problèmes seulement", and "Copier" to share it, without the text
  of your documents unless you ask. Kept 30 days.

### Changed
- **Preparation**: with "Ne garder que", the rest of the page is hatched, as in the reader.

### Fixed
- **"Ne garder que" on a scanned page**: the zone drawn in the preparation had no effect. The model now reads the passage,
  which you check, as with "Garder" in the reader. A zone drawn there before has to be removed and drawn again.

## [0.10.2] — 2026-12-19

The reader shows what "Garder" leaves out. **Upgrading from 0.10.1**: set `CARDFACTORY_IMAGE_TAG=0.10.2` in `.env` and
rebuild (`docs/deployment.md`, "Updates"). The database does not change (schema v27). The workers of 0.9.0 to 0.10.1
keep working.

### Changed
- **Reader**: once a zone is circled with "Garder", the rest of the page is hatched, like a page excluded, to show that it
  gives no card. The images circled stay clear: they are still used.

## [0.10.1] — 2026-12-19

Pages the model could not read. **Upgrading from 0.10.0**: set `CARDFACTORY_IMAGE_TAG=0.10.1` in `.env` and rebuild
(`docs/deployment.md`, "Updates"). The database does not change (schema v27). The workers of 0.9.0 and 0.10.0 keep
working.

### Fixed
- **Pages with a table that the model could not read**: on a table with merged cells, it could write empty cells without
  end, at each of the three attempts. An attempt after a failure no longer asks exactly the same thing: it
  reads a table as rows of cells, in a limited number. Read the failed pages again to benefit from it.

## [0.10.0] — 2026-12-18

A simpler document page, a timeline of the parts, images on the cards, and a scanned document read and checked in the
reader. **Upgrading from 0.9.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.10.0` in `.env` and rebuild
(`docs/deployment.md`, "Updates"). The database is migrated at the first start (schema v27: the figures already
described stay "learn the image"); going back needs the backup. The worker of 0.9.0 keeps working. A document uploaded
from now on is one part until you cut it; the documents already there keep their parts.

### Added
- **An image on the cards, circled while reading**: the reader's tool "Image" circles a figure, a photo or a diagram,
  and asks what it is for: **illustrate the text** (the image goes with the cards made from the text around it, and
  gives none of its own) or **learn the image** (its description gives cards of its own too). Its description is a
  caption you type, instantly, or the vision model's, which you check. The image goes under the answer. The same
  choice in the preparation, for every figure. Database schema v27 (`page_zones.purpose`).
- **A scanned document is read and checked in the reader**: "Les lire" has the model read every page of the part
  without text, and the text read is shown beside the page, to correct and validate ("Valider et page suivante à
  vérifier"). The next step and the parts to prepare lead there; the preparation is now only to fine-tune.

### Changed
- **Cutting a document in parts is your choice**: a new document is one part, its headings no longer cut it on their
  own. The Parties view offers to cut it at its headings, by a plan of pages, or by hand on the timeline, and the
  headings' cutting can be stopped. The documents uploaded before keep their parts.
- **The parts as a table of contents**: a line per part (its name, pages, state and one action, the rest in a menu)
  instead of a grid of cards with a big button each. Tick several parts to generate them, or put them out of the plan,
  at once ("Choisir les N prêtes"); filters (À faire, À relire, Terminées); the parts out of the plan are folded below.
- **A timeline of the parts**, above their list: an overview of the whole document (a segment per part, the gaps out
  of the plan) and, below it, every page small, grouped by part. Drag a border between two parts onto another page to
  move where a part starts (the arrows and Enter work too); "Couper" then a page starts a new part there; a page opens
  the reader.
- **A part unfolds** (the arrow of its line) to show its pages larger, with what is left to read or check on each one,
  and "✂" to start a new part from a page.
- **A document's page, simpler**: a head with its progress part by part and **one next step** (one sentence, one button),
  then four tabs: Lire, Parties, Cartes, Réglages (Préparation, Génération, Texte découpé, Avancé). The side column is
  gone, except for the preparation's table of contents.
- **The documents list**: each document shows a bar of its parts (à préparer, prêtes, à relire, relues, dans Anki, hors
  plan); no more chunks nor file names.

## [0.9.0] — 2026-12-17

The plan of the parts by pages, a reader to circle what matters, and the readings that failed explained. **Upgrading
from 0.8.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.9.0` in `.env` and rebuild (`docs/deployment.md`, "Updates"). The
database is migrated at the first start (schema v26: the existing zones stay figures); going back needs the backup.
The worker of 0.8.0 keeps working.

### Added
- **See why a reading by the model failed**: the preparation lists the pages and figures whose reading failed, a click
  leads to each one, which shows the error, the number of attempts, what it likely means, and the last answer of the
  model; "Relire les N pages en échec" tries again. The document's card and its part cards count them and lead there.
- **The plan of the parts**: when you already know the subjects and their pages ("15-17 Convention de Chicago,
  18-21 Navigabilité"), write them, or paste them as a list, in "Plan des parties" (Parties view, or the preparation's
  Parties tool). Each subject becomes a part from the top of its first page; the headings no longer start parts (a
  checkbox turns them back on). The pages outside your ranges are kept in parts **out of the plan**: "Générer tout"
  and the updates leave them alone, "Générer quand même" generates one, and any part can be put in or out of the plan.
- **A reader** (section "Lire"): the document a page at a time, large; turn the pages with the arrows (or a swipe on a
  phone) and circle what matters as you read. "Garder": only what you circle counts on the page; "Important": everything
  stays, and the cards cover the circled passage first. On a scanned page, the model reads only the zone you circled.
  "Seulement ce que j'entoure" makes it the rule of a whole part. "Nouvelle partie ici", "Exclure la page", and at the
  end of a part "Générer cette partie". The changes are saved by themselves, and the documents list offers to go on
  reading where you stopped (on any device).

## [0.8.0] — 2026-12-12

A table of contents in the preparation, parts added from the Parties view, and the documents in your order. **Upgrading
from 0.7.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.8.0` in `.env` and rebuild (`docs/deployment.md`, "Updates"). The
database is migrated at the first start (schema v25); going back needs the backup. The worker of 0.7.0 keeps working.

### Added
- **Put your documents in the order you want**: on the home page, drag a document's card with the mouse (it follows the
  pointer, a placeholder shows where it lands, the others move aside), with a long press on a phone, or with Alt +
  arrows. The order is saved on the server (migration v25: the documents keep their current order; a new one comes
  first).
- **A table of contents in the preparation**, like Word's navigation pane: the parts and the headings under them; a
  click goes there (in another part's preparation too), the place being read is highlighted, a part folds, is renamed
  or merged, and "+" starts a new part at a heading.
- **Add a part from the Parties view** ("+ Ajouter une partie": from the top of a page, with a name, or placed exactly in
  the preparation); the Parties tool now says how to place one.

### Fixed
- Opening a document while another one was being generated or chunked could show that other document: its refresh,
  answered late, drew over the page. A view started before a navigation no longer draws anything.

## [0.7.0] — 2026-12-12

A big document is prepared, generated and reviewed part by part. **Upgrading from 0.6.0**: back up, set
`CARDFACTORY_IMAGE_TAG=0.7.0` in `.env` and rebuild (`docs/deployment.md`, "Updates"). The database is migrated at the
first start (schema v24); going back needs the backup. The documents without any card are chunked again once, at the
first start (a few seconds each). The worker of 0.6.0 keeps working.

### Added
- **Independent parts**: a document of several parts opens on a "Parties" view, a fiche per part with its state and its
  next step (prepare, generate, review, send). A part is generated while another one is prepared: only the pages of the
  part being generated, and the page next to it on each side, are locked. Each part can be prepared on its own, with the
  way to the parts before and after it, and generated with its own button; the first generation chooses the profile and
  the deck of the document.
- **Cut a big document before reading it**: "Couper toutes les N pages" in the preparation, and a cut on a page not read
  yet (a scan) makes a part, empty until its pages are read.
- The documents list shows the number of parts and how many are in Anki.

### Changed
- No chunk crosses the border of a part any more, for the documents uploaded from now on and those without cards. A
  document with cards keeps its chunks until "Séparer les parties" in its Parties view: the passages across two parts are
  cut, their cards not reviewed are generated again at the part's update, the reviewed cards stay.
- Merging or cutting parts after the generation keeps the reviewed cards: only the passages whose text changed are
  generated again.

## [0.6.0] — 2026-12-10

A figure described after the cards is proposed to them. **Upgrading from 0.5.3**: back up, set
`CARDFACTORY_IMAGE_TAG=0.6.0` in `.env` and rebuild (`docs/deployment.md`, "Updates"). The database is migrated at the
first start (schema v23); going back needs the backup. The worker of 0.5.3 keeps working.

### Added
- **A figure described after the cards is proposed to them**: when you validate a figure on a page that already has
  cards, the model reads its description and those cards, and proposes it to the ones it illustrates. The review shows
  "Schéma proposé": add it under the answer, or ignore it. Generating the passage again stays possible
  ("Texte modifié : mettre à jour").

## [0.5.3] — 2026-12-09

Importing a large document needs much less memory. **Upgrading from 0.5.2**: set `CARDFACTORY_IMAGE_TAG=0.5.3` in
`.env` and rebuild; no database change, the worker of 0.5.2 keeps working.

### Fixed
- Importing a `.cardfactory` file no longer reads its PDF into memory, nor copies the received file once more: a
  356-page manual (95 MB) now imports in a 160 MB container, where it needed more than 200 MB. The file may be at most
  the PDF limit (`MAX_UPLOAD_MB`) plus 65 MB, instead of twice that limit plus 64 MB; its data and layout at most 32 MB
  each. An export that would be too large to import is refused.

## [0.5.2] — 2026-12-06

One worker for several servers. **Upgrading from 0.5.1**: set `CARDFACTORY_IMAGE_TAG=0.5.2` in `.env` and rebuild; no
database change. Update the worker to serve more than one server.

### Added
- **One worker, several servers**: `CARDFACTORY_URL_2` and `WORKER_TOKEN_2` (up to `_9`) in `worker.env`. Work is asked
  of the servers in that order: the next one gets the GPU when those before have nothing to do; a job under way always
  finishes. The others show the worker "en attente : au travail pour un autre serveur" meanwhile, and one server out of
  reach does not stop the others.

## [0.5.1] — 2026-12-06

**Upgrading from 0.5.0**: set `CARDFACTORY_IMAGE_TAG=0.5.1` in `.env` and rebuild. No database change; the worker of
0.5.0 keeps working.

### Changed
- During a generation, the pages without a validated text can still be read; their texts are checked once it is over.
- Duplicating a profile copies its lessons; a Laboratory draft comes with its profile's lessons, or without them to compare.

## [0.5.0] — 2026-12-06

Reviewing in context: the cards on the page they come from, a text that can still change after the generation, parts,
and lessons the model learns from your corrections. Also figures on cards, a large-format preparation, the queue with
its time left, and export and import of a document or a profile.

**Upgrading from 0.4.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.5.0` in `.env` and rebuild (`docs/deployment.md`,
"Updates"). The worker of 0.4.0 keeps working; update it too for "chargement du modèle" and a worker that never looks
absent during a long job. The database is migrated at the first start (schema v22); going back needs the backup.

### Added
- **The cards on the page they come from**: "Cartes" has a "Document" view, where each passage that gave cards is coloured by their state;
  hover it, or tap it, to see them, keep them, edit them or reject them. A passage without colour gave no card.
- **The text can change after the generation**: exclude a zone, correct a page or change the chunk size of a document that
  already has cards. Unchanged chunks keep theirs; only the others are generated, when you decide. Cards already reviewed are
  never deleted; those not reviewed yet of the old text are, after a confirmation giving their number.
- **Parts**: a document is divided into parts, from its main headings; in the preparation, "Parties" cuts a part where
  you click, merges two parts or renames one. Each part can be reviewed on its own, and generated again, with another
  profile if you like: its cards already reviewed stay, the other parts do not move. Each part can also be a sub-deck in Anki
  (`Deck::Part`); cards already sent or exported stay where they are.
- **Lessons**: when you edit or reject a card, you can make it a lesson for its profile ("Apprendre de cette
  correction", or why it was rejected, in one tap). Nothing is learned without your choice. The next generations with
  that profile see its 10 most recent lessons. The profile editor lists them (switch off, delete), and the Laboratory
  compares a profile with and without them.
- **Figures on cards**: when a passage has figures you described, the model says which one shows what a card
  teaches; it appears under the answer, in the review and the card list. You can remove it, change it, or add one
  of the document's described figures to any card. In Anki, the image is under the answer, sent by the media sync or
  in the `.apkg` file.
- **The preparation in large format**: "Agrandir" on a page (or "Grand format") spreads the pages across the screen with
  the same tools, to read a document and mark what to keep at first sight; a zoom (−, slider, +) from 50 to
  300 %. In the Document view, "Agrandir" shows a page full screen, the other pages with the arrows, three sizes (whole page, width, zoom ×2).
- **Export and import**: a document as a `.cardfactory` file with everything done on it (PDF, preparation, texts read,
  figures, chunks, cards), dropped on the documents page to import it, here or elsewhere; with or without its link to
  Anki. A profile as a YAML file with its lessons.
- The worker's pill shows a bar and the time left; its panel lists the queue (each document or trial, in the worker's
  order, with its progress and time left, and a button to stop it). A document is now generated as a block, both
  passes, before the next one.
- The Worker indicator follows the work: "chargement du modèle", then "au travail", with the page or document and for how
  long; it no longer looks absent during a long job (the worker signals every 5 s while it waits for the engine).
- The home page shows the version, and the commit the image was built from.

### Changed
- A scanned PDF is no longer shown as "ready" with every page excluded: its stage is "Texte à lire", a note explains
  that the vision model must read its pages, and a few pages can be read first to judge the result ("Lire N pages des M
  restantes").
- Database schema v22 (migrated at the first start; going back needs the backup).

## [0.4.0] — 2026-12-03

Cards from diagrams: hide the labels of a figure and recall each one from its position. **Also fixes cards that could never
reach Anki after the deletion of a document: upgrading from any earlier version is recommended.**

**Upgrading from 0.3.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.4.0` in `.env` and rebuild (`docs/deployment.md`,
"Updates"). The worker of 0.3.0 keeps working: only its version number changes. The database is migrated at the first start;
going back needs the backup.

### Added
- **Hidden labels on a figure (Image Occlusion)**: in the preparation, "Cacher les étiquettes" and a frame around a diagram;
  the model proposes a mask over each label, you correct them, and each mask gives one card. Works on photos without text
  and on documents already generated. By the sync, the collection needs its "Image Occlusion" note type (Anki 23.10 or
  later), and the app then also syncs the collection's images and sounds; the `.apkg` files carry their own type and images.

### Changed
- In the preparation, only the tools stay visible while scrolling: the rest of the toolbar no longer hides the page.

### Fixed
- After importing a `.apkg` file, a collection holds both "Basic" (or "Basique") and "CardFactory Basic": the generation was
  refused ("plusieurs types de note dérivent de…"). The collection's own types are now preferred.
- A note type renamed in Anki kept its old name in the app until the next restart.
- After the deletion of a document whose cards were in Anki, the cards of the next document could take their identifiers:
  they were then reported as already present and never added (or, with a `.apkg`, replaced the old ones).

## [0.3.0] — 2026-12-03

Better cards from what matters to you: highlighted passages count more, possible duplicates are flagged, and you choose
the Anki deck. New colours and a clearer settings page.

**Upgrading from 0.2.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.3.0` in `.env`, rebuild, and reinstall the worker
(`docs/deployment.md`, "Updates"). To have duplicates flagged, run `ollama pull qwen3-embedding:4b` on the GPU machine; if
its `worker.env` sets `LEASE_KINDS`, add `embed`. The database is migrated at the first start; going back needs the backup.

### Added
- **Highlighted passages count more**: words highlighted or underlined in the PDF, or with a marker on a page read by the
  model, are never dropped by the selection and are rated important. The rest of the page is selected as before. Chunk a
  document again to take its highlights into account.
- **Possible duplicates flagged during the review**: a card close to another one, of any document (rejected ones included)
  or of the Anki collection, shows it, and the cards list has a filter. Nothing is dropped automatically. Needs
  `ollama pull qwen3-embedding:4b` on the GPU machine and the worker of this version; without them, nothing changes.
- **Choice of the Anki deck per document**: at the start of the generation (the profile's deck is proposed, with the
  existing decks as suggestions), then from the document page, for the cards not in Anki yet. A profile's deck can
  contain `{document}`, e.g. `Courses::{document}`, for one sub-deck per document.

### Changed
- New colours: neutral paper, black ink, and a highlighter yellow for the main actions and the hidden words of a cloze.
- The settings page has a menu of sections, each split in subsections, instead of one long list.

### Fixed
- **The same fact written twice, as a question and as a cloze**: the model now writes a single list of cards, choosing the
  type card by card, and a cloze repeating the answer of a question on the same fact is dropped.
- A `source_excerpt: …` the model sometimes added at the end of a card's answer is removed.
- A sentence longer than a chunk could put the text before it out of order.
- Sending cards to a filtered deck is refused: Anki silently put them in "Default".

## [0.2.0] — 2026-12-02

Usable by others: scans, photos and figures, a new interface with settings, profiles and a laboratory, NVIDIA cards,
and `.apkg` files for those who do not want a sync server.

**Upgrading from 0.1.0**: back up, set `CARDFACTORY_IMAGE_TAG=0.2.0` in `.env`, rebuild, and reinstall the worker
(`docs/deployment.md`, "Updates"). The database is migrated at the first start; going back needs the backup.

### Fixed
- **Anki: the app trusted a collection it had created itself.** With an empty sync server and an empty Anki profile,
  Anki sees nothing to sync; the app then generated cards for its own default note types (English "Basic") instead
  of the user's ("Basique"), and could not insert them. The copy is now trusted only once downloaded from a server
  holding cards; the first sync forces that download, and a collection without cards is refused with a clear message.
- **Anki: renamed or localized note types.** A card generated for "Basic" goes into the collection's unique note type
  of the same stock kind ("Basique"), its fields mapped in order; cards added to the copy but never pushed are re-sent.
- **Generation progress** is shown per chunk (progress bar, pass in progress, what waits and why: worker absent, GPU
  busy), and only that panel refreshes: the cards list and its selection no longer jump every 4 seconds.
- **False "excerpt not found" warnings**: a quote with cuts ("A […] B") is now checked, and highlighted, piece by piece.
- A name given to a document survives a new chunking; the document page stays on the section opened while chunking.
- The profile proposed by default is no longer the domain example (`exemple-dcs-en`), which gave no card on other subjects.
- `deploy/backup.sh` works without the sync server; `hash-password` prints its line already quoted for `.env`.
- **Worker**: no more 30 s pause between jobs when the GPU still looks busy from the previous answer.

### Added
- README with screenshots and a quick start on one machine; the development guide moved to `docs/development.md`.
- **`.apkg` export**: the kept cards of a document as a file to import into Anki, and generation without any sync
  server (Basic and Cloze). Importing again adds no duplicate, and the latest edit wins, here or in Anki.
- **Scanned pages and photos**: JPEG and PNG images can be uploaded (several together make one document); pages are
  read by the vision model on request, page by page or all those without text, into Markdown shown next to the image,
  corrected and validated by the user before it joins the document.
- **Figures**: draw a rectangle around a diagram, a chart or a photo during the preparation; the vision model
  describes it, and the description, checked and validated by the user, is added to the page's text.
- **Laboratory**: named test sets (random draw or manual pick), profile drafts (prompt version included), trials of
  one variant or two compared blind, rating card by card with preferences, scores when the blind is lifted, and
  adoption of a draft. Trial cards never reach documents or Anki.
- **Base prompt in Markdown files** (`prompts/<version>/`), editable and versioned; a profile can choose its version.
- **Profiles in the UI**: create, modify (also those from YAML files, which then become personal and are no longer
  reloaded from their file), duplicate and delete profiles, with an editor for every setting and the examples.
- When deleting a document, an option also deletes from Anki the cards sent from it (found by their GUIDs).
- A document can be deleted after its cards were generated (its cards and jobs go with it; notes already in Anki stay).
- **Document preparation**: the pages shown as images with what the extraction removed (headers, footers, page
  numbers, tables of contents) and the headings it found; exclude or force in pages, draw zones to exclude, to keep
  only or to restore, keep a page range; the document is re-chunked with these rules (until cards exist).
- Documents can be renamed (the displayed name; the PDF file name is kept).
- **New interface** ("fiches"): documents as cards with their stage and one main action, a document page with
  steps and sections (cards, generation, text, advanced), review document by document with swipe gestures on phones,
  worker and Anki status pills instead of the status page, automatic dark theme, fonts served by the app.
- **Settings page** (Paramètres): worker and GPU, generation, documents, job queue and sessions settings can be changed
  from the UI and apply at once; the environment gives the defaults; secrets, paths and the Anki account stay in
  `.env` (shown read-only). Worker settings reach the worker with each heartbeat; its own `worker.env` wins.
- **NVIDIA GPU check** (`nvidia-smi`) with the same rules as AMD, and `GPU_CHECK=auto` (default) to use whichever
  tool is installed. The worker reports why the GPU is busy ("GPU utilisé par : steam"), shown in the UI.

- Continuous integration (GitHub Actions): server tests on Python 3.12 and 3.14, including the real Anki sync
  server and the browser UI; worker tests; dependency lock check (`deploy/check_lock.py`); the test suite inside the
  image and a read-only, non-root smoke test of the runtime image.

## [0.1.0] — 2026-11-30

First version: the full cycle for a single user.

- PDF upload, extraction in an isolated child process, structure-aware chunking (headers, footers and tables of contents removed).
- Job queue with leases, attempts and late-result handling; a standard-library worker relaying requests to Ollama, with an AMD GPU check.
- Card generation in one or two passes (facts with reasoning, then cards), JSON schema built from the real note types,
  per-card validation, source excerpt check; generation profiles in YAML; blind comparison tools.
- Review PWA: card-by-card review with keyboard shortcuts, editing with validation, bulk actions; strict CSP.
- Anki bridge: the app's own copy of the collection, sync with a self-hosted `anki.syncserver`, download-only full syncs,
  deterministic GUIDs, insertion with lists as HTML, localized stock note types recognized.
- Container image (app and sync server), Compose stack, hot backup with integrity checks, `selfcheck`, PDF purge after 30 days.
