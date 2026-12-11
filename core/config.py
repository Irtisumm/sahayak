"""Application settings, loaded from the environment / a local ``.env`` file.

Source of truth: ``PROJECT_PLAN.md`` section 9.4. Every field maps to an entry in
``.env.example`` and can be overridden by an upper-cased environment variable of
the same name (pydantic-settings is case-insensitive by default).
"""

from __future__ import annotations

from functools import lru_cache

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    """Runtime configuration for Sahayak."""

    model_config = SettingsConfigDict(
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
        case_sensitive=False,
    )

    app_env: str = "dev"

    # Service connections. Hosts reference docker-compose service names; for
    # host-local development override DATABASE_URL/REDIS_URL with localhost.
    database_url: str = "postgresql+asyncpg://sahayak:sahayak@postgres:5432/sahayak"
    redis_url: str = "redis://redis:6379/0"

    # Telegram (primary channel).
    telegram_bot_token: str = ""
    telegram_webhook_secret: str = ""
    owner_telegram_id: str = ""

    # WhatsApp (disabled | cloud | baileys).
    whatsapp_mode: str = "disabled"
    whatsapp_token: str = ""
    whatsapp_app_secret: str = ""
    whatsapp_verify_token: str = ""

    # Model / security secrets.
    openrouter_api_key: str = ""
    master_encryption_key: str = ""
    jwt_secret: str = ""

    # Agent guardrails (runtime budgets, not authorization).
    max_task_iterations: int = Field(default=15, ge=1)
    max_task_seconds: int = Field(default=600, ge=1)
    daily_token_budget: int = Field(default=2_000_000, ge=1)

    # Observability.
    log_level: str = "INFO"
    log_json: bool = True


@lru_cache
def get_settings() -> Settings:
    """Return a cached :class:`Settings` instance (env is read once per process)."""
    return Settings()
