"""Small admin CLI (debugging, manual jobs until the pipeline exists).

    python -m app.cli enqueue --kind generate --model qwen3.8:latest --request examples/generate_demo.json
    python -m app.cli show 1
    python -m app.cli jobs
    python -m app.cli hash-password
    python -m app.cli revoke-sessions
"""

import argparse
import getpass
import json
import sys
import time
from datetime import UTC, datetime
from pathlib import Path

from pydantic import ValidationError

from app import queue
from app.auth import sessions
from app.auth.passwords import hash_password
from app.config import get_settings
from app.db.connection import connect
from app.db.migrate import migrate
from app.llm import ollama
from app.llm.request import LLMRequest


def _conn():
    settings = get_settings()
    conn = connect(settings.app_db_path, settings.app_db_journal_mode)
    migrate(conn)
    return conn


def _ts(value: int | None) -> str:
    return "-" if value is None else datetime.fromtimestamp(value, UTC).strftime("%Y-%m-%d %H:%M:%SZ")


def cmd_enqueue(args) -> int:
    try:
        request = LLMRequest.model_validate_json(Path(args.request).read_text())
        job_id = queue.enqueue(_conn(), args.kind, args.model, request, int(time.time()))
    except (OSError, ValidationError, queue.InvalidJobRequest) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(job_id)
    return 0


def cmd_show(args) -> int:
    row = _conn().execute("SELECT * FROM jobs WHERE id = ?", (args.id,)).fetchone()
    if row is None:
        print(f"error: job {args.id} not found", file=sys.stderr)
        return 1
    print(f"job {row['id']}  {row['kind']}  {row['model']}")
    print(f"status   {row['status']} (attempts {row['attempts']})")
    print(f"created  {_ts(row['created_at'])}   lease until {_ts(row['lease_until'])}   finished {_ts(row['finished_at'])}")
    if row["error"]:
        print(f"error    {row['error']}")
    if row["result_json"]:
        try:
            r = ollama.parse_response(json.loads(row["result_json"]))
        except ollama.InvalidLLMResponse as exc:
            print(f"result   unreadable: {exc}")
        else:
            print(f"tokens   prompt {r.prompt_tokens}, output {r.output_tokens}, {r.duration_ms} ms, {r.done_reason}")
            print("content:")
            print(r.content)
    return 0


def cmd_jobs(args) -> int:
    rows = _conn().execute(
        "SELECT id, kind, model, status, attempts, created_at FROM jobs ORDER BY id DESC LIMIT ?", (args.limit,)
    ).fetchall()
    for r in rows:
        print(f"{r['id']:>5}  {r['status']:<8} {r['attempts']}  {r['kind']:<8} {r['model']:<20} {_ts(r['created_at'])}")
    return 0


def cmd_extract(args) -> int:
    """Run the chunker on a local PDF, without the server: the tool to calibrate the rules."""
    from app.pipeline import pdf

    target = args.target_tokens or get_settings().chunk_target_tokens
    try:
        ex = pdf.extract_file(args.file, target_tokens=target, max_pages=10_000, fallback_title=Path(args.file).stem)
    except pdf.ExtractionError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    print(f"title      {ex.title}")
    print(f"pages      {ex.page_count}   body text {ex.body_style}   target {target} tokens")
    excluded = [f"p{p.page_no}:{p.excluded}" for p in ex.pages if p.excluded]
    ocr = [f"p{p.page_no}" for p in ex.pages if p.needs_ocr]
    print(f"excluded   {', '.join(excluded) or '-'}")
    print(f"needs OCR  {', '.join(ocr) or '-'}")
    print("removed    " + ("\n           ".join(ex.removed_lines) or "-"))
    print(f"\nheadings ({len(ex.headings)}):")
    for h in ex.headings[: args.max_headings]:
        print(f"  p{h.page:<4} {'  ' * (h.level - 1)}{h.level} {h.text}")
    print(f"\nchunks ({len(ex.chunks)}):")
    for c in ex.chunks:
        preview = c.text[: args.preview].replace("\n", " ⏎ ")
        print(f"  #{c.idx:<3} p{c.page_start}-{c.page_end:<4} {c.tokens:>5} tok  [{c.heading_path}]")
        if args.preview:
            print(f"        {preview}")
    return 0


