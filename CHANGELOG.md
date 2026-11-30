# Changelog

All notable changes are documented here. Versions follow [Semantic Versioning](https://semver.org/).

## [Unreleased]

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
