---
title: Web UI (PWA)
tags: [server, web, ui]
sources: [server/web/]
updated: 2026-11-30
---

# Web UI (PWA)

Plain HTML, CSS and ES modules in `server/web/`, **no framework and no build step**. Served by the app; strings in French.

## Files
| File | Role |
|---|---|
| `index.html` | shell: header with nav (`#/`, `#/status`), `#banner`, `#main`; loads `static/app.js` as a module |
| `login.html` + `static/login.js` | password form → `POST /api/auth/login` → `/` |
| `static/api.js` | JSON client: `api(method, path, body)`, `get`, `post`, `patch`, `del`, `upload(file, onProgress)` (XHR, for progress) |
| `static/ui.js` | DOM helpers: `el(tag, attrs, ...children)`, `clear`, `cardView(draft)`, `clozeNodes`, `badge`, `STATUS_LABELS`, `ago`, `toast` |
| `static/app.js` | router and views |
| `static/app.css` | styles (light and dark) |
| `sw.js` | service worker |
| `manifest.webmanifest`, `static/icon*` | installable PWA |

## API client (`api.js`)
Same-origin requests with the session cookie, prefix `/api`. A network error marks the app **offline**
(`offline.value`, listeners) and throws `ApiError(0, "Serveur injoignable")`. 401 → redirect to `/login`.
Other errors → `ApiError(status, detail)`.

## Router and views (`app.js`)
Hash routing; `route()` clears the polling timer and the keyboard handler of the previous view.

| Hash | View | Does |
|---|---|---|
| `#/` | `documentsView` | documents list (status badge, counts, "Relire" link), upload panel with progress; polls while something is in progress |
| `#/doc/<id>` | `documentView` | pages, chunks, generation (profile choice, per-chunk progress bar, what runs and waits, worker state, retry), drafts panel with bulk selection, "Envoyer vers Anki", re-extraction, deletion, purge information |
| `#/review/<id>` | `reviewView` | card-by-card review of `to_review` drafts |
| `#/status` | `statusView` | worker (GPU state and why it is busy), Anki status and "Synchroniser maintenant", profiles, logout |
| `#/settings` | `settingsView` | the [settings page](settings.md): one form per section (inputs built from the API: number bounds, choices), origin of each value, "Rétablir", pins of the worker's own machine; read-only server configuration (secrets as configured / absent only) |

`poll(fn, ms=4000)` schedules a refresh while a view waits for background work. During a generation only the
progress panel is refreshed (`refreshGeneration`, from `/generation` and `/overview`), so the cards list and its
selection stay put; when the status leaves `generating`, the whole view is rebuilt once to show the cards.
`workerLine` tells why chunks wait: no worker yet, worker absent for more than 2 min, GPU busy, or available. `refreshBanner()` shows
"N job(s) en attente du worker, dernier passage …" when jobs wait and no worker was seen in the last 2 min, and the
last Anki sync error.

### Review view
- Loads the queue of `to_review` ids, then each draft (`GET /drafts/{id}` with the chunk text).
- Shows fields (Cloze deletions highlighted by `clozeNodes`, list items as lines), importance, source excerpt with an
  "extrait non retrouvé" warning when `excerpt_found` is false, and the chunk text with the excerpt highlighted
  (`highlight`).
- Keys: `G`/`→` keep, `M` edit, `R`/`←` reject, `U` undo (`reset` of the last decision); in the edit form
  `Ctrl/⌘+Enter` saves, `Escape` cancels.
- A `busy` flag ignores key presses while a decision is being saved (a fast double press used to skip a card).

## Safety rules
- **Card text is never parsed as HTML**: `el()` and the helpers set `textContent` only. No `innerHTML` with data.
- No inline script or style: the CSP (`script-src 'self'`) would block it. Event handlers are attached in JS.

## Service worker (`sw.js`)
Cache `cardfactory-shell-v1` with the shell (`/`, CSS, JS, icon). **Network first**, cache as a fallback offline;
`/api/*` and non-GET requests are never cached; redirected responses (expired session) are not stored.
Bump the cache name when the shell's file list changes.

## Tests
`tests/test_ui.py` drives Chromium with Playwright against a real server and a fake worker; any JavaScript error
fails the test. See [Testing](../testing.md).