def ollama_call(settings):
    """Call the engine directly (development tools only: in the app, the worker does it)."""
    import urllib.request

    from app.llm import ollama

    def call(request):
        http = ollama.to_http(settings.generation_model, request)
        req = urllib.request.Request(
            settings.ollama_url.rstrip("/") + http["path"],
            data=json.dumps(http["body"]).encode(),
            headers={"Content-Type": "application/json"},
            method=http["method"],
        )
        with urllib.request.urlopen(req, timeout=1800) as resp:
            return json.loads(resp.read())

    return call


def local_note_types():
    """Note types of the local Anki copy if there is one, else the stock Basic and Cloze."""
    from app.profiles import DEFAULT_NOTE_TYPES

    bridge = _bridge()
    try:
        return bridge.snapshot().notetypes or DEFAULT_NOTE_TYPES
    finally:
        bridge.close()


def load_profile(name: str):
    from app.profiles import read_profile

    path = get_settings().profiles_dir / f"{name}.yaml"
    if not path.exists():
        raise SystemExit(f"error: profile {name} not found in {path.parent}")
    return read_profile(path)


def print_direct_result(result) -> None:
    calls = ", ".join(
        f"{c['stage']} {c['seconds']}s" + (f" ({c.get('output_tokens')} tok)" if c.get("output_tokens") else "")
        for c in result.calls
    )
    print(f"\n=== {result.strategy}: {result.seconds}s [{calls}]")
    if result.facts is not None:
        kept = {f.text for f in result.kept_facts}
        print(f"facts ({len(result.kept_facts)} kept / {len(result.facts)}):")
        for f in result.facts:
            mark = "+" if f.text in kept else " "
            print(f"  {mark} [{f.importance} {f.kind}] {f.text}")
    print(f"cards ({len(result.outcome.drafts)}):")
    for d in result.outcome.drafts:
        values = " ‖ ".join(v for v in d.fields.values() if v)
        flag = "" if d.excerpt_found else "  (extrait non retrouvé)"
        print(f"  [{d.importance}] {d.note_type}: {values}{flag}")
    if result.outcome.summary():
        print(f"  {result.outcome.summary()}")


def cmd_generate_preview(args) -> int:
    from app.pipeline import generation, pdf

    settings = get_settings()
    spec = load_profile(args.profile)
    from app.profiles import ProfileError, resolve_note_types

    try:
        note_types = resolve_note_types(spec, local_note_types())
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    ex = pdf.extract_file(args.file, target_tokens=args.target_tokens or settings.chunk_target_tokens,
                          max_pages=10_000, fallback_title=Path(args.file).stem)
    if not 0 <= args.chunk < len(ex.chunks):
        print(f"error: chunk {args.chunk} out of range (0..{len(ex.chunks) - 1})", file=sys.stderr)
        return 1
    c = ex.chunks[args.chunk]
    chunk = generation.ChunkInput(0, c.text, c.heading_path, c.page_start, c.page_end, ex.title)
    print(f"chunk #{c.idx} p{c.page_start}-{c.page_end} [{c.heading_path}] {c.tokens} tok")
    for strategy in args.strategy:
        result = generation.run_direct(
            chunk, spec, note_types, strategy, ollama_call(settings), generation.GenParams.from_settings(settings)
        )
        print_direct_result(result)
    return 0


def cmd_eval_run(args) -> int:
    """Run the strategies on chunks of the local evaluation PDFs and write a blind review page."""
    import datetime

    from app.pipeline import evaluation, generation
    from app.profiles import ProfileError, resolve_note_types

    settings = get_settings()
    spec = load_profile(args.profile)
    try:
        note_types = resolve_note_types(spec, local_note_types())
    except ProfileError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    eval_dir = Path(args.eval_dir)
    baseline = None
    if args.baseline:
        run_dir, _, base_strategy = args.baseline.rpartition(":")
        base_record = json.loads((Path(run_dir) / "run.json").read_text(encoding="utf-8"))
        if base_strategy not in base_record["strategies"]:
            print(f"error: {base_strategy} not in {base_record['strategies']}", file=sys.stderr)
            return 1
        baseline = (base_record, base_strategy)
    pdfs = [Path(p) for p in args.pdf] or sorted((eval_dir / "local").glob("*.pdf"))
    if not pdfs and baseline is None:
        print(f"error: no PDF in {eval_dir / 'local'}", file=sys.stderr)
        return 1
    out = eval_dir / "local" / "runs" / datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    page = evaluation.run(
        pdfs,
        spec=spec,
        note_types=note_types,
        strategies=args.strategies.split(","),
        chunks_per_doc=args.chunks,
        target_tokens=args.target_tokens or settings.chunk_target_tokens,
        call=ollama_call(settings),
        params=generation.GenParams.from_settings(settings),
        out_dir=out,
        log=lambda msg: print(msg, flush=True),
        baseline=baseline,
    )
    print(f"\nreview page: {page.resolve()}")
    return 0


