"""App-side cloud budget: permanent rolling window + legacy fixed defaults."""

from __future__ import annotations

import json
import math
import time
from pathlib import Path

import pytest

import core.api_budget as api_budget
from core.config import Settings
from core.deps import Deps


def test_settings_accepts_rolling_budget_env(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("LLM_BUDGET_MAX_REQUESTS", "300")
    monkeypatch.setenv("LLM_BUDGET_MAX_INPUT_TOKENS", "10000000")
    monkeypatch.setenv("LLM_BUDGET_MAX_OUTPUT_TOKENS", "500000")
    monkeypatch.setenv("LLM_BUDGET_MAX_COST_USD", "1")
    monkeypatch.setenv("LLM_BUDGET_ROLLING_WINDOW_SECONDS", "86400")
    monkeypatch.setenv("LLM_BUDGET_STATE_PATH", str(tmp_path / "ledger.json"))

    settings = Settings(_env_file=None)

    assert settings.llm_budget_max_requests == 300
    assert settings.llm_budget_max_input_tokens == 10_000_000
    assert settings.llm_budget_max_output_tokens == 500_000
    assert settings.llm_budget_max_cost_usd == 1.0
    assert settings.llm_budget_rolling_window_seconds == 86400.0


def test_cloud_budget_uses_permanent_rolling_window(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    base = time.time()
    now = [base]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "budget.json"
    settings = Settings(
        _env_file=None,
        llm_allow_cloud=True,
        llm_model_cloud="qwen3.7-flash",
        llm_budget_max_requests=300,
        llm_budget_max_input_tokens=10_000_000,
        llm_budget_max_output_tokens=500_000,
        llm_budget_max_cost_usd=1.0,
        llm_budget_rolling_window_seconds=86_400.0,
        llm_budget_state_path=str(state),
    )

    budget = Deps._cloud_budget(settings)

    assert budget is not None
    assert budget.max_requests == 300
    assert budget.max_input_tokens == 10_000_000
    assert budget.max_output_tokens == 500_000
    assert budget.max_cost_usd == 1.0
    assert budget.rolling_window_seconds == 86_400.0
    assert budget.expired is False
    assert budget._expires_epoch is None

    budget.verify_ledger()
    assert state.exists()
    marker = state.with_suffix(".auth.json")
    assert marker.exists()
    persisted = json.loads(state.read_text(encoding="utf-8"))
    assert persisted["rolling_window_seconds"] == 86_400.0
    assert persisted["expires_epoch"] is None
    assert json.loads(marker.read_text(encoding="utf-8"))["rolling_window_seconds"] == 86_400.0

    # Move beyond 24h: a conflicting fixed expiry (default 10 minutes) would
    # have expired long ago; the rolling budget must remain valid.
    now[0] = base + 86_400.0 + 3_600.0
    assert budget.expired is False
    assert budget._expires_epoch is None
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=100, max_output_tokens=1_000)
    assert reservation.number == 1
    assert budget.used_requests == 1

    # A fresh app-side budget over the same ledger also stays non-expiring.
    reloaded = Deps._cloud_budget(settings)
    assert reloaded is not None
    assert reloaded.expired is False
    assert reloaded._expires_epoch is None
    assert reloaded.used_requests == 1


def test_default_settings_keep_legacy_fixed_budget(tmp_path: Path) -> None:
    defaults = Settings(_env_file=None)

    assert defaults.llm_budget_rolling_window_seconds == 0.0
    assert defaults.llm_budget_max_input_tokens == 100_000
    assert defaults.llm_budget_max_output_tokens == 4_000
    assert defaults.llm_budget_max_requests == 3
    assert defaults.llm_budget_max_cost_usd == 0.01
    assert defaults.llm_budget_minutes == 10.0

    fixed = Deps._cloud_budget(
        Settings(
            _env_file=None,
            llm_allow_cloud=True,
            llm_model_cloud="qwen3.7-flash",
            llm_budget_state_path=str(tmp_path / "fixed.json"),
        )
    )

    assert fixed is not None
    assert fixed.rolling_window_seconds is None
    assert fixed.max_input_tokens == 100_000
    assert fixed.max_output_tokens == 4_000
    assert fixed.deadline_seconds == 600.0
    assert fixed._expires_epoch is not None
    assert math.isfinite(fixed._expires_epoch)
    assert fixed.expired is False


def test_fixed_budget_still_uses_configured_token_limits(tmp_path: Path) -> None:
    budget = Deps._cloud_budget(
        Settings(
            _env_file=None,
            llm_allow_cloud=True,
            llm_model_cloud="qwen3.7-flash",
            llm_budget_max_requests=7,
            llm_budget_max_input_tokens=12_345,
            llm_budget_max_output_tokens=2_345,
            llm_budget_max_cost_usd=0.5,
            llm_budget_minutes=5.0,
            llm_budget_state_path=str(tmp_path / "fixed.json"),
        )
    )

    assert budget is not None
    assert budget.rolling_window_seconds is None
    assert budget.max_requests == 7
    assert budget.max_input_tokens == 12_345
    assert budget.max_output_tokens == 2_345
    assert budget.max_cost_usd == 0.5
    assert budget.deadline_seconds == 300.0
