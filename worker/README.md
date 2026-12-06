# CardFactory worker

A small program that runs on the GPU machine. It fetches LLM requests already prepared by the server,
sends them as they are to the local engine (Ollama) and returns the raw response.
It knows nothing about Anki, prompts or note types. It opens no port: it contacts the server.

Python standard library only (3.12+), no dependency.

## How it works

Each round:
1. **heartbeat**: version, GPU state, models available in Ollama;
2. **GPU check** (`rocm-smi` for AMD, `nvidia-smi` for NVIDIA); if the card is busy, no job is taken;
3. **lease** of a job for the available models;
4. **relay** of the request to Ollama (only the inference endpoints `/api/chat`, `/api/generate` and `/api/embed` are allowed);
5. **report**: `result` on success, `fail` otherwise;
6. a `POLL_INTERVAL` second pause if there was nothing to do.

The GPU is considered free if:
- no ROCm compute process other than Ollama uses the card;
- the available VRAM exceeds `MIN_FREE_VRAM_MB` (VRAM already held by Ollama counts as available);
- GPU use stays below `MAX_GPU_USE` %.

`rocm-smi --showpids` only sees compute programs: a game or the desktop do not show up,
hence the last two criteria. If `rocm-smi` is unreadable, the card is considered busy.
By default the checked card is the one with the most VRAM (`GPU_CARD` to choose it).

**AMD (ROCm) and NVIDIA GPUs are checked**, with the same rules; `GPU_CHECK=auto` (default) uses the tool that is
installed. Without either tool, set `GPU_CHECK=off`: the worker then takes jobs whenever the engine answers.
The reason a card is busy ("GPU utilisé par : steam") is shown in the UI (the "Worker" pill at the top).

## Install (systemd user service)

```sh
python3 -m venv ~/.local/share/cardfactory-worker/venv
~/.local/share/cardfactory-worker/venv/bin/pip install ./worker

install -d -m 700 ~/.config/cardfactory
install -m 600 worker/worker.env.example ~/.config/cardfactory/worker.env
$EDITOR ~/.config/cardfactory/worker.env      # CARDFACTORY_URL, WORKER_TOKEN

install -D -m 644 worker/systemd/cardfactory-worker.service ~/.config/systemd/user/cardfactory-worker.service
systemctl --user daemon-reload
systemctl --user enable --now cardfactory-worker
journalctl --user -u cardfactory-worker -f
```

One worker can serve several servers (say a shared one, then a test instance on this machine):
`CARDFACTORY_URL_2` and `WORKER_TOKEN_2` (up to `_9`) in `worker.env`. Work is asked of them in this order, so a server
gets the GPU only when the ones before have nothing to do; a job under way always finishes first. The settings sent by
the first server apply.

The service starts at login. Logs contain job numbers, durations and errors, never the token, prompts or responses.

## Development

```sh
cd worker
python3 -m venv .venv && .venv/bin/pip install -e '.[dev]'
.venv/bin/pytest
# manual run
CARDFACTORY_URL=http://127.0.0.1:8000 WORKER_TOKEN=dev-secret .venv/bin/cardfactory-worker
```
