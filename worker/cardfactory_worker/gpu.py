"""GPU availability check through rocm-smi (docs/design.md §6).

The card is free when:
- no ROCm compute process other than Ollama uses the GPU (`--showpids` only
  lists compute/KFD processes: games and the desktop go through graphics APIs
  and are invisible there, hence the two next rules). Ollama runs the model in
  a child process (`llama-server` in Ollama 0.33), so a process counts as
  Ollama when it, or one of its ancestors, is named `ollama`;
- the available VRAM is large enough, VRAM already held by Ollama counting as
  available (taken from rocm-smi, more accurate than Ollama's own figure);
- the GPU use is below a threshold.
Any failure to read rocm-smi counts as "busy" (fail closed).
"""

import json
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ENGINE_PROCESS = "ollama"
MB = 1024 * 1024

Runner = Callable[[list[str]], str]


@dataclass(frozen=True)
class Card:
    name: str
    vram_total: int
    vram_used: int
    use_pct: int


@dataclass(frozen=True)
class GpuState:
    free: bool
    reason: str


def run_rocm_smi(args: list[str]) -> str:
    proc = subprocess.run(["rocm-smi", *args], capture_output=True, text=True, timeout=20, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"rocm-smi exited with {proc.returncode}: {proc.stderr.strip()[:200]}")
    return proc.stdout


def _json_part(text: str) -> dict | None:
    """rocm-smi prints warnings before its JSON, or no JSON at all when empty."""
    start = text.find("{")
    if start < 0:
        return None
    return json.loads(text[start:])


def parse_cards(text: str) -> dict[str, Card]:
    data = _json_part(text)
    if not data:
        raise ValueError("rocm-smi returned no card data")
    cards = {}
    for name, info in data.items():
        if not name.startswith("card"):
            continue
        cards[name] = Card(
            name=name,
            vram_total=int(info["VRAM Total Memory (B)"]),
            vram_used=int(info["VRAM Total Used Memory (B)"]),
            use_pct=int(float(info.get("GPU use (%)", 0))),
        )
    if not cards:
        raise ValueError("rocm-smi returned no card data")
    return cards


@dataclass(frozen=True)
class GpuProcess:
    pid: int
    name: str
    vram: int


def parse_pids(text: str) -> list[GpuProcess]:
    """Compute processes reported by rocm-smi (empty when nothing runs).

    Each value reads "name, gpu count, vram bytes, sdma, cu occupancy".
    """
    data = _json_part(text)
    if not data:
        return []
    procs = []
    for key, value in data.get("system", {}).items():
        if not key.startswith("PID"):
            continue
        parts = [p.strip() for p in str(value).split(",")]
        vram = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() else 0
        procs.append(GpuProcess(int(key[3:]), parts[0], vram))
    return procs


def pick_card(cards: dict[str, Card], wanted: str | None) -> Card:
    if wanted:
        if wanted not in cards:
            raise ValueError(f"GPU_CARD={wanted} not found (cards: {', '.join(sorted(cards))})")
        return cards[wanted]
    return max(cards.values(), key=lambda c: c.vram_total)


def _stat(pid: int) -> tuple[str, int]:
    """(comm, ppid) from /proc/<pid>/stat; comm may contain spaces and parentheses."""
    raw = Path(f"/proc/{pid}/stat").read_text()
    comm = raw[raw.index("(") + 1 : raw.rindex(")")]
    ppid = int(raw[raw.rindex(")") + 2 :].split()[1])
    return comm, ppid


def lineage(pid: int, stat: Callable[[int], tuple[str, int]] = _stat, max_depth: int = 32) -> list[str]:
    """Names of the process and its ancestors, nearest first ([] if it is gone)."""
    names = []
    while pid > 1 and len(names) < max_depth:
        try:
            comm, pid = stat(pid)
        except (OSError, ValueError, IndexError):
            break
        names.append(comm)
    return names


def check(
    *,
    card_name: str | None,
    min_free_vram_mb: int,
    max_gpu_use: int,
    engine_vram: int,
    run: Runner = run_rocm_smi,
    lineage_of: Callable[[int], list[str]] = lineage,
) -> GpuState:
    """`engine_vram` (Ollama's own figure) is only used when rocm-smi reports no Ollama process."""
    try:
        card = pick_card(parse_cards(run(["--showmeminfo", "vram", "--showuse", "--json"])), card_name)
        procs = parse_pids(run(["--showpids", "--json"]))
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return GpuState(False, f"rocm-smi illisible : {exc}")

    engine_procs, others = [], set()
    for p in procs:
        names = lineage_of(p.pid) or [p.name]
        if ENGINE_PROCESS in names:
            engine_procs.append(p)
        else:
            others.add(names[0])
    if others:
        return GpuState(False, f"GPU utilisé par : {', '.join(sorted(others))}")

    held = sum(p.vram for p in engine_procs) if engine_procs else engine_vram
    available = card.vram_total - card.vram_used + held
    if available < min_free_vram_mb * MB:
        return GpuState(False, f"VRAM disponible insuffisante sur {card.name} : {available // MB} Mo")

    if card.use_pct > max_gpu_use:
        return GpuState(False, f"GPU occupé à {card.use_pct} % sur {card.name}")

    return GpuState(True, f"{card.name} libre, {available // MB} Mo disponibles")
