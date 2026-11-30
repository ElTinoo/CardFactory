"""GPU availability check through rocm-smi (AMD) or nvidia-smi (NVIDIA) (docs/design.md §6).

The card is free when:
- no ROCm compute process other than Ollama uses the GPU (`--showpids` only
  lists compute/KFD processes: games and the desktop go through graphics APIs
  and are invisible there, hence the two next rules). Ollama runs the model in
  a child process (`llama-server` in Ollama 0.33), so a process counts as
  Ollama when it, or one of its ancestors, is named `ollama`;
- the available VRAM is large enough, VRAM already held by Ollama counting as
  available (taken from rocm-smi, more accurate than Ollama's own figure);
- the GPU use is below a threshold.
Any failure to read rocm-smi / nvidia-smi counts as "busy" (fail closed). With GPU_CHECK=auto,
the vendor is the one whose tool is installed (detect()).
"""

import json
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

ENGINE_PROCESS = "ollama"
MB = 1024 * 1024

Runner = Callable[[list[str]], str]


VENDORS = ("amd", "nvidia")
TOOLS = {"amd": "rocm-smi", "nvidia": "nvidia-smi"}


@dataclass(frozen=True)
class Card:
    name: str
    vram_total: int
    vram_used: int
    use_pct: int
    uuid: str = ""  # NVIDIA: to match compute processes with their card


@dataclass(frozen=True)
class GpuState:
    free: bool
    reason: str
    vendor: str = ""
    card: str = ""


def detect(which: Callable[[str], str | None] = shutil.which) -> str | None:
    """The vendor whose monitoring tool is installed (AMD first), or None."""
    return next((v for v in VENDORS if which(TOOLS[v])), None)


def _runner(tool: str) -> Runner:
    def run(args: list[str]) -> str:
        proc = subprocess.run([tool, *args], capture_output=True, text=True, timeout=20, check=False)
        if proc.returncode != 0:
            raise RuntimeError(f"{tool} exited with {proc.returncode}: {proc.stderr.strip()[:200]}")
        return proc.stdout

    return run


run_rocm_smi = _runner("rocm-smi")
run_nvidia_smi = _runner("nvidia-smi")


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
    gpu: str = ""  # NVIDIA: uuid of the card it runs on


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


# --- NVIDIA: nvidia-smi CSV queries (values in MiB and %) ------------------------------------------

NVIDIA_GPU_QUERY = ["--query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu",
                    "--format=csv,noheader,nounits"]
NVIDIA_APPS_QUERY = ["--query-compute-apps=pid,process_name,used_memory,gpu_uuid", "--format=csv,noheader,nounits"]


def _csv_rows(text: str) -> list[list[str]]:
    return [[c.strip() for c in line.split(",")] for line in text.splitlines()
            if line.strip() and not line.lower().startswith("no running")]


def _mib(value: str) -> int:
    return int(float(value)) * MB


def parse_nvidia_cards(text: str) -> dict[str, Card]:
    """`index, uuid, name, memory.total, memory.used, utilization.gpu` per line; the card name is its index."""
    cards = {}
    for row in _csv_rows(text):
        if len(row) < 6:
            raise ValueError(f"unexpected nvidia-smi line: {', '.join(row)[:120]}")
        index, uuid, _name, total, used, util = row[:6]
        # Some boards do not report utilization ("[N/A]"): the process and VRAM rules still apply.
        use = int(float(util)) if util.replace(".", "", 1).isdigit() else 0
        cards[index] = Card(index, _mib(total), _mib(used), use, uuid)
    if not cards:
        raise ValueError("nvidia-smi returned no card data")
    return cards


def parse_nvidia_apps(text: str) -> list[GpuProcess]:
    """`pid, process_name, used_memory, gpu_uuid` per compute process (no line when nothing runs)."""
    procs = []
    for row in _csv_rows(text):
        if len(row) < 4 or not row[0].isdigit():
            continue
        name = Path(row[1]).name or row[1]
        vram = _mib(row[2]) if row[2].replace(".", "", 1).isdigit() else 0
        procs.append(GpuProcess(int(row[0]), name, vram, row[3]))
    return procs


def read_amd(card_name: str | None, run: Runner) -> tuple[Card, list[GpuProcess]]:
    card = pick_card(parse_cards(run(["--showmeminfo", "vram", "--showuse", "--json"])), card_name)
    return card, parse_pids(run(["--showpids", "--json"]))


def read_nvidia(card_name: str | None, run: Runner) -> tuple[Card, list[GpuProcess]]:
    card = pick_card(parse_nvidia_cards(run(NVIDIA_GPU_QUERY)), card_name)
    procs = [p for p in parse_nvidia_apps(run(NVIDIA_APPS_QUERY)) if not p.gpu or p.gpu == card.uuid]
    return card, procs


READERS = {"amd": (read_amd, run_rocm_smi), "nvidia": (read_nvidia, run_nvidia_smi)}


def check(
    *,
    card_name: str | None,
    min_free_vram_mb: int,
    max_gpu_use: int,
    engine_vram: int,
    vendor: str = "amd",
    run: Runner | None = None,
    lineage_of: Callable[[int], list[str]] = lineage,
) -> GpuState:
    """`engine_vram` (Ollama's own figure) is only used when the tool reports no Ollama process."""
    read, default_run = READERS[vendor]
    tool = TOOLS[vendor]
    try:
        card, procs = read(card_name, run or default_run)
    except (OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as exc:
        return GpuState(False, f"{tool} illisible : {exc}", vendor)

    engine_procs, others = [], set()
    for p in procs:
        names = lineage_of(p.pid) or [p.name]
        if ENGINE_PROCESS in names:
            engine_procs.append(p)
        else:
            others.add(names[0])
    if others:
        return GpuState(False, f"GPU utilisé par : {', '.join(sorted(others))}", vendor, card.name)

    held = sum(p.vram for p in engine_procs) if engine_procs else engine_vram
    available = card.vram_total - card.vram_used + held
    if available < min_free_vram_mb * MB:
        return GpuState(False, f"VRAM disponible insuffisante sur {card.name} : {available // MB} Mo", vendor, card.name)

    if card.use_pct > max_gpu_use:
        return GpuState(False, f"GPU occupé à {card.use_pct} % sur {card.name}", vendor, card.name)

    return GpuState(True, f"{card.name} libre, {available // MB} Mo disponibles", vendor, card.name)
