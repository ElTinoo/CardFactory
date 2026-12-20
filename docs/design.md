# CardFactory — Design

A self-hosted tool that turns documents (PDF first, then photos, DOCX…) into Anki cards with a **local**
LLM, with a human review step before anything enters Anki.

Section numbers are referenced from the code (`docs/design.md §7`); keep them stable.

---

## 1. Principles

1. **Local first**: no content ever leaves for a cloud service.
2. **The server prepares, the GPU box computes**: everything that does not need a GPU runs on the always-on server.
3. **Minimal worker**: the worker on the GPU machine relays complete LLM requests. It knows nothing about Anki, prompts or note types.
4. **A human validates**: no card enters Anki without review.
5. **Simple**: SQLite, one FastAPI process, no Redis, Celery or microservices.
6. **Generic**: anything specific to one installation (host names, paths, UIDs) is configuration, not code.

## 2. Machines

| Machine | Role |
|---|---|
| **Server** (always on, modest: the stack uses ~120 MB of RAM) | web app, PDF extraction, job queue, Anki bridge, Anki sync server |
| **GPU machine** (e.g. a desktop with a 24 GB GPU) | the LLM engine (Ollama on `127.0.0.1:11434`) and the worker. **It may be switched on only now and then**: jobs wait in the queue. |

The two machines can be on different networks: the worker only makes outgoing HTTPS calls to the server
(polling), so the GPU machine needs no open port. A VPN or a reverse proxy restricted to trusted networks
is recommended in front of the server.

The same machine can play both roles (development setup, or a server with a GPU).

## 3. Architecture

```
Phone / PC ──HTTPS──▶ reverse proxy ──▶ server
                                        ├─ service `app`  (FastAPI + PWA + pymupdf + anki library)
                                        └─ service `sync` (python -m anki.syncserver)
                                               ▲
                 GPU machine: worker ──HTTPS polling┘   (no inbound port)
                              │
                              └─▶ Ollama 127.0.0.1:11434
```

### One image, two services
The `anki` Python library contains the sync server. We build **one image**, with a pinned `anki` version,
and run it twice: `app` and `sync`. The app's collection and the sync server therefore always share the same version.

### Document life cycle
```
uploaded → extracted → (image reading if needed) → chunked → generated → [checked] → in review → validated → in Anki → synced
```
Each stage is a status in the database. Processing can resume from any stage.

## 4. LLM

Developed and evaluated with `qwen3.8:latest` (Ollama):
- 27.3 B parameters, **Q4_K_M**, about 17 GB;
- capabilities: completion, **vision** (CLIP projector), tools, thinking;
- native context of 262 144 tokens. Hybrid attention (gated DeltaNet + full attention), hence a much lighter context cache than a classic 27B;
- on a 24 GB card, about 7 GB of VRAM remain for the context if nothing else uses the card.

Consequences:
- **One model** for reading images (OCR, diagrams) and for generation: no model switching.
- **Always set the context size explicitly** (`num_ctx` of the neutral request, `options.num_ctx` for Ollama): Ollama's default is far smaller than what the model supports. Start around 32k, then measure VRAM.
- Embeddings (similar cards, §7): `qwen3-embedding:4b`, optional.
- Model defaults: temperature 1, top_k 20, top_p 0.95. They are **overridden per stage** (see §7).

## 5. Database (SQLite)

```
documents      id, filename, sha256 UNIQUE, pages, status, profile_id, deck,
               created_at, purge_after, purged_at, title, title_custom, size_bytes, error, chunk_target_tokens, position
document_pages document_id, page_no, char_count, image_count, needs_ocr,
               excluded (toc | blank)
page_texts     document_id, page_no, text, validated, edited, model, prompt_version, updated_at
page_zones     id, document_id, page_no, x0, y0, x1, y1, text, validated, edited, model, prompt_version, updated_at
chunks         id, document_id, idx, page_start, page_end, heading_path, text
sessions       token_hash, created_at, last_seen, expires_at, user_agent
jobs           id, kind (generate | ocr | embed), model, payload_json,
               status (pending | leased | done | failed), lease_until, attempts,
               result_json, error, created_at, finished_at, chunk_id, context_json,
               document_id, page_no, zone_id (ocr jobs)
card_drafts    id, chunk_id, job_id, note_type, fields_json, original_fields_json, tags, source_excerpt,
               importance, status (to_review | accepted | edited | rejected),
               anki_guid, anki_state (none | added_local | synced), reviewed_at, excerpt_found, exported_at, text_hash
embeddings     text_hash, model, vector
anki_notes     note_id, guid, mod, deck, text, text_hash   (cache of the user's notes)
profiles       id, name, deck, allowed_note_types, prompt_template, examples_json, settings_json
worker_status  worker_id, last_seen, version, gpu_free, models_json
app_meta       key, value   (instance_id)
```
`user_id` will come later; it is not created now.

Implementation choices:
- home-made SQL migrations (`server/app/db/migrations/NNNN_*.sql`), each in a transaction and recorded in `schema_version`, applied at startup. A released migration is never modified;
- `STRICT` tables, foreign keys on, dates in **Unix seconds (UTC, integers)**, JSON columns checked with `json_valid()`;
- job, draft and `anki_state` statuses constrained by `CHECK`. The document status is not: its vocabulary lives in the code while the life cycle evolves;
- journal mode `WAL` by default, configurable (`APP_DB_JOURNAL_MODE=DELETE`): WAL relies on a `-shm` file shared through `mmap`, which network and some virtualized filesystems (virtiofs without DAX, NFS) do not guarantee. `python -m app.cli selfcheck` tests both modes on the real filesystem.

## 6. Worker API

Base: `https://<server>/api/worker/`. Every call carries `Authorization: Bearer <WORKER_TOKEN>`.
The token is mandatory: behind a VPN or a NAT, every client may arrive from the same IP address, so IP filtering is not enough.

