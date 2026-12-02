---
title: CLI
tags: [server, cli]
sources: [server/app/cli.py]
updated: 2026-12-02
---

# CLI — `python -m app.cli <command>`

Run from `server/` (or in the container, `WORKDIR /app/server`). Uses the same `Settings` (environment) as the app.

| Command | Arguments | Does |
|---|---|---|
| `enqueue` | `--model M --request FILE [--kind generate|ocr]` | queue a job from a neutral request (JSON `LLMRequest`, e.g. `examples/generate_demo.json`) |
| `jobs` | `[--limit 20]` | list the latest jobs |
| `show` | `ID` | a job, its request and answer |
| `extract` | `FILE [--target-tokens N] [--preview 160] [--max-headings 200]` | chunk a local PDF without server: removed lines, excluded pages, headings, chunks ([Extraction](extraction.md)) |
| `generate-preview` | `FILE --profile NAME [--chunk 0] [--strategy single two_pass] [--target-tokens N]` | generate cards for one chunk, calling Ollama (`OLLAMA_URL`) directly ([Generation](generation.md#direct-run-development-tools)) |
| `eval-run` | `[PDF…] [--profile exemple-dcs-en] [--strategies single,two_pass] [--chunks 4] [--target-tokens N] [--eval-dir DIR] [--baseline RUN_DIR:STRATEGY]` | blind comparison run ([Evaluation](evaluation.md)) |
| `eval-score` | `RUN_DIR RATINGS.json` | unblind and score exported ratings |
| `backup` | `DEST [--keep 7]` | hot backup ([Operations](operations.md)) |
| `selfcheck` | `[--role app|sync] [--min-free-mb 1024]` | environment checks |
| `anki-sync` | | sync the collection copy |
| `anki-info` | | decks and note types of the copy |
| `anki-reset` | | delete the copy and download it again |
| `hash-password` | | prompt twice (not echoed), print `APP_PASSWORD_HASH='scrypt$…'`, ready for `.env` |
| `revoke-sessions` | | log every web session out |

Commands that touch the database apply pending migrations first. Adding a command: a `cmd_<name>(args) -> int`
function and its `sub.add_parser(...)` entry in `main()`; document it here and test it in `tests/test_cli.py`.
