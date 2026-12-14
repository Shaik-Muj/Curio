"""Application settings. This is the only module that reads environment variables / `.env`."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Literal

from pydantic import Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict

PROJECT_ROOT = Path(__file__).resolve().parents[2]
# The "Save to Kipple" extension's ID, fixed by the "key" in extension/manifest.json (D47).
EXTENSION_ID = "nkkmajhickpjfhoooijhfmdfkhfdfcmk"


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
    # Pacing between YouTube videos, so caption downloads don't get blocked (D33). The long pause
    # must stay under the worker's 15-minute stale-job limit, because the job is held meanwhile.
    youtube_gap_seconds: float = Field(default=30.0, ge=0)
    youtube_pause_every: int = Field(default=10, ge=0)  # 0 = never take the long pause
    youtube_pause_seconds: float = Field(default=600.0, ge=0, le=600)
    worker_poll_seconds: float = 2.0
    prompts_dir: Path = PROJECT_ROOT / "prompts"

    # --- Phase 3: topic clustering (SPEC §12) ---
    cluster_min_size: int = Field(default=4, ge=2)  # smallest allowed pile
    cluster_min_samples: int = Field(default=1, ge=1)  # higher = stricter, more left ungrouped
    cluster_selection: Literal["eom", "leaf"] = "leaf"  # eom: few broad piles; leaf: finer ones
    cluster_umap_dims: int = Field(default=0, ge=0)  # 0 = no UMAP
    cluster_umap_neighbors: int = Field(default=5, ge=2)
    cluster_seed: int = Field(default=42, ge=0)  # UMAP's starting point: same seed, same piles

    # --- Phase 4: topic briefs (SPEC §12, D42): Groq's free plan ---
    groq_api_key: SecretStr | None = None
    brief_model: str = "openai/gpt-oss-120b"
    brief_effort: Literal["low", "medium", "high"] = "medium"  # how hard the model thinks
    # Room for the model's thinking plus the answer. The free plan allows 8,000 tokens a minute,
    # question and answer together, so this stays well below that.
    brief_max_tokens: int = Field(default=4096, ge=256)
    brief_max_items: int = Field(default=25, ge=2)  # a topic's most typical items sent per brief
    brief_min_new: int = Field(default=3, ge=1)  # rewrite a brief once this many items joined

    # --- Phase 6: the "Save to Kipple" Chrome extension (D46, D47) ---
    # Chrome extensions allowed to save through POST /api/save (a JSON list in .env).
    extension_ids: list[str] = Field(default_factory=lambda: [EXTENSION_ID])


@lru_cache
def get_settings() -> Settings:
    return Settings()  # type: ignore[call-arg]  # values come from the environment