| Call | Role |
|---|---|
| `POST /heartbeat` | version, GPU state, available models (`ollama list`) |
| `POST /lease?max=N&kinds=generate,ocr` | leases up to N jobs, grouped by model; returns the complete LLM request |
| `POST /jobs/{id}/result` | raw LLM response |
| `POST /jobs/{id}/fail` | error; the server decides whether to retry |

Queue rules:
- **no expiry while a job waits**: it may stay queued for days;
- the lease expires (about 10 min, configurable) only once the job is leased; the job then goes back to the queue;
- 3 attempts at most, then the job becomes `failed`, visible in the UI;
- a late result for a job that is already finished is ignored;
- the UI shows "waiting for the worker, last seen N h ago".

Implementation details (`server/app/queue.py`):
- an attempt is counted **when leasing**; an expired lease therefore counts as an attempt;
- expired leases are re-queued during a lease call (no background task);
- a leased batch contains a single model: the one of the oldest eligible job;
- a result arriving after its lease expired, while the job waits again, is **accepted** (first result wins); only a `done` or `failed` job ignores results;
- `fail` accepts `retryable: false` for a definitive failure (an invalid request, for instance);
- a job holds a **neutral request** (`server/app/llm/request.py`: messages, output schema, `num_ctx`, temperature, thinking…), validated on creation: `num_ctx` is always mandatory, a schema is mandatory for `generate` and `ocr`;
- the request is **translated at lease time** for the worker's engine (`WORKER_ENGINE`, `ollama` in v0.1); the worker receives `{method, path, body}` and relays it as is;
- without a configured `WORKER_TOKEN`, the worker API answers 503.

**Journal** (`server/app/journal.py`): what happened to each job, attempt by attempt, shown to the user to find where a problem is. It is made by the server, which already sees everything: the worker stays minimal, and its own log cannot say why an answer was refused. It holds measures and reasons, never a document's text, and is kept 30 days. Showing the answer word by word as it is written was left out: it would need streaming through the worker, and says no more about a failure.

### The worker
- A Python script run as a **systemd user service**, started at login.
- Loop: heartbeat → GPU check → lease → engine call → result → 30 s pause if there was nothing to do.
- **GPU check (AMD `rocm-smi`, NVIDIA `nvidia-smi`, chosen by `GPU_CHECK=auto|amd|nvidia|off`)**: no GPU process other than Ollama, and enough free VRAM. VRAM already held by Ollama does not count as "busy".
  - `--showpids` lists only compute (ROCm) processes: a game or the desktop does not show up. Hence two more criteria: available VRAM (total − used + held by Ollama) ≥ `MIN_FREE_VRAM_MB`, and GPU use ≤ `MAX_GPU_USE` %.
  - Ollama 0.33 runs the model in a `llama-server` child process: a GPU process counts as Ollama if it, or one of its ancestors, is called `ollama`. Ollama's VRAM is read from `rocm-smi` (19.0 GB measured, against 17.3 GB reported by `/api/ps`).
  - With several cards (e.g. a discrete GPU and an integrated one), the checked card is the one with the most VRAM, or `GPU_CARD`.
  - Tool unreadable → the card is considered busy. `GPU_CHECK=off` disables the check. NVIDIA uses `nvidia-smi --query-gpu` / `--query-compute-apps` with the same three rules.
  - The worker reports the vendor, the card and why it is busy with each heartbeat (migration 0008), shown in the UI.
