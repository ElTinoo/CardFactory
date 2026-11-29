---
title: GPU check
tags: [worker, gpu]
sources: [worker/cardfactory_worker/gpu.py, worker/tests/test_gpu.py, worker/tests/fixtures/]
updated: 2026-11-30
---

# GPU check (`rocm-smi`, AMD)

`gpu.check(card_name, min_free_vram_mb, max_gpu_use, engine_vram, run, lineage_of)` → `GpuState(free, reason)`.
The worker leases nothing unless the card is free. **Fail closed**: any error reading `rocm-smi` means busy.

## Inputs
- `rocm-smi --showmeminfo vram --showuse --json` → `parse_cards`: `Card(name, vram_total, vram_used, use_pct)` per
  `cardN` (warnings printed before the JSON are skipped by `_json_part`).
- `rocm-smi --showpids --json` → `parse_pids`: `GpuProcess(pid, name, vram)` (values "name, gpu count, vram, …");
  no JSON means no process.
- `pick_card`: `GPU_CARD` if set (unknown → error), else the card with the most VRAM (a desktop may also have an
  integrated GPU).

## Rules (in order)
1. **Other compute process** → busy ("GPU utilisé par : …"). A process counts as the engine when it **or one of its
   ancestors** is named `ollama` (`lineage` walks `/proc/<pid>/stat`): Ollama ≥ 0.33 runs models in a
   `llama-server` child.
2. **Available VRAM** = total − used + VRAM held by the engine (from `rocm-smi`'s per-process figures, else Ollama's
   `/api/ps` figure) must be ≥ `MIN_FREE_VRAM_MB`. A loaded model therefore does not make the card "busy".
3. **GPU use** ≤ `MAX_GPU_USE` %. Rules 2 and 3 exist because `--showpids` only sees compute (KFD) processes: games
   and the desktop use graphics APIs and are invisible there.

## Tests
`worker/tests/test_gpu.py` replays real captures (`fixtures/rocm_smi_*_7900xtx.txt`: an RX 7900 XTX plus an
integrated GPU, idle and with a model loaded) through injected `run` and `lineage_of`.

## Other vendors
Not supported yet: set `GPU_CHECK=off`. An NVIDIA check (`nvidia-smi --query-compute-apps`, `--query-gpu`) is on
the roadmap; it should follow the same three rules and the same fail-closed behaviour.
