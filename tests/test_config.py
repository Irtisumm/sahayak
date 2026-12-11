"""Unit tests for core.config.Settings."""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from core.config import Settings

# Environment variables read by Settings that could otherwise leak between tests.
_ENV_KEYS = [
    "APP_ENV",
    "DATABASE_URL",
    "REDIS_URL",
    "WHATSAPP_MODE",
    "OWNER_TELEGRAM_ID",
    "MAX_TASK_ITERATIONS",
    "MAX_TASK_SECONDS",
    "DAILY_TOKEN_BUDGET",
]


def test_defaults_match_dotenv_example(monkeypatch: pytest.MonkeyPatch) -> None:
    for key in _ENV_KEYS:
        monkeypatch.delenv(key, raising=False)

    settings = Settings(_env_file=None)

    assert settings.app_env == "dev"
    assert settings.whatsapp_mode == "disabled"
    assert settings.max_task_iterations == 15
    assert settings.max_task_seconds == 600
    assert settings.daily_token_budget == 2_000_000
    assert settings.log_level == "INFO"
    assert settings.log_json is True


def test_environment_overrides_defaults(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_TASK_SECONDS", "900")
    monkeypatch.setenv("OWNER_TELEGRAM_ID", "123456789")

    settings = Settings(_env_file=None)

    assert settings.max_task_seconds == 900
    assert settings.owner_telegram_id == "123456789"


def test_iterations_rejects_zero(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MAX_TASK_ITERATIONS", "0")

    with pytest.raises(ValidationError):
        Settings(_env_file=None)
