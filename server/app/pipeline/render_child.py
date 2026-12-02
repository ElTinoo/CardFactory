"""Child process rendering one PDF page to PNG or JPEG (the preparation viewer, the vision model).

    python -m app.pipeline.render_child FILE PAGE WIDTH OUT [--format png|jpg] [--max-memory-mb MB]

Like the extraction, a received PDF is untrusted input: if MuPDF crashes or eats memory, only this
process dies. Exit code 0 and the image written to OUT, or 1 and a message on stderr.
"""

import argparse
import resource
import sys

import pymupdf

MAX_HEIGHT_RATIO = 3


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("file")
    parser.add_argument("page", type=int)
    parser.add_argument("width", type=int)
    parser.add_argument("out")
    parser.add_argument("--format", choices=("png", "jpg"), default="png")
    parser.add_argument("--max-memory-mb", type=int, default=0)
    args = parser.parse_args(argv)
    if args.max_memory_mb > 0:
        limit = args.max_memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    try:
        with pymupdf.open(args.file, filetype="pdf") as doc:
            if not 1 <= args.page <= doc.page_count:
                print("page inconnue", file=sys.stderr)
                return 1
            page = doc[args.page - 1]
            zoom = args.width / max(page.rect.width, 1)
            zoom = min(zoom, MAX_HEIGHT_RATIO * args.width / max(page.rect.height, 1))  # very tall pages
            pix = page.get_pixmap(matrix=pymupdf.Matrix(zoom, zoom), alpha=False)
            pix.save(args.out, output=args.format, jpg_quality=88)
    except Exception as exc:  # MuPDF reports failures, memory included, as generic errors
        print(f"rendu impossible : {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
