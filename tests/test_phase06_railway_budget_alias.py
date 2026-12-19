"""Regression: Railway local-bridge normal chat must reserve at known prices."""

from __future__ import annotations

from core.api_budget import PRICES, RequestBudget


def test_local_bridge_model_alias_has_token_harbor_price(tmp_path) -> None:
    assert PRICES["sahayak-qwen37-flash"] == PRICES["qwen3.7-flash"]
    budget = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=1_000,
        max_cost_usd=0.01,
        deadline_seconds=600.0,
        state_path=tmp_path / "synthetic-budget.json",
    )
    reservation = budget.reserve(
        "sahayak-qwen37-flash", est_input_tokens=100, max_output_tokens=100
    )
    assert reservation.model == "sahayak-qwen37-flash"
    assert reservation.cost_usd > 0