def cmd_eval_score(args) -> int:
    from app.pipeline import evaluation

    stats = evaluation.score(Path(args.run_dir), Path(args.ratings))
    rows = [
        ("cards per chunk (kept)", "keep_per_chunk"),
        ("cards per chunk (kept or to edit)", "useful_per_chunk"),
        ("preferred chunks", "preferred"),
        ("ties", "ties"),
        ("cards generated", "cards"),
        ("rated keep / edit / reject", None),
        ("excerpt found", "excerpt_found_share"),
        ("dropped by validation", "dropped"),
        ("failed chunks", "errors"),
        ("seconds per chunk", "seconds_per_chunk"),
        ("form: preamble naming the source", "form.preamble"),
        ("form: two questions in one", "form.multi_question"),
        ("form: empty answer", "form.empty_answer"),
        ("form: answer length (chars)", "form.answer_chars"),
        ("form: answers as dash lists", "form.list_answers"),
        ("form: expected count (n)", "form.count_hint"),
    ]
    strategies = list(stats)
    width = max(16, *(len(s) + 2 for s in strategies))
    print(f"{'':36}" + "".join(f"{s:>{width}}" for s in strategies))
    for label, k in rows:
        if k is None:
            cells = [f"{st['rated'].get('keep', 0)}/{st['rated'].get('edit', 0)}/{st['rated'].get('reject', 0)}"
                     for st in stats.values()]
        elif k.startswith("form."):
            cells = [str(st["form"][k[5:]]) for st in stats.values()]
        else:
            cells = [str(st[k]) for st in stats.values()]
        print(f"{label:36}" + "".join(f"{c:>{width}}" for c in cells))
    return 0


def cmd_backup(args) -> int:
    """Hot backup of the app database and the sync server's collections (nightly dump)."""
    from app import ops

    try:
        path = ops.backup(get_settings(), Path(args.dest), keep=args.keep)
    except (ops.BackupError, OSError, sqlite3_error()) as exc:
        print(f"error: backup failed: {exc}", file=sys.stderr)
        return 1
    files = json.loads((path / "MANIFEST.json").read_text())["files"]
    total = sum(f["bytes"] for f in files)
    print(f"backup ok: {path} ({len(files)} files, {total // 1024} KiB)")
    return 0


def sqlite3_error():
    import sqlite3

    return sqlite3.Error


def cmd_selfcheck(args) -> int:
    from app import ops

    checks = ops.selfcheck(get_settings(), role=args.role, min_free_mb=args.min_free_mb)
    for c in checks:
        mark = "OK  " if c.ok else ("ÉCHEC" if c.blocking else "AVERT.")
        print(f"{mark:6} {c.name} — {c.detail}")
    failed = [c for c in checks if not c.ok and c.blocking]
    print("\nselfcheck : " + ("OK" if not failed else f"{len(failed)} échec(s)"))
    return 1 if failed else 0


def _bridge():
    from app.anki_bridge import AnkiBridge

    return AnkiBridge(get_settings())


def _anki_run(action) -> int:
    from app.anki_bridge import AnkiError

    bridge = _bridge()
    try:
        result = action(bridge)
    except AnkiError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    finally:
        bridge.close()
    print(f"sync: {result.kind}" + (f" ({result.server_message})" if result.server_message else ""))
    return 0


def cmd_anki_sync(args) -> int:
    return _anki_run(lambda b: b.sync())


def cmd_anki_reset(args) -> int:
    """The local copy is only a cache: drop it and download it again."""
    return _anki_run(lambda b: b.reset())


def cmd_anki_info(args) -> int:
    bridge = _bridge()
    try:
        snap = bridge.snapshot()
    finally:
        bridge.close()
    if not snap.notetypes:
        print("no local copy yet: run `python -m app.cli anki-sync` first", file=sys.stderr)
        return 1
    print("decks:")
    for d in snap.decks:
        print(f"  {d.name}")
    print("note types:")
    for n in snap.notetypes:
        print(f"  {n.name} [{n.kind}]  fields: {', '.join(n.fields)}")
    return 0


