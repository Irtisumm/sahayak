"""Trial-only rolling budget cap and activation tests (synthetic temp paths)."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType

import pytest

from core.api_budget import PRICES, RequestBudget

ROOT = Path(__file__).resolve().parents[1]


def _load_bridge() -> ModuleType:
    path = ROOT / "benchmarks" / "hermes" / "bridge_serve.py"
    spec = importlib.util.spec_from_file_location("bridge_trial_limits_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


bridge = _load_bridge()


def test_bridge_limits_default_approved_trial_ceiling() -> None:
    limits = bridge.bridge_limits_from_env({})
    assert limits.max_requests == 1000
    assert limits.max_input_tokens == 10_000_000
    assert limits.max_output_tokens == 500_000
    assert limits.max_cost_usd == 1.0


def test_bridge_limits_accept_exact_approved_trial_ceiling() -> None:
    limits = bridge.bridge_limits_from_env(
        {
            "SAHAYAK_BRIDGE_MAX_REQUESTS": "1000",
            "SAHAYAK_BRIDGE_MAX_INPUT_TOKENS": "10000000",
            "SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS": "500000",
            "SAHAYAK_BRIDGE_MAX_COST_USD": "1.0",
        }
    )
    assert limits.max_requests == 1000
    assert limits.max_input_tokens == 10_000_000
    assert limits.max_output_tokens == 500_000
    assert limits.max_cost_usd == 1.0


def test_bridge_limits_accept_lower_overrides() -> None:
    limits = bridge.bridge_limits_from_env(
        {
            "SAHAYAK_BRIDGE_MAX_REQUESTS": "40",
            "SAHAYAK_BRIDGE_MAX_INPUT_TOKENS": "400000",
            "SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS": "40000",
            "SAHAYAK_BRIDGE_MAX_COST_USD": "0.05",
        }
    )
    assert limits.max_requests == 40
    assert limits.max_input_tokens == 400_000
    assert limits.max_output_tokens == 40_000
    assert limits.max_cost_usd == 0.05


@pytest.mark.parametrize(
    "env",
    [
        {"SAHAYAK_BRIDGE_MAX_REQUESTS": "1001"},
        {"SAHAYAK_BRIDGE_MAX_REQUESTS": "0"},
        {"SAHAYAK_BRIDGE_MAX_REQUESTS": "-1"},
        {"SAHAYAK_BRIDGE_MAX_REQUESTS": "four"},
        {"SAHAYAK_BRIDGE_MAX_INPUT_TOKENS": "10000001"},
        {"SAHAYAK_BRIDGE_MAX_INPUT_TOKENS": "0"},
        {"SAHAYAK_BRIDGE_MAX_INPUT_TOKENS": "-1"},
        {"SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS": "500001"},
        {"SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS": "0"},
        {"SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS": "-1"},
        {"SAHAYAK_BRIDGE_MAX_COST_USD": "1.01"},
        {"SAHAYAK_BRIDGE_MAX_COST_USD": "0"},
        {"SAHAYAK_BRIDGE_MAX_COST_USD": "-0.01"},
        {"SAHAYAK_BRIDGE_MAX_COST_USD": "nan"},
        {"SAHAYAK_BRIDGE_MAX_COST_USD": "inf"},
        {"SAHAYAK_BRIDGE_MAX_COST_USD": "not-a-number"},
    ],
)
def test_bridge_limits_refuse_invalid_or_increased_scope(env: dict[str, str]) -> None:
    with pytest.raises(ValueError):
        bridge.bridge_limits_from_env(env)


def test_approved_separate_trial_ledger_marker_terms(tmp_path: Path) -> None:
    ledger = tmp_path / "daily_budget.json"
    budget = RequestBudget(
        max_requests=300,
        max_input_tokens=10_000_000,
        max_output_tokens=500_000,
        max_cost_usd=1.0,
        deadline_seconds=86_400.0,
        rolling_window_seconds=86_400.0,
        prices={"qwen3.7-flash": PRICES["qwen3.7-flash"]},
        state_path=ledger,
    )
    budget.verify_ledger()
    marker = json.loads(ledger.with_suffix(".auth.json").read_text(encoding="utf-8"))
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert data["auth_id"] == marker["auth_id"]
    assert data["used_requests"] == 0
    assert marker["rolling_window_seconds"] == 86_400.0
    assert marker["max_requests"] == 300
    assert marker["max_input_tokens"] == 10_000_000
    assert marker["max_output_tokens"] == 500_000
    assert marker["max_cost_usd"] == 1.0


def test_historical_lower_trial_ledger_terms_still_supported(tmp_path: Path) -> None:
    ledger = tmp_path / "daily_budget.json"
    budget = RequestBudget(
        max_requests=40,
        max_input_tokens=400_000,
        max_output_tokens=40_000,
        max_cost_usd=0.05,
        deadline_seconds=86_400.0,
        rolling_window_seconds=86_400.0,
        prices={"qwen3.7-flash": PRICES["qwen3.7-flash"]},
        state_path=ledger,
    )
    budget.verify_ledger()
    marker = json.loads(ledger.with_suffix(".auth.json").read_text(encoding="utf-8"))
    data = json.loads(ledger.read_text(encoding="utf-8"))
    assert data["auth_id"] == marker["auth_id"]
    assert marker["rolling_window_seconds"] == 86_400.0
    assert marker["max_requests"] == 40
    assert marker["max_input_tokens"] == 400_000
    assert marker["max_output_tokens"] == 40_000
    assert marker["max_cost_usd"] == 0.05
