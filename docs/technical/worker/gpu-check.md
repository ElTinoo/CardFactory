---
title: GPU check
tags: [worker, gpu]
sources: [worker/cardfactory_worker/gpu.py, worker/cardfactory_worker/main.py, worker/tests/test_gpu.py, worker/tests/fixtures/]
updated: 2026-11-30
---

# GPU check (AMD `rocm-smi`, NVIDIA `nvidia-smi`)

`gpu.check(vendor, card_name, min_free_vram_mb, max_gpu_use, engine_vram, run, lineage_of)` →
`GpuState(free, reason, vendor, card)`. The vendor comes from `GPU_CHECK`: `amd`, `nvidia`, `off`, or `auto` (default:
`detect()` picks the vendor whose tool is installed, AMD first; none → the worker logs an error at start and takes no
job until `GPU_CHECK=off`). `main.resolve_vendor` does this once at start. The state (vendor, card, reason when busy)
goes to the server with each heartbeat and is shown in the UI.
The worker leases nothing unless the card is free. **Fail closed**: any error reading the tool means busy.

## Inputs — AMD (`read_amd`)
- `rocm-smi --showmeminfo vram --showuse --json` → `parse_cards`: `Card(name, vram_total, vram_used, use_pct)` per
  `cardN` (warnings printed before the JSON are skipped by `_json_part`).
- `rocm-smi --showpids --json` → `parse_pids`: `GpuProcess(pid, name, vram)` (values "name, gpu count, vram, …");
  no JSON means no process.
- `pick_card`: `GPU_CARD` if set (unknown → error), else the card with the most VRAM (a desktop may also have an
  integrated GPU).

## Inputs — NVIDIA (`read_nvidia`)
- `nvidia-smi --query-gpu=index,uuid,name,memory.total,memory.used,utilization.gpu --format=csv,noheader,nounits`
  → `parse_nvidia_cards`: one `Card` per index (MiB → bytes); a utilization of `[N/A]` counts as 0 (the process and
  VRAM rules still apply).
- `nvidia-smi --query-compute-apps=pid,process_name,used_memory,gpu_uuid --format=csv,noheader,nounits`
  → `parse_nvidia_apps`; only the processes of the checked card (by uuid) count. Like `--showpids`, it lists compute
  processes only.
- `GPU_CARD` is the index (`0`, `1`…); default: the card with the most VRAM.

## Rules (in order, both vendors)
1. **Other compute process** → busy ("GPU utilisé par : …"). A process counts as the engine when it **or one of its
   ancestors** is named `ollama` (`lineage` walks `/proc/<pid>/stat`): Ollama ≥ 0.33 runs models in a
   `llama-server` child.
2. **Available VRAM** = total − used + VRAM held by the engine (from `rocm-smi`'s per-process figures, else Ollama's
   `/api/ps` figure) must be ≥ `MIN_FREE_VRAM_MB`. A loaded model therefore does not make the card "busy".
3. **GPU use** ≤ `MAX_GPU_USE` %. Rules 2 and 3 exist because `--showpids` only sees compute (KFD) processes: games
   and the desktop use graphics APIs and are invisible there.

## AMD tests
`worker/tests/test_gpu.py` replays real captures (`fixtures/rocm_smi_*_7900xtx.txt`: an RX 7900 XTX plus an
integrated GPU, idle and with a model loaded) through injected `run` and `lineage_of`.

## NVIDIA tests
NVIDIA tests use synthetic samples in the documented CSV format (`fixtures/nvidia_smi_*_synthetic.txt`), not captures
from a real machine: replace them with real captures when one is available.
