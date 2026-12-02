# Contributing to CardFactory

Thanks for your interest! CardFactory is a small project: issues and pull requests are welcome, and discussing
a change in an issue first saves everybody time for anything beyond a small fix.

## Ground rules
Read [`CLAUDE.md`](CLAUDE.md) (the project's rules, short) and the relevant section of [`docs/design.md`](docs/design.md).
The non-negotiable ones protect users' Anki collections:
- never create or modify a note type, never upload a full sync, keep note GUIDs deterministic;
- LLM output is untrusted: schema-constrained, validated, displayed as text;
- the worker stays a dumb relay (no prompt, no Anki logic);
- no new heavy dependency without discussion.

## Development
```sh
cd server && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest
cd worker && python3 -m venv .venv && .venv/bin/pip install -e '.[dev]' && .venv/bin/pytest
```
More in [`docs/development.md`](docs/development.md). UI tests need `python -m playwright install chromium`. Tests against a real LLM are opt-in (`-m ollama`, `-m e2e`).

- Write tests with the code. A bug fix comes with a test that fails without it.
- Database changes: a new migration in `server/app/db/migrations/`, never an edit of a released one.
- After a dependency change: `deploy/lock.sh` (`deploy/check_lock.py` verifies the lock), and check that the image's
  test stage passes.
- Continuous integration (`.github/workflows/ci.yml`) runs all of this on every push and pull request; tests that need
  Ollama, a GPU or private PDFs (`e2e`, `ollama`, `eval`) are for you to run locally when you touch those parts.
- Update `docs/design.md` when a design decision changes, and the pages of [`docs/technical/`](docs/technical/README.md) that
  describe the code you changed (same commit; see [`maintaining.md`](docs/technical/maintaining.md)).
- Commits: one logical change each, with a clear message.

## Test documents
Never commit PDFs you do not have the right to share. Put your own test documents in `eval/local/` (ignored by Git).

## License
By contributing, you agree that your contributions are licensed under the [AGPL-3.0](LICENSE).
