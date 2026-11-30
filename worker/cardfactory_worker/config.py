"""Worker configuration, read from environment variables."""

import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass, field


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
    lease_kinds: tuple[str, ...] = ("generate", "ocr")
    engine_timeout: float = 900.0
    server_timeout: float = 30.0
    # auto (the installed tool), amd, nvidia, or off
    gpu_check: str = "auto"
    gpu_card: str | None = None
    min_free_vram_mb: int = 20000
    max_gpu_use: int = 30
    ca_bundle: str | None = None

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
        kinds = tuple(k.strip() for k in (get("LEASE_KINDS") or "generate,ocr").split(",") if k.strip())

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
        )
