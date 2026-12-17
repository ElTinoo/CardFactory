"""Child process running one PDF extraction.

    python -m app.pipeline.extract_child FILE --target-tokens N --max-pages M [--max-memory-mb MB]

A received PDF is untrusted input: if MuPDF crashes or eats memory on a
malformed file, only this process dies. The result is one JSON object on stdout:
{"ok": true, "result": {...}} or {"ok": false, "error": "..."}.
"""

import argparse
import json
import resource
import sys

from app.pipeline import pdf


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    parser.add_argument("--target-tokens", type=int, required=True)
    parser.add_argument("--max-pages", type=int, required=True)
    parser.add_argument("--max-memory-mb", type=int, default=0)
    parser.add_argument("--title", default="Document")
    parser.add_argument("--rules", default="", help="the user's preparation rules (JSON)")
    parser.add_argument("--texts-stdin", action="store_true", help="validated texts on stdin: {texts: {page: markdown}, figures|kept|marked|illustrations: {page: [markdown]}}")
    args = parser.parse_args(argv)

    if args.max_memory_mb > 0:
        limit = args.max_memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))

    try:
        read = json.load(sys.stdin) if args.texts_stdin else {}
        texts, figures, kept, marked, illustrations = ({int(k): v for k, v in read.get(key, {}).items()}
                                                       for key in ("texts", "figures", "kept", "marked", "illustrations"))
        rules = pdf.Rules.parse(json.loads(args.rules)) if args.rules else None
        result = pdf.extract_file(
            args.file, target_tokens=args.target_tokens, max_pages=args.max_pages, fallback_title=args.title,
            rules=rules, texts=texts, figures=figures, kept_passages=kept, marked=marked, illustrations=illustrations,
        )
    except (pdf.ExtractionError, ValueError) as exc:
        out = {"ok": False, "error": str(exc)}
    except MemoryError:
        out = {"ok": False, "error": f"mémoire insuffisante (limite {args.max_memory_mb} Mo)"}
    except Exception as exc:  # MuPDF reports some failures (memory included) as generic errors
        out = {"ok": False, "error": f"extraction impossible : {type(exc).__name__}: {str(exc)[:300]}"}
    else:
        out = {"ok": True, "result": result.to_dict()}
    json.dump(out, sys.stdout, ensure_ascii=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
