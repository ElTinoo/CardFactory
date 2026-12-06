"""Worker configuration, read from environment variables."""

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field, replace
from typing import Any

# Settings the server may send with each heartbeat answer (the settings page), with their environment variable.
# A value set in this machine's environment is "pinned": it wins over the server.
REMOTE = {"gpu_check": "GPU_CHECK", "gpu_card": "GPU_CARD", "min_free_vram_mb": "MIN_FREE_VRAM_MB",
          "max_gpu_use": "MAX_GPU_USE", "poll_interval": "POLL_INTERVAL"}
GPU_CHECKS = ("auto", "amd", "nvidia", "off")
MAX_SERVERS = 9  # CARDFACTORY_URL, then CARDFACTORY_URL_2 … CARDFACTORY_URL_9


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class Config:
    server_url: str
    token: str = field(repr=False)
    worker_id: str
    engine_url: str = "http://127.0.0.1:11434"
    poll_interval: float = 30.0
    lease_max: int = 1
    lease_kinds: tuple[str, ...] = ("generate", "ocr", "embed")
    engine_timeout: float = 900.0
    server_timeout: float = 30.0
    # auto (the installed tool), amd, nvidia, or off
    gpu_check: str = "auto"
    gpu_card: str | None = None
    min_free_vram_mb: int = 20000
    max_gpu_use: int = 30
    ca_bundle: str | None = None
    pinned: frozenset[str] = frozenset()
    # Other servers served when the first one has nothing to do, in this order: ((url, token), …).
    more_servers: tuple[tuple[str, str], ...] = field(default=(), repr=False)

    @property
    def servers(self) -> tuple[tuple[str, str], ...]:
        """Every server, by priority: the first one is asked for work first, and its settings apply."""
        return ((self.server_url, self.token), *self.more_servers)

    def with_remote(self, remote: Any) -> "Config":
        """This configuration with the server's settings applied, except the pinned ones.

        Called on the environment configuration each time, so a setting removed on the server goes back to
        the local value. Invalid values are ignored (the server validates them; this is a second guard)."""
        if not isinstance(remote, dict):
            return self
        updates: dict[str, Any] = {}
        for key, value in remote.items():
            if key not in REMOTE or key in self.pinned:
                continue
            if key == "gpu_check" and value in GPU_CHECKS:
                updates[key] = value
            elif key == "gpu_card" and (value is None or (isinstance(value, str) and len(value) <= 50)):
                updates[key] = value or None
            elif key in ("min_free_vram_mb", "max_gpu_use") and isinstance(value, int) and value >= 0:
                updates[key] = value
            elif key == "poll_interval" and isinstance(value, (int, float)) and 5 <= value <= 3600:
                updates[key] = float(value)
        return replace(self, **updates) if updates else self

    def remote_view(self) -> dict[str, Any]:
        """Reported to the server: the settings in force and which ones this machine pins."""
        return {"pinned": sorted(self.pinned), "effective": {k: getattr(self, k) for k in REMOTE}}

    @classmethod
    def from_env(cls, env: Mapping[str, str] = os.environ) -> "Config":
        def get(name: str) -> str | None:
            value = env.get(name, "").strip()
            return value or None

        server_url = get("CARDFACTORY_URL")
        token = get("WORKER_TOKEN")
        if not server_url:
            raise ConfigError("CARDFACTORY_URL is required")
        if not token:
            raise ConfigError("WORKER_TOKEN is required")

        more = []
        for n in range(2, MAX_SERVERS + 1):
            url, tok = get(f"CARDFACTORY_URL_{n}"), get(f"WORKER_TOKEN_{n}")
            if bool(url) != bool(tok):
                raise ConfigError(f"CARDFACTORY_URL_{n} and WORKER_TOKEN_{n} go together")
            if url:
                more.append((url.rstrip("/"), tok))

        def num(name: str, kind: type, default):
            raw = get(name)
            if raw is None:
                return default
            try:
                value = kind(raw)
            except ValueError:
                raise ConfigError(f"{name} must be a number, got {raw!r}") from None
            if value < 0:
                raise ConfigError(f"{name} must be positive")
            return value

        gpu_check = (get("GPU_CHECK") or "auto").lower()
        gpu_check = {"on": "auto"}.get(gpu_check, gpu_check)  # "on" was the only value before NVIDIA support
        if gpu_check not in {"auto", "amd", "nvidia", "off"}:
            raise ConfigError("GPU_CHECK must be auto, amd, nvidia or off")
        kinds = tuple(k.strip() for k in (get("LEASE_KINDS") or "generate,ocr,embed").split(",") if k.strip())

        return cls(
            server_url=server_url.rstrip("/"),
            token=token,
            worker_id=get("WORKER_ID") or socket.gethostname(),
            engine_url=(get("ENGINE_URL") or cls.engine_url).rstrip("/"),
            poll_interval=num("POLL_INTERVAL", float, cls.poll_interval),
            lease_max=max(1, num("LEASE_MAX", int, cls.lease_max)),
            lease_kinds=kinds,
            engine_timeout=num("ENGINE_TIMEOUT", float, cls.engine_timeout),
            server_timeout=num("SERVER_TIMEOUT", float, cls.server_timeout),
            gpu_check=gpu_check,
            gpu_card=get("GPU_CARD"),
            min_free_vram_mb=num("MIN_FREE_VRAM_MB", int, cls.min_free_vram_mb),
            max_gpu_use=num("MAX_GPU_USE", int, cls.max_gpu_use),
            ca_bundle=get("CA_BUNDLE"),
            pinned=frozenset(k for k, name in REMOTE.items() if get(name) is not None),
            more_servers=tuple(more),
        )
