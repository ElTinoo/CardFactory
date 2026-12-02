"""Page images, rendered from the (untrusted) PDF in a child process and cached on disk."""

import os
import secrets
import subprocess
import sys
from pathlib import Path

from app.config import Settings
from app.pipeline.extractor import SERVER_DIR, cache_dir, file_path


class RenderError(Exception):
    pass


def render_page(settings: Settings, sha256: str, page: int, width: int, *, fmt: str = "png", timeout: int = 60,
                clip: tuple[float, float, float, float] | None = None) -> Path:
    zone = ",".join(f"{v:.1f}" for v in clip) if clip else ""
    out = cache_dir(settings, sha256) / f"{page}-{width}{'-' + zone if zone else ''}.{fmt}"
    if out.exists():
        return out
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = out.parent / f"{secrets.token_hex(8)}.part"
    cmd = [sys.executable, "-m", "app.pipeline.render_child", str(file_path(settings, sha256)),
           str(page), str(width), str(tmp), "--format", fmt, "--max-memory-mb", str(settings.extract_max_memory_mb)]
    if zone:
        cmd.append(f"--clip={zone}")
    try:
        proc = subprocess.run(cmd, cwd=SERVER_DIR, capture_output=True, text=True, timeout=timeout, check=False)
        if proc.returncode != 0 or not tmp.exists():
            raise RenderError((proc.stderr.strip().splitlines() or ["rendu impossible"])[-1][:200])
        os.replace(tmp, out)
    except subprocess.TimeoutExpired:
        raise RenderError("rendu de la page trop long") from None
    finally:
        tmp.unlink(missing_ok=True)
    return out