def cmd_hash_password(args) -> int:
    password = getpass.getpass("Mot de passe : ")
    if password != getpass.getpass("Confirmation : "):
        print("error: passwords differ", file=sys.stderr)
        return 1
    if len(password) < 12:
        print("error: use at least 12 characters", file=sys.stderr)
        return 1
    print(f"APP_PASSWORD_HASH='{hash_password(password)}'")  # quoted: Compose and shells expand $
    return 0


def cmd_revoke_sessions(args) -> int:
    print(f"{sessions.revoke_all(_conn())} session(s) revoked")
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="python -m app.cli", description="CardFactory admin CLI")
    sub = parser.add_subparsers(required=True)

    p = sub.add_parser("enqueue", help="queue a job from a neutral request (JSON file)")
    p.add_argument("--kind", default="generate", choices=[k for k in queue.KINDS if k != "embed"])
    p.add_argument("--model", required=True)
    p.add_argument("--request", required=True, help="JSON file holding an LLMRequest")
    p.set_defaults(func=cmd_enqueue)

    p = sub.add_parser("show", help="show a job and its answer")
    p.add_argument("id", type=int)
    p.set_defaults(func=cmd_show)

    p = sub.add_parser("jobs", help="list the latest jobs")
    p.add_argument("--limit", type=int, default=20)
    p.set_defaults(func=cmd_jobs)

    p = sub.add_parser("extract", help="chunk a local PDF and print what the rules found (no server)")
    p.add_argument("file")
    p.add_argument("--target-tokens", type=int, help="chunk size (default: CHUNK_TARGET_TOKENS)")
    p.add_argument("--preview", type=int, default=160, help="characters of each chunk to show (0: none)")
    p.add_argument("--max-headings", type=int, default=200)
    p.set_defaults(func=cmd_extract)

    p = sub.add_parser("generate-preview", help="generate cards for one chunk of a PDF, calling Ollama directly")
    p.add_argument("file")
    p.add_argument("--profile", required=True, help="profile name (profiles/<name>.yaml)")
    p.add_argument("--chunk", type=int, default=0)
    p.add_argument("--strategy", nargs="+", choices=["single", "two_pass"], default=["two_pass"])
    p.add_argument("--target-tokens", type=int)
    p.set_defaults(func=cmd_generate_preview)

    p = sub.add_parser("eval-run", help="compare generation strategies on eval/local/*.pdf (blind review page)")
    p.add_argument("pdf", nargs="*", help="PDFs to use (default: eval/local/*.pdf)")
    p.add_argument("--profile", default="exemple-dcs-en")
    p.add_argument("--strategies", default="single,two_pass")
    p.add_argument("--chunks", type=int, default=4, help="chunks per document")
    p.add_argument("--target-tokens", type=int)
    p.add_argument("--eval-dir", default=str(Path(__file__).resolve().parents[2] / "eval"))
    p.add_argument("--baseline", help="RUN_DIR:STRATEGY — reuse the chunks and stored cards of a previous run")
    p.set_defaults(func=cmd_eval_run)

    p = sub.add_parser("eval-score", help="unblind and score the ratings exported from review.html")
    p.add_argument("run_dir")
    p.add_argument("ratings", help="notes-<run>.json exported from the review page")
    p.set_defaults(func=cmd_eval_score)

    p = sub.add_parser("backup", help="hot backup of app.db and the sync collections into DEST")
    p.add_argument("dest")
    p.add_argument("--keep", type=int, default=7, help="number of backups kept (default 7)")
    p.set_defaults(func=cmd_backup)

    p = sub.add_parser("selfcheck", help="check data paths, free space, SQLite journal modes, sync server")
    p.add_argument("--role", choices=["app", "sync"], default="app")
    p.add_argument("--min-free-mb", type=int, default=1024)
    p.set_defaults(func=cmd_selfcheck)

    p = sub.add_parser("anki-sync", help="sync the app's collection copy with the sync server")
    p.set_defaults(func=cmd_anki_sync)
    p = sub.add_parser("anki-info", help="list decks and note types of the local copy")
    p.set_defaults(func=cmd_anki_info)
    p = sub.add_parser("anki-reset", help="delete the local copy and download it again")
    p.set_defaults(func=cmd_anki_reset)

    p = sub.add_parser("hash-password", help="hash the web UI password (prompted, not echoed)")
    p.set_defaults(func=cmd_hash_password)

    p = sub.add_parser("revoke-sessions", help="log every web UI session out")
    p.set_defaults(func=cmd_revoke_sessions)

    args = parser.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
