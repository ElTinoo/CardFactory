"""Child process turning images (photos, scans) into one PDF, a page each.

    python -m app.pipeline.images_child OUT IMAGE... [--max-memory-mb MB]

The images are untrusted input: if MuPDF crashes or eats memory, only this process dies.
Exit code 0 and the PDF written to OUT, or 1 and a message on stderr.
"""

import argparse
import resource
import sys

import pymupdf

PAGE_WIDTH = 595  # points (A4); the height follows the image


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("out")
    parser.add_argument("images", nargs="+")
    parser.add_argument("--max-memory-mb", type=int, default=0)
    args = parser.parse_args(argv)
    if args.max_memory_mb > 0:
        limit = args.max_memory_mb * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (limit, limit))
    try:
        with pymupdf.open() as doc:
            for path in args.images:
                with open(path, "rb") as f:
                    data = f.read()
                with pymupdf.open(stream=data, filetype="png" if data.startswith(b"\x89PNG") else "jpeg") as img:
                    rect = img[0].rect  # the orientation written by the camera is applied
                    with pymupdf.open("pdf", img.convert_to_pdf()) as one:
                        page = doc.new_page(width=PAGE_WIDTH, height=PAGE_WIDTH * rect.height / max(rect.width, 1))
                        page.show_pdf_page(page.rect, one, 0)
            doc.save(args.out, garbage=3)
    except Exception as exc:  # MuPDF reports failures, memory included, as generic errors
        print(f"image illisible : {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
