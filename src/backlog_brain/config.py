"""Application settings. This is the only module that reads environment variables / `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path

from pydantic import SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        # The repo-root .env first, then one in the current directory (later files win).
        env_file=(PROJECT_ROOT / ".env", Path(".env")),
        env_file_encoding="utf-8",
        extra="ignore",
    )

    database_url: str
    test_database_url: str | None = None
    api_host: str = "127.0.0.1"
    api_port: int = 8000
    log_level: str = "INFO"

    # --- Phase 2: enrichment (SPEC §12) ---
    # Optional: without it the SDK falls back to ANTHROPIC_AUTH_TOKEN / an `ant auth login` profile.
    anthropic_api_key: SecretStr | None = None
    enrich_model: str = "claude-haiku-5-5"
    enrich_effort: str = "low"  # low | medium | high | xhigh | max
    enrich_max_tokens: int = 4096  # room for adaptive thinking + the JSON answer
    # Content beyond this many characters is cut (and marked) before it is sent to Claude.
    # 300k chars is ~75k tokens: below the 100k-token line where Haiku 5.5's price rises.
    enrich_max_chars: int = 300_000
    embedding_model: str = "BAAI/bge-small-en-v1.5"
    embed_content_chars: int = 2_000
    fetch_timeout_seconds: float = 20.0
    fetch_max_bytes: int = 5_000_000
    worker_poll_seconds: float = 2.0
    prompts_dir: Path = PROJECT_ROOT / "prompts"


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
