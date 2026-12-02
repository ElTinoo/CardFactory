"""Configuration read from environment variables.

Every data path is configurable (see .env.example).
The defaults target a local development directory (`./data`, ignored by Git).
"""

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from app.auth.passwords import parse_hash


class Settings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore")

    app_db_path: Path = Path("data/app/app.db")
    app_collection_dir: Path = Path("data/app/collection")
    files_dir: Path = Path("data/files")
    sync_base: Path = Path("data/sync")

    # SQLite journal mode. WAL by default; DELETE remains possible if the
    # filesystem (e.g. virtiofs) turns out not to support WAL's shared memory.
    app_db_journal_mode: Literal["WAL", "DELETE"] = "WAL"

    # Shared secret for the worker API. SecretStr keeps it out of reprs and logs.
    worker_token: SecretStr | None = None

    # Web UI password, as produced by `python -m app.cli hash-password`.
    # Without it, the web UI and its API stay closed (503).
    app_password_hash: SecretStr | None = None
    # Sessions expire after this much inactivity, and in any case after session_max_days.
    session_idle_hours: int = Field(default=24, gt=0)
    session_max_days: int = Field(default=7, gt=0)
    # Only false for tests over plain http (browsers accept Secure cookies on localhost).
    session_cookie_secure: bool = True

    # Documents (docs/design.md §7).
    max_upload_mb: int = Field(default=100, gt=0)
    max_pages: int = Field(default=500, gt=0)
    # Chunk size for generation; a document may override it when re-extracted.
    chunk_target_tokens: int = Field(default=1500, ge=200, le=100_000)
    # The extraction runs in a child process: memory (0 = no limit) and time limits.
    extract_max_memory_mb: int = Field(default=1024, ge=0)
    extract_timeout: int = Field(default=300, gt=0)
    # Original PDFs are deleted this long after their cards reached Anki (docs/design.md §9).
    purge_after_days: int = Field(default=30, ge=1, le=3650)
    # Background extraction thread (disabled in some tests to drive it by hand).
    extractor_enabled: bool = True
    # Hourly maintenance thread (purge of original PDFs, docs/design.md §9).
    maintenance_enabled: bool = True
    log_level: Literal["DEBUG", "INFO", "WARNING", "ERROR"] = "INFO"

    # Anki sync server the app syncs its collection copy with (same account as SYNC_USER1).
    anki_sync_endpoint: str | None = None
    anki_sync_username: str | None = None
    anki_sync_password: SecretStr | None = None
    # Sync once at startup (downloads the collection the first time).
    anki_sync_on_startup: bool = True

    # Card generation (docs/design.md §7).
    generation_model: str = "qwen3.8:latest"
    generation_max_ctx: int = Field(default=32768, ge=4096)
    generation_max_tokens: int = Field(default=4096, gt=0)  # passes without thinking
    generation_think_max_tokens: int = Field(default=8192, gt=0)  # thinking counts as output
    # Similar cards flagged during the review (app/similar.py); needs the embedding model on the worker.
    similar_cards: Literal["on", "off"] = "on"
    similar_threshold: int = Field(default=92, ge=50, le=100)  # %
    embedding_model: str = Field(default="qwen3-embedding:4b", min_length=1, max_length=200)
    profiles_dir: Path = Path(__file__).resolve().parents[2] / "profiles"
    # Profile preselected in the UI (its name); None: the first one.
    default_profile: str | None = Field(default=None, max_length=64)
    # Development tools only (generate-preview, eval-run): they call the engine directly.
    ollama_url: str = "http://127.0.0.1:11434"

    # Engine the worker relays to; leased requests are translated for it.
    worker_engine: Literal["ollama"] = "ollama"

    # Worker settings sent with each heartbeat answer (None: the worker's own default).
    # A value pinned in the worker's worker.env wins (docs/design.md §6).
    worker_gpu_check: Literal["auto", "amd", "nvidia", "off"] | None = None
    worker_gpu_card: str | None = Field(default=None, max_length=50)
    worker_min_free_vram_mb: int | None = Field(default=None, ge=0, le=1_000_000)
    worker_max_gpu_use: int | None = Field(default=None, ge=0, le=100)
    worker_poll_interval: int | None = Field(default=None, ge=5, le=3600)

    # Job queue rules (docs/design.md §6).
    lease_seconds: int = Field(default=600, gt=0)
    max_attempts: int = Field(default=3, gt=0)

    @field_validator("app_password_hash")
    @classmethod
    def _check_password_hash(cls, value: SecretStr | None) -> SecretStr | None:
        if value is None or not value.get_secret_value().strip():
            return None
        parse_hash(value.get_secret_value())  # fail at startup on a malformed hash
        return value

    @field_validator("anki_sync_endpoint")
    @classmethod
    def _endpoint_slash(cls, value: str | None) -> str | None:
        if value is None or not value.strip():
            return None
        return value.strip().rstrip("/") + "/"  # the anki client expects a trailing slash

    def anki_sync_password_value(self) -> str:
        return self.anki_sync_password.get_secret_value() if self.anki_sync_password else ""

    def password_hash_value(self) -> str:
        return self.app_password_hash.get_secret_value().strip() if self.app_password_hash else ""

    def worker_token_value(self) -> str:
        """The configured token, or "" when the worker API must stay disabled."""
        return self.worker_token.get_secret_value() if self.worker_token else ""


@lru_cache
def get_settings() -> Settings:
    return Settings()
