from pathlib import Path

import pytest

from cardfactory_worker import gpu

FIXTURES = Path(__file__).parent / "fixtures"
# Captured on a test machine: card0 = RX 7900 XTX (24 GiB), card1 = integrated GPU (512 MiB).
MEMINFO = (FIXTURES / "rocm_smi_meminfo_7900xtx.txt").read_text()
PIDS_EMPTY = (FIXTURES / "rocm_smi_pids_empty_7900xtx.txt").read_text()
# Captured with qwen3.8 loaded by Ollama 0.33.1: the GPU process is
# llama-server (PID 12730), a child of the ollama daemon (PID 12518).
MEMINFO_LOADED = (FIXTURES / "rocm_smi_meminfo_ollama_7900xtx.txt").read_text()
PIDS_OLLAMA = (FIXTURES / "rocm_smi_pids_ollama_7900xtx.txt").read_text()
PIDS_BUSY = (
    "WARNING: AMD GPU device(s) is/are in a low-power state.\n"
    '{"system": {"PID12730": "llama-server, 1, 19014791168, 0, 22369620",'
    ' "PID5151": "python3, 1, 2000000000, 0, unknown"}}'
)
LINEAGES = {12730: ["llama-server", "ollama"], 5151: ["python3", "bash", "systemd"]}
MB = gpu.MB


def runner(meminfo=MEMINFO, pids=PIDS_EMPTY):
    def run(args):
        return pids if "--showpids" in args else meminfo

    return run


def test_parse_cards_from_a_real_capture():
    cards = gpu.parse_cards(MEMINFO)
    assert set(cards) == {"card0", "card1"}
    assert cards["card0"].vram_total == 25753026560
    assert cards["card0"].use_pct == 1


def test_parse_cards_ignores_leading_warning():
    assert "card0" in gpu.parse_cards("WARNING: low-power state\n\n" + MEMINFO)


@pytest.mark.parametrize("text", ["", "WARNING: No JSON data to report\n", "{}"])
def test_parse_cards_rejects_empty(text):
    with pytest.raises(ValueError):
        gpu.parse_cards(text)


def test_parse_pids():
    assert gpu.parse_pids(PIDS_EMPTY) == []
    assert gpu.parse_pids("WARNING: No JSON data to report\n") == []
    assert gpu.parse_pids(PIDS_OLLAMA) == [gpu.GpuProcess(12730, "llama-server", 19014791168)]
    assert gpu.parse_pids(PIDS_BUSY)[1] == gpu.GpuProcess(5151, "python3", 2000000000)


def test_lineage():
    table = {12730: ("llama-server", 12518), 12518: ("ollama", 1)}
    assert gpu.lineage(12730, stat=lambda pid: table[pid]) == ["llama-server", "ollama"]

    def gone(pid):
        raise FileNotFoundError(pid)

    assert gpu.lineage(999, stat=gone) == []


def test_lineage_of_this_process_reads_proc():
    import os

    names = gpu.lineage(os.getpid())
    assert names[0] == Path(f"/proc/{os.getpid()}/comm").read_text().strip()
    assert len(names) > 1  # ancestors are walked


def test_pick_card_defaults_to_largest_vram():
    cards = gpu.parse_cards(MEMINFO)
    assert gpu.pick_card(cards, None).name == "card0"
    assert gpu.pick_card(cards, "card1").name == "card1"
    with pytest.raises(ValueError, match="card7"):
        gpu.pick_card(cards, "card7")


def check(run, engine_vram=0, min_free=20000, max_use=30, card=None):
    return gpu.check(
        card_name=card,
        min_free_vram_mb=min_free,
        max_gpu_use=max_use,
        engine_vram=engine_vram,
        run=run,
        lineage_of=lambda pid: LINEAGES.get(pid, []),
    )


def test_free_on_an_idle_machine():
    state = check(runner())
    assert state.free, state.reason


def test_other_compute_process_makes_gpu_busy():
    state = check(runner(meminfo=MEMINFO_LOADED, pids=PIDS_BUSY))
    assert not state.free
    assert "python3" in state.reason and "llama-server" not in state.reason


def test_ollama_child_process_is_not_busy():
    # Real capture: 20.1 GB used, 19.0 GB of it by Ollama's llama-server.
    state = check(runner(meminfo=MEMINFO_LOADED, pids=PIDS_OLLAMA), engine_vram=17278099782)
    assert state.free, state.reason
    available = 25753026560 - int(gpu.parse_cards(MEMINFO_LOADED)["card0"].vram_used) + 19014791168
    assert f"{available // MB} Mo" in state.reason


def test_standalone_llama_server_is_not_ollama():
    pids = '{"system": {"PID777": "llama-server, 1, 5000000000, 0, 1"}}'
    state = gpu.check(
        card_name=None,
        min_free_vram_mb=1000,
        max_gpu_use=30,
        engine_vram=0,
        run=runner(pids=pids),
        lineage_of=lambda pid: ["llama-server", "bash"],
    )
    assert not state.free


def test_unknown_lineage_falls_back_to_reported_name():
    pids = '{"system": {"PID4242": "ollama, 1, 1000, 0, unknown"}}'
    assert check(runner(pids=pids)).free  # process vanished: rocm-smi's name is used


def meminfo(used_mb, use_pct=0):
    return (
        f'{{"card0": {{"GPU use (%)": "{use_pct}", "VRAM Total Memory (B)": "{24560 * MB}",'
        f' "VRAM Total Used Memory (B)": "{used_mb * MB}"}}}}'
    )


def test_low_vram_makes_gpu_busy():
    state = check(runner(meminfo=meminfo(used_mb=8000)))  # e.g. a game holding 8 GB
    assert not state.free
    assert "VRAM" in state.reason


def test_vram_held_by_ollama_counts_as_available():
    # 18 GB used, all of it by Ollama's loaded model.
    assert check(runner(meminfo=meminfo(used_mb=18000)), engine_vram=18000 * MB).free


def test_high_gpu_use_makes_gpu_busy():
    state = check(runner(meminfo=meminfo(used_mb=1000, use_pct=95)))
    assert not state.free
    assert "95" in state.reason


def test_rocm_smi_failure_fails_closed():
    def broken(args):
        raise FileNotFoundError("rocm-smi")

    state = check(broken)
    assert not state.free
    assert "rocm-smi" in state.reason


def test_unknown_card_fails_closed():
    assert not check(runner(), card="card9").free