- **One worker, several servers** (2026-12-06): `CARDFACTORY_URL_2`… in `worker.env`, served by priority: the next server gets the GPU only when those before have nothing to do; a job under way finishes first. The servers do not know of each other; only the first one's settings apply.
- **Worker settings from the server**: the GPU check type, card, thresholds and poll interval can be set on the settings page; the heartbeat answer carries them, and the worker applies those its own `worker.env` does not pin (the machine's owner has the last word).
- `LEASE_MAX=1` by default: the GPU is checked before each job. Larger batches would need a `release` call (give a job back without counting an attempt).
- The worker uses only the Python standard library and relays only inference endpoints (`/api/chat`, `/api/generate`, `/api/embed`).
- **Engine adapters on the server** (`server/app/llm/`): **Ollama in v0.1**, OpenAI-compatible next (llama.cpp, vLLM…), where the context is set when the engine starts and the schema goes through `response_format`.
- **End-to-end test** (`server/tests/e2e/`, `pytest -m e2e`): real server, real worker, real Ollama; nominal scenario and recovery after the worker dies mid-generation. First measurements (qwen3.8 on an RX 7900 XTX, `num_ctx` 8192): 557 tokens in 16 s, 3 640 tokens in 64 s, i.e. about 35 to 55 output tokens/s.
- **`direct` mode (planned)**: a server thread plays the worker (`lease` → HTTP call to `LLM_BASE_URL` → `complete`/`fail`), on the same queue. No GPU check in this mode.

## 7. Generation pipeline

1. **Extraction** (server): pymupdf, one PDF at a time. Pages without a text layer → `ocr` job (vision, on the GPU machine). docling only if needed, with a strict limit, or moved to the worker.
2. **Chunking** along the document's structure (headings, sections). Each chunk is preceded by a reminder: document title, heading path, current section. The model's large context allows wide chunks.

**Upload and chunking** (`server/app/pipeline/pdf.py`, `extractor.py`):
- **Upload**: `POST /api/documents`, size limited (`MAX_UPLOAD_MB`), `%PDF-` signature checked, duplicate refused by `sha256` (409). The file is stored as `FILES_DIR/<sha256>.pdf`, the original name only in the database.
- **Background extraction**: a server thread processes documents one by one, each in a **child process** (`app.pipeline.extract_child`). A malformed PDF that crashes MuPDF only kills that process. Memory (`EXTRACT_MAX_MEMORY_MB`, address space, 0 = no limit) and duration (`EXTRACT_TIMEOUT`) are bounded. Measured: a 98-page PDF needs about 100 MB of address space. Statuses: `uploaded` → `extracting` → `chunked` or `error`. At startup, an interrupted extraction is restarted.
- **Chunking rules** (home-made, testable page by page):
  1. the body text style is the one carrying the most characters;
  2. short lines repeated on at least 40 % of the pages are removed: identical anywhere (a copyright in the margin), or differing only by digits ("Page 3 of 10") only in the top and bottom margins and if not larger than the body text, to keep headings like "Part 1", "Part 2";
  3. table-of-contents pages are skipped (keyword, lines ending with a page number, or lone numbers);
  4. headings are short lines larger than the body text (×1.15), or numbered and bold; never a table row or a link. The level comes from the numbering (`4.2.1` → 3), otherwise from a slide title repeated at the top of the page (level 1, for PowerPoint exports), otherwise from the size; 3 levels at most;
  5. paragraphs are rebuilt from the vertical gap (many PDFs put each line in its own block); cells of a table row are joined with "|"; a lone "1." or bullet is attached to the next line;
  6. sections are grouped into chunks of about `CHUNK_TARGET_TOKENS` (1 500 by default, at 4 characters per token), without splitting a paragraph or mixing two level-1 sections; a section too long is split between two sentences; a tiny chunk is merged with its neighbour. Each document can have its own target (`POST /api/documents/{id}/reextract`).
- **Preparation** (2026-11-30): right after chunking, the user sees each page as an image with the extraction's decisions drawn over it, and corrects them with rules that win over the automatic ones (pages out or in, zones excluded, kept only or restored, drawn as rectangles). The document is re-chunked with them; they can change until cards exist, and since 2026-12-03 afterwards too: a chunk whose text is unchanged keeps its cards, the others wait for the user to generate them, and only then are the cards not reviewed of the old text deleted, their number confirmed. Reviewed cards are never deleted (`docs/technical/server/changes.md`).
- **Parts** (2026-12-06): a document is divided into parts, one per level-1 heading, which the user corrects in the preparation (cut anywhere, merge, rename), since headings are not always detected well. Only the user's cuts are strict borders of the chunks, so that a document without any is chunked as before and keeps its cards. Each part can be reviewed and generated again on its own, and, if the user ticks it, be a sub-deck in Anki (`Deck::Part`; cards already in Anki never move) (`docs/technical/server/extraction.md`).
- **Independent parts** (0.7.0, 2026-12-11): a big document (a 356-page manual) is prepared, generated and reviewed **part by part**, a part being prepared while another is generated. This needs every part to be a strict border of the chunks (`Rules.strict_parts`): otherwise a change in one part could move a chunk of its neighbour while it is being generated. The chunking itself does not change; only the parts kept by it become strict (tiny parts merged away stay merged, so slide decks keep usable chunks). New documents get it at upload; those without cards get it at the migration (0024) and are chunked again; those with cards keep their chunks until the user chooses "Séparer les parties" (the passages across two parts are cut, their cards not reviewed generated again at the part's update, the reviewed ones stay). While a part is generated, its pages are locked, with one page of margin on each side (a cut or a heading on the page next to it moves its border); the rest of the document stays open. A cut can be put on a page not read yet: the part exists, empty, so that a scan is cut before it is read ("Couper toutes les N pages"). The Anki sending and the `.apkg` stay per document: they take the kept cards, whatever their part (`docs/technical/server/parts.md`).
- **The plan of the parts** (0.9.0, 2026-12-17): the user often knows the subjects of a manual and their pages ("15–17
- **Cutting in parts, the user's choice** (0.10.0, 2026-12-17): the level-1 headings of a new document start no part on their own (`Rules.auto_parts` false at upload): a long document often has headings that are not the chapters the user wants (a table of contents, numbered sub-headings), and its parts are cut once and kept. A new document is one part; the Parties view offers to cut it at its headings, by a plan of pages, or by hand on the timeline. The documents of before keep their parts (`auto_parts` left out means true).
  the Chicago Convention, 18–21 airworthiness"). They write that plan; it becomes cuts at the top of the pages, the level-1
  headings stop starting parts (`Rules.auto_parts`), and the pages outside the ranges are kept, in parts **out of the plan**
  (`Cut.aside`): chunked like the others, but generated only on request, so nothing is lost and no card is made of what
  the user does not study.
- **The reader and the zones of interest** (0.9.0, 2026-12-17): the tool is also where the user **reads** the
  document and circles what matters, page by page (a section "Lire"). Two meanings, chosen per zone: "Garder" (only what
  is circled counts on the page; for a whole part, "Seulement ce que j'entoure": a page with nothing circled gives
  nothing) and "Important" (everything stays, the circled passage is covered first: it becomes a highlighted passage,
  `app/highlights.py`). The manuals that matter are scanned: their text, read by the model, has no coordinates, so a zone
  on such a page is read by the model itself. A passage kept is then the page's text (the page need not be read whole:
  the GPU reads only what the user wants); an important passage is found again in the page's validated text, letter by
  letter, rather than asking the model to read the page again with the zone drawn on it (which would replace the user's
  corrections). Where the reading stopped is kept on the server, to go on from another device.
- `document_pages` keeps, per page, the number of characters and images, and flags `needs_ocr` pages with images but no text.
- **Reading pages** (2026-12-02): photos (JPEG, PNG) sent together become one PDF, a page each. On request, never automatically (each page takes the GPU about 25 s), an `ocr` job has the vision model transcribe a page into typed blocks (heading, paragraph, list, table, figure), kept as Markdown. The user corrects it next to the image and **validates** it; only then does it replace the page's own text at the next chunking: a misread number would give a wrong card that looks faithful. The job stores a reference to the page, the image is rendered when the worker leases it. Measured on real scans: 1600 pixels wide, no thinking, temperature 0. See `docs/technical/server/reading.md`.
- **Figures** (2026-12-02): the user draws a zone around a diagram; the model describes it, with the page's text as context (without it, a carrier became "an aircraft"). Once validated, the description is **added** to the page's text as a `[Figure]` paragraph, replacing nothing. Measured on real diagrams: labels and values are right, but links between boxes (arrows of an organization chart) can be wrong, hence the validation.
- **Figures with hidden labels** (Image Occlusion, 2026-12-03): the user draws the zone, the model proposes one mask per label, the user corrects and validates; that validation is the review. The figures have their own table, independent of the chunks, so that a photo without text can give cards. Measured with `qwen3.8`: on drawn figures, every label is found and entirely covered, from the PDF's text or on a photo; on three real diagrams, every label is found (6 to 19 s each), but in a dense block of text a mask left a character visible. Asking to locate "every text label" without insisting on completeness once returned nothing.
- **Known limits**: on a two-column slide, the file order interleaves the columns (the content stays in the same chunk, the heading path may be approximate); a bold, larger numbered list item may pass for a heading; images and diagrams are ignored in v0.1.
- **Calibration**: `python -m app.cli extract file.pdf [--target-tokens N]`; regression checks on real documents live in `eval/local/` with the documents (never versioned: copyright), run with `pytest -c pyproject.toml --rootdir . -m eval ../eval/local`.
3. **Generation** → JSON constrained by a schema built from the real fields of each note type. Two strategies, compared below.
4. **Later**: (c) an optional verification pass.
5. Optimizations:
   - fixed parts (instructions, rules, examples) at the **start** of the prompt, the chunk at the end, to benefit from the prompt cache;
   - jobs grouped by model;
   - thinking on for extraction and verification, off for writing;
   - low temperature (0.2 to 0.4) for extraction and verification.

Card type rules (v0.3): definition or list → Cloze; term ↔ meaning → Basic (and reversed); diagram → Image Occlusion (from a figure drawn by the user, below).

**Generation** (`server/app/pipeline/generation.py`, `server/app/profiles.py`):
- **Profiles** (`profiles/*.yaml`, loaded into the database at startup, `PROFILES_DIR`): deck, language, **`goal`** (who learns and why: the selection criterion), strategy, note types, `source_field` (filled by the app), tags, `min_importance` (3), `max_cards_per_chunk` (25), temperature, instructions and examples. A profile's examples must not come from the evaluated documents.
- **Note types and Anki's language**: in a profile, `Basic` and `Cloze` mean Anki's stock types whatever the collection's language. They are recognized by `originalStockKind` (1 and 5), hence "Basique" and "Texte à trous" in a French Anki. An exact name wins. If several types derive from the same stock type (a customized copy), the app asks for the exact name in the profile. Profile examples (`Front`/`Back`) are mapped in order onto the real fields.
- **Two strategies**, chosen per profile, **both with thinking** (quality matters more than speed):
  - `single`: one pass that selects and writes;
  - `two_pass`: a "facts" pass (thinking, temperature 0.2: self-contained facts with importance, kind and excerpt), then a "cards" pass (no thinking) for facts with importance ≥ `min_importance`, with the passage for context. The "cards" job is created by the "facts" job's hook, in the same transaction.
- **Output schema**: a single list, `{"cards": [{"fact", "note_type", …fields}]}`, where each card is one of the note types (`anyOf`), built from the real fields. Until 2026-12-02 it was one array per note type: to fill the second array, the model went over the facts again and wrote the same fact as both Basic and Cloze, despite the prompt. A Cloze hiding only what the answer of a Basic of the same fact says is also dropped. Measured on the same facts (three documents, Qwen 27B):

| Same facts, 2 runs per chunk | Facts with both a Basic and a Cloze | Cards | Facts without a card |
|---|---|---|---|
| First measure, schema alone (102 facts): two arrays → one list | 7 → 3 | 199 → 187 | 7 → 3 |
| Second measure, schema and rule (106 facts): two arrays → one list | 3 → 0 | 195 → 167 | 10 → 9 |

- **Prompt**: instructions in English (the output language comes from the profile), fixed part first and passage last. It forbids making the same fact as both Basic and Cloze, which the model did without the rule. `PROMPT_VERSION` is stored with each job.
- **Context**: computed `num_ctx` (estimated prompt × 1.1 + max output + 512, multiple of 4 096, between 8 192 and `GENERATION_MAX_CTX`). With thinking, the max output is 8 192 tokens, since the reasoning is part of it.
- **Validation** in the `queue.complete()` transaction (a hook per job kind): an unusable response (invalid JSON, truncated, no expected key) counts as a failed attempt; a faulty card is dropped on its own (empty first field, Cloze without a valid deletion, Cloze syntax in a Basic, field too long, importance out of range or below the threshold, duplicate, a Cloze repeating a Basic of the same fact, beyond the maximum), and the tally goes to `jobs.error`.
- **`excerpt_found`**: is the quoted excerpt in the chunk? Compared after normalization, or found at 85 % in a window of the text; a quote with cuts ("A […] B") needs every piece found. A paraphrase is flagged: it hints at a hallucination and is shown during review.
- **Highlighted passages** (2026-12-03, `server/app/highlights.py`): what the learner highlighted, in the PDF or with a marker on a photographed page, is never dropped by the selection and has an importance of at least 4. It is a weight, not a filter: the rest of the page follows the usual rules, since what is not highlighted can matter too. The prompt asks for it and the server enforces it (a forgotten passage becomes a fact). The second pass also gets the exact words: without them, "46 %" and "24 h 50", highlighted inside longer facts, got no card; with them, the three passages of the test got theirs in three runs out of three.
- **Figures on cards** (2026-12-06, `server/app/figures.py`): only the figures the user described (a page zone) can illustrate a card; a scanned page is one image, so no automatic detection. In the passage they are numbered, and the model says for each card which one shows what it teaches (0 for most). The user keeps, changes or removes it in the review. The image goes under the answer, never the question, added to the answer field by the server (never by the model), with a media file of its own. Tried on a passage with a diagram and a decorative photo: the diagram went to the cards about its geometry only, the photo to none. A figure described **after** the cards (2026-12-10): generating the passage again is one way; otherwise the text model reads its description and the cards of its page, and **proposes** it to those it illustrates; the user adds it or ignores it. Cheap (text only, no thinking), and nothing changes on a card without the user. **What a figure is for** (2026-12-17): the user chooses, for each figure circled (also in the reader, tool "Image"): to **learn** from it (its description is part of the passage and gives cards of its own, as before) or only to **illustrate** the text around it (its description only tells the model which cards it shows; it is left out of the passage the facts are chosen from). Either way the image goes under the answer: the question must make sense without it. The description is the user's caption (instant, enough to illustrate) or the vision model's, checked by the user.
- **Export and import** (2026-12-06, `server/app/transfer.py`): a document travels as one `.cardfactory` file with its PDF and all its state (preparation, texts read, figures, chunks, cards, the jobs that made them), to share it or keep a backup; a profile as YAML with its lessons. Sharing drops the link to Anki; a backup keeps the notes' guids, unless they are already cards on the importing instance. The same PDF imported again is a copy with its own files.
- **The visible queue** (2026-12-06, `server/app/progress.py`): jobs are leased launch by launch (`jobs.batch`), so a document is generated as a block, both passes, before the next one; no reordering by the user. The time left is the median duration of the last jobs of the same kind of work times what remains, shown rounded: the model's thinking varies a lot from one chunk to the next, so it is an order of magnitude, hidden until 3 jobs of that kind are measured.
- **Lessons** (2026-12-06, `server/app/lessons.py`): an edited or rejected card becomes a lesson only if the user chooses it (a checkbox in the edit form, a reason in one tap after a rejection). Lessons belong to a profile (one profile, one use), are copied (they outlive the card), and the profile's 10 most recent active ones go into the fixed part of the system prompt as before/after pairs; the selection of facts sees the rejections only. The wording matters: "follow them for every card" made questions too short to stand alone; "go no further than the learner did, every other rule still holds" kept the learner's form without that excess.
- **Similar cards** (2026-12-02, `server/app/similar.py`): during the review, a card close to another one is flagged, with that card, its document and its state. It is compared with all the cards of the app, rejected ones included (so as not to judge them again), and with the notes of the user's collection, read from the app's copy. **Flagged, never dropped**: on 167 real cards, above 0.92 nearly all pairs were about the same fact, but "within how many degrees … on the hot side" and "… on the cold side" reached 0.98. Vectors are cut to 512 values out of 2560, which found the same pairs. The worker computes them only when it has nothing else to do, and only if it has the model.
- **Statuses**: `chunked` → `generating` → `in_review` once no job of the document is pending. `retry-failed` restarts the chunks whose last job failed.
- **Blind comparison** (`python -m app.cli eval-run`, then `eval-score`): N chunks spread over each PDF of `eval/local/`, both strategies on each, a local HTML page that shows sets A and B without saying which is which. The reviewer rates each card (keep, needs editing, reject) and a preference per chunk. The main criterion is the number of kept cards per chunk. Results never leave the machine.

**First blind comparison (2026-11-28, a domain profile on English flight procedures, 8 chunks, 144 rated cards)**:

| | Single pass | Two passes |
|---|---|---|
| Kept cards per chunk | 5.5 | **6.9** |
| Kept or needs editing, per chunk | 7.0 | **7.9** |
| Preferred chunks (ties: 2) | 2 | **4** |
| Keep / edit / reject | 44 / 12 / 13 | 55 / 8 / 12 |

→ **`two_pass` is the default strategy.** Form rules drawn from the review comments and added to the prompt (version `2026-11-28.2`):
- never name the document or the organization ("In <org>, …", "according to the SOP"); context only when it removes an ambiguity;
- one question per card (split a double question);
- short answers; several items → a dash list, with the expected count in parentheses in the question, e.g. "(3)";
- never the answer on the question side, never a card without an answer (a Q&A card without an answer is dropped by validation);
- keep the text's examples in the answer;
- more cards, but shorter: the cap goes from 15 to 25 cards per chunk;
- stricter selection: no description of context, history or statistics that describes without prescribing.

`eval-run --baseline <run>:two_pass` then compares, blind and on the same chunks, the already rated cards with those of the new prompt version. `eval-score` adds automatic form metrics: preambles, double questions, empty answers, answer length, lists, expected count.

**Second blind comparison (2026-11-28, two passes, prompt `2026-11-28.1` vs `2026-11-28.2`, same 6 chunks, 173 rated cards)**:

| | `.1` (before) | **`.2` (form rules)** |
|---|---|---|
| Kept cards per chunk | 9.3 | **14.3** |
| Preferred chunks (tie: 1) | 0 | **5** |
| Keep / edit / reject | 56 / 6 / 13 (17 % rejected) | 86 / 5 / 7 (7 % rejected) |
| Preamble naming the source | 55 % | 11 % |
| List answers / expected count given | 0 % / 0 % | 14 % / 10 % |

→ **Prompt `2026-11-28.2` is adopted.** A few preambles remain (11 %), and some missing expected counts, harmlessly. Part of the rejections reflect the reviewer's choices, not model errors. List answers have one line per item; Anki displays HTML, so lines are converted at insertion (§8), and the review PWA shows them as lines.

**Laboratory** (2026-12-01): the blind comparison is now in the UI: test sets, profile drafts, base prompt versions as Markdown files (`prompts/<version>/`), A/B trials through the ordinary queue (results kept apart from documents), rating, scores and adoption. See `docs/technical/server/laboratory.md`.

**Card language: a per-profile choice** (`fr`, `en` or `source` = the document's language). Technical terms stay in their original language.

## 7 bis. Access to the UI

- **One password** (v0.1, single user), hashed with `scrypt` (standard library) in `APP_PASSWORD_HASH`, generated by `python -m app.cli hash-password`. Without it, the UI and its API answer 503.
- **Authentication is in the app**, not in the reverse proxy: HTTP Basic would get in the way of the PWA and Android sharing, and the app stays usable without a proxy (multi-user later).
- **Sessions in the database** (`sessions`, only the SHA-256 of the token is stored): expiry after **24 h of inactivity**, extended on use, and **7 days** at most (`SESSION_IDLE_HOURS`, `SESSION_MAX_DAYS`). `python -m app.cli revoke-sessions` logs everybody out.
- `cf_session` cookie: `HttpOnly`, `Secure`, `SameSite=Lax`. Write requests whose `Origin` header does not match the host are refused (403).
- **Deny by default**: a middleware refuses any `/api/*` request without a session, before routing, except login, logout and the worker API (which has its own token).
- **Attempts limited globally** (not per IP: behind a VPN every device may share one address): after 5 failures in 15 min, a 1 min block, then 2, 4… up to 15 min. In-memory counter; open sessions are not affected.
- To revisit: Android sharing (Web Share Target, a POST) may require adjusting `SameSite`. Behind a proxy, uvicorn runs with `--proxy-headers` and `--forwarded-allow-ips`.

## 7 ter. UI and review (PWA)

- **Single page** (`server/web/`), plain HTML, CSS and JavaScript modules, no framework and no build step. Look chosen among three mockup directions (2026-11-30): "fiches" (cards with a colored band per stage), automatic dark theme, fonts served by the app. Navigation through `#` in the URL:
  - `#/`: documents as cards, each with its stage and one main action; upload (button or drop);
  - `#/doc/<id>[/generation|/text|/advanced]`: the document's steps and actions, then its sections (cards, generation, text, advanced);
  - `#/review/<id>`: review of **one document** (no global queue), with swipe gestures on phones;
  - `#/settings`: settings. Worker and Anki state are pills in the header (a panel with details, sync, logout).
- **PWA**: manifest, icons and service worker (`/sw.js`). It caches only the UI, never API responses. Offline, the app says so instead of showing stale data. Installing on a phone requires HTTPS (or `localhost` in development).
- **Card-by-card review**: highlighted Cloze deletions, one line per list item, importance, source excerpt with the "excerpt not found" warning, full chunk text with the excerpt highlighted. Keep, Edit, Reject and Undo actions; keyboard `G`/`→`, `M`, `R`/`←`, `U`. On the document page, a selection allows bulk accept or reject, but there is no "accept all" button.
- **API**: `PATCH /api/drafts/{id}` (`accept`, `reject`, `edit`, `reset`), `POST /api/drafts/bulk`, `GET /api/documents/{id}/review`, `GET /api/overview` ("waiting for the worker, last seen N h ago" banner).
- **An edited card** goes through the same validation rules as generation, and **its original version is kept** (`card_drafts.original_fields_json`, migration 0005): the raw material for "examples drawn from edited reviews" (v0.4). A card already added to Anki can no longer be edited.
- **Document statuses**: `in_review` ⇄ `validated`. It is validated when no card awaits review and no chunk has failed; a failed chunk needs a retry, not a validation.
- **Display safety**: card text comes from the LLM, it is untrusted data. It is always inserted as text, never as HTML. The server sends a strict content policy (`script-src 'self'`, no inline script, `frame-ancestors 'none'`), `X-Content-Type-Options` and `Referrer-Policy`. A UI test checks that a booby-trapped card (`<img onerror>`) is displayed as text without running.
- **UI tests**: Playwright + Chromium (development dependency only), against a real server and a fake worker. They cover login, upload, generation, keyboard review, an edit refused then accepted, bulk actions and the status panel. They fail on any JavaScript error.
- The UI is in French for now; translation is planned (§12).

## 8. Anki bridge and sync

- The app keeps **its own copy** of the collection (`anki` library) and syncs with the `sync` service like one more device.
- **This copy is only a cache**: the reference is the sync server, and validated cards are also in the app's database. If anything goes wrong, delete it and download again.
- Sequence: sync → add validated notes → sync. **A lock** guarantees a single operation on the collection at a time.
- **Deterministic `guid`**, computed from `card_drafts.id`: re-adding carries no risk of duplicates.
- Full sync required → **always download** from the server, never upload. Then re-add the missing `added_local` notes.
- The app **never creates or modifies** a note type of the user's collection. It reads the existing ones.
- **`.apkg` export** (2026-12-02): without a sync server, cards are generated for Basic and Cloze, and the kept cards of a document are downloaded as a file. It always holds **all** of them, since importing again adds no duplicate. It carries two note types of our own, "CardFactory Basic" and "CardFactory Cloze", whose ids are fixed, fields and templates included (otherwise Anki creates "CardFactory Basic+" at the second import). Each note is dated from its review, so the latest edit wins. The app cannot know whether the file was imported: the document is "exported", not `in_anki`, and its PDF is not purged. See `docs/technical/server/anki-package.md`.
- Traceability: a `src::<doc>` tag and a source field when the note type has one.

**Implementation (`server/app/anki_bridge/`)** — `anki` 26.09.4 pinned (pip spells it `26.9.4`), the same version as the `sync` service:
- **`AnkiBridge`**: the copy (`APP_COLLECTION_DIR/collection.anki2`) stays open, and every operation goes through **a lock**. The API answers 409 if an operation is running.
- **Connection**: `ANKI_SYNC_ENDPOINT`, `ANKI_SYNC_USERNAME`, `ANKI_SYNC_PASSWORD` (the same account as `SYNC_USER1`). The session key (`hkey`) stays **in memory only**, with a re-login if it is refused.
- **Sync**: `sync_collection(auth, sync_media=False)`. The `required` field of the response says what **remains** to do after the sync, not what was done:
  - `FULL_SYNC` or `FULL_DOWNLOAD` → **download**, then the `after_full_download` hooks (they re-add the `added_local` notes). This happens notably after a note type change in Anki Desktop, followed by its full upload;
  - `FULL_UPLOAD` (**empty server**) → **refused**, with the message "do a full upload from Anki Desktop first". The app never uploads, not even to fill a new server.
- **Pitfall 1**: Anki sends local changes only if the collection's modification time is **later** than the last sync. An addition made in the same millisecond as a sync (sync → add → sync) was not sent. The bridge therefore waits until the clock has passed the last sync before each operation. A test checks it, and fails if the wait is removed.
- **Pitfall 2**: Anki skips a sync when the app and the server have the **same modification time, to the second**, without even comparing schemas. A local note may then stay unsent while the sync says "nothing to do". A note is therefore marked `synced` only if Anki really sent it (`usn ≥ 0` in the collection), not merely because it is present. The stale state heals at the next change: the sync then sees the schema difference, downloads, and the `added_local` cards are re-added.
- **Pitfall 4 (found in use, 2026-11-30)**: a **fresh local collection and an empty server look "in sync"** to Anki
  (no cards on either side: a normal sync with nothing to do). The app then worked on its own fresh collection, whose
  note types are Anki's defaults in English ("Basic"), and generated cards for a note type that the user's French
  collection names "Basique". Rule since then: **the copy is trusted only once it came from a full download of a
  collection holding at least one card** (a marker file next to it); until then the first sync forces a download,
  and the app offers no note type.
- **Pitfall 3**: `add_note()` **does not refuse** a `guid` that already exists. It creates a duplicate. Duplicate-free re-adding therefore relies on `find_note_by_guid()` (an SQL query, since the `guid:` search does not work), called before each addition.
- **Reading**: decks and note types (id, name, standard or Cloze, fields, sort field), cached after each sync (`GET /api/anki/decks`, `/api/anki/notetypes`). **Image Occlusion presents itself as a Cloze type** (stock kind 6): profiles refuse it, figures use it (§7).
- **When**: at startup (in the background, which downloads the copy the first time), on demand (`POST /api/anki/sync`, `python -m app.cli anki-sync`), and during insertion. No periodic sync. `anki-reset` deletes the copy and downloads it again.
- **Media**: synced only when a figure with hidden labels waits for its image, right after the sync that sent the note. Anki's media sync cannot send one file: it also downloads the collection's media into the app's copy, the first time. Accepted (2026-12-03) since it only concerns those who use figures. A failure is retried at the next sync, and the PDF is not purged before.
- **Guard rail**: a test scans `server/app/` and fails if it finds `upload=True`, a note type modification (`models.add`, `update_dict`, `add_field`…) or `mod_schema`.
- **First deployment**: do a full "Upload" from Anki Desktop to the new sync server first, then let the app download.

**Card insertion (`server/app/anki_export.py`)**:
- **`guid` = `cf-<instance>-<draft id>`**. `<instance>` is a random identifier created once per installation (`app_meta` table, migration 0006), so that two installations writing to the same collection (development and production) never step on each other. A restored database keeps its identifier, hence its `guid`s. A card's id is never given again after the deletion of its document (`documents.next_draft_id`): its note may still be in Anki.
- **Sequence** `POST /api/documents/{id}/send-to-anki`: sync → add the kept or edited cards not yet present → sync, under the bridge's lock and in a single session (`AnkiBridge.between_syncs`). Kept cards can be sent at any time, even before the document's review is finished.
- **No duplicates**: before each addition, the `guid` is looked up in the collection. The `added_local` state is written right after the addition, so a stop between the addition and the second sync is harmless.
- **States**: `none` → `added_local` → `synced`. After each successful sync, the `added_local` notes that Anki has sent become `synced` (`after_sync` hook). If the second sync fails, the next one catches up.
- **After a full download**: missing `added_local` cards are re-added and sent right away. Missing `synced` cards are **not**: the user deleted them in Anki, and the app does not resurrect them.
- **Deleting a document's notes from Anki**: only when the user ticks the option while deleting the document; the notes are found by their GUIDs and removed between two syncs. It is the only deletion the app ever makes in the collection.
- **Note type renamed or localized**: a card generated for "Basic" goes into the collection's unique note type of the same stock kind ("Basique"), its fields mapped in order (Front → Recto). Kept cards added to the copy but never pushed are re-added by the next send.
- **Fields as HTML**: text is escaped, `- …` lines become `<ul><li>`, other line breaks `<br>`, and Cloze syntax stays intact. Tags come from the draft. The document's deck is created if missing (a deck is not a note type): the profile proposes it, possibly with `{document}`, and the user can change it at the generation or later. Cards already in Anki are never moved. A card whose note type or field has disappeared from the collection is set aside with an error, and the others go.
- **Document**: `validated` → **`in_anki`** when all its kept cards are `synced`, with `purge_after` = +30 days. Reconsidering a rejected card sends it back to review, then to `in_anki`.

## 9. Data and backups

All persistent data lives under one directory (`CARDFACTORY_DATA`, `./data` by default), through configurable paths.
Nothing important goes into Docker volumes.

| Data | Path in the containers | Backup |
|---|---|---|
| App database | `/data/app/app.db` | SQLite backup API (`app.cli backup`) |
| `SYNC_BASE` | `/data/sync/` | SQLite backup of each collection; media copied as is |
| Original files | `/data/files/` | filesystem snapshots only (purged 30 days after insertion) |
| App's copy of the collection | `/data/app/collection/` | none (rebuilt by downloading) |

**Backups** go to `/data/backups/` and are made by the image itself (`docker compose --profile backup run --rm backup` → `python -m app.cli backup`): SQLite backup API, integrity check of each copy, `MANIFEST.json` (size, SHA-256), 7 kept. **The `sync` service is stopped during the backup**, for a few seconds: `anki.syncserver` keeps its collections exclusively locked, and nobody else can read them while it runs. With `sync` running, the backup fails within 10 s with a clear message instead of hanging. `deploy/backup.sh` stops `sync`, always restarts it, and sends optional monitoring pings (start, success or `/fail`, e.g. Healthchecks.io) without printing the URL. Examples of systemd units are in `deploy/systemd/`.

If the data directory sits on a filesystem with snapshots (ZFS, btrfs), schedule the backup before the snapshot: the snapshot then holds a consistent dump.

Retention: original PDFs are deleted 30 days after their cards reach Anki (`purge_after`, hourly maintenance thread, `purged_at`); chunks and drafts are kept.

### Restore
See `docs/restore.md`. In short:
1. Restore `app.db` and `SYNC_BASE` from a backup.
2. Do not restore the app's copy of the collection: it is downloaded again at startup.
3. Clients: full sync → **"Upload" from Anki Desktop**, the most up to date, then "Download" on the other devices.
4. The app re-adds validated cards when asked; the deterministic `guid` prevents duplicates.

## 10. Deployment

- **One image** (`server/Dockerfile`): `python:3.13-slim-trixie` pinned by digest, exact versions in `deploy/requirements.lock` (produced by `deploy/lock.sh` in the same image), label `org.opencontainers.image.version`, image variables `ANKI_VERSION` (Anki's format, `26.09.4`) and `PYMUPDF_VERSION` for inventory tools. The whole test suite runs in the image (`test` stage of the Dockerfile).
- **Containers**: configurable user (`APP_UID:APP_GID`, the owner of the data directory), `no-new-privileges`, `read_only: true` with a `tmpfs` for `/tmp`, `mem_limit` (app 512 MB, sync 256 MB), no Docker socket mounted. Uploads are buffered in `/data/tmp`, not in the in-memory `/tmp`.
- **Measured memory (2026-11-29)**: app 82 MB idle and 94 MB at most while extracting a 98-page PDF; sync ~30 MB. `EXTRACT_MAX_MEMORY_MB=300` stops a malicious PDF before the kernel kills the container.
- **Ports**: published on `127.0.0.1` by default. Behind a reverse proxy in Docker, `deploy/compose.proxy.example.yml` removes the ports and joins an external network. Limit the request body size in the proxy (`MAX_UPLOAD_MB`).
- **Secrets** (`WORKER_TOKEN`, `APP_PASSWORD_HASH`, `SYNC_USER1`…) in a `.env` with mode `600`, **never in Git, the image or the logs**.
- **Settings page**: the environment gives the defaults; a whitelist of settings (worker and GPU, generation, documents, queue, sessions) can be changed from the UI, stored in the `settings` table and applied at once. Secrets, paths and the Anki account stay in `.env` (shown read-only, secrets as present or absent only).
- **Updates**: back up, check the compatibility between the sync server and the Anki clients when the `anki` version changes, rebuild, `selfcheck`.

Full procedure: `docs/deployment.md`.

## 11. Repository layout

```
CardFactory/
├─ server/
│  ├─ app/            api/, worker_api/, pipeline/, anki_bridge/, db/, llm/
│  ├─ web/            PWA: upload, queue, review
│  ├─ tests/
│  └─ Dockerfile      one image: app and sync (test stage: the test suite in the image)
├─ worker/            worker and example systemd user unit
├─ profiles/          default YAML profiles
├─ eval/              local test PDFs (never versioned)
├─ deploy/            backup.sh, systemd/ examples, compose.proxy.example.yml, lock.sh, requirements.lock
├─ docs/              design.md, deployment.md, restore.md, technical/ (module-level docs, Obsidian vault)
├─ docker-compose.yml
├─ .env.example
└─ README.md
```
License: **AGPL-3.0**, the same as Anki, whose library is used.

## 12. Roadmap

**v0.1, full cycle for one user** — *done*
1. Job queue, worker API, worker (Ollama), GPU check, end-to-end test
2. UI authentication (§7 bis)
3. PDF upload → pymupdf → chunking
4. Anki bridge: reading and sync (`anki` 26.09.4 pinned)
5. Basic and Cloze generation, in one or two passes, schema-constrained JSON built from the note types
6. Review (PWA): keep, edit, reject, with the source excerpt
7. Insertion through the `anki` library, then sync to the `sync` service
8. Container image and Compose stack, nightly backup, restore procedure (rehearsed with Podman)

**v0.2.0, usable by others** — *done*
- Continuous integration (tests, including the sync server and the browser, and the image)
- GPU check for NVIDIA (`nvidia-smi`) and automatic choice of the vendor — *done*
- Settings page: runtime settings from the UI, worker settings from the server — *done*
- A new UI: clearer organization (Documents, À relire, Paramètres; document tabs; one main action per stage) and look
- **`.apkg` export**: usable without a self-hosted sync server (AnkiWeb users import the file) — *done*
- Photos and scanned pages read by the vision model, description of figures, profiles in the UI — *done*

**Later, not scheduled**: a published image (GHCR), UI translation (English), and **other engines**: OpenAI-compatible
engines (llama.cpp, vLLM, LM Studio, and commercial APIs reached with a token), a native Anthropic adapter (official
SDK), the `direct` mode (the server calls the engine itself, no worker) and token/cost accounting. Local stays the
default; an external service will need an explicit choice (plan drafted on 2026-11-30).

**v0.3.0, what matters to the learner** — *done* (2026-12-03)
- Highlighted passages as a priority (§7), possible duplicates flagged (§7), choice of the Anki deck
- Settings page in sections, new colours

**v0.4.0, cards from diagrams** — *done* (2026-12-03)
- Image Occlusion: masks proposed by the model, corrected by the user (§7), images sent through the sync (§8)

**v0.5.0, reviewing in context** — *done* (2026-12-06)
1. The cards shown on the page they come from — *done*
2. Preparation editable after the generation: unchanged chunks keep their cards, reviewed cards are never deleted, only the
   new or changed chunks are generated — *done*
3. Learning from the review: corrections chosen by the user, shown to the model as before/after pairs — *done*
   (lessons per profile, §7)

Dropped (2026-12-03): the Android share menu. Opening the site and choosing photos in the gallery does the same, without
depending on each Android version.

**Later**: an automated test set (`eval/`)

## 13. Out of scope (on purpose)
Redis, Celery, microservices, WebSocket, multi-user (for now), fine-tuning, a native mobile app, a note type editor.
