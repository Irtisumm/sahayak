"""Mock-only tests for standing rolling-window inference authorization."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

import core.api_budget as api_budget
from core.api_budget import BudgetExceeded, Price, RequestBudget

PRICES = {"qwen3.7-flash": Price(0.03, 0.13)}


def _rolling(
    state: Path,
    *,
    requests: int = 2,
    output: int = 10_000,
    window: float = 60.0,
    expected_auth_id: str | None = None,
) -> RequestBudget:
    return RequestBudget(
        max_requests=requests,
        max_input_tokens=100_000,
        max_output_tokens=output,
        max_cost_usd=0.10,
        deadline_seconds=window,
        rolling_window_seconds=window,
        prices=dict(PRICES),
        state_path=state,
        expected_auth_id=expected_auth_id,
    )


def test_activation_binds_rolling_terms_and_usage_survives_restart(tmp_path: Path) -> None:
    state = tmp_path / "daily.json"
    budget = _rolling(state)
    budget.verify_ledger()
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=100, max_output_tokens=1000)

    budget.reconcile_output(
        "qwen3.7-flash",
        reserved_output=reservation.output_tokens,
        actual_output=250,
        reservation_id=reservation.reservation_id,
    )

    marker = json.loads(state.with_suffix(".auth.json").read_text(encoding="utf-8"))
    assert marker["rolling_window_seconds"] == 60.0
    assert marker["max_requests"] == 2
    assert marker["max_input_tokens"] == 100_000
    assert marker["max_output_tokens"] == 10_000
    assert marker["max_cost_usd"] == 0.10

    loaded = _rolling(state, expected_auth_id=budget.auth_id)
    assert loaded.used_requests == 1
    assert loaded.used_input_tokens == 100
    assert loaded.used_output_tokens == 250
    assert not loaded.expired
    ledger = json.loads(state.read_text(encoding="utf-8"))
    assert [event["kind"] for event in ledger["events"]] == ["reservation", "reconciliation"]
    assert ledger["events"][0]["output_tokens"] == 1000
    assert ledger["events"][1]["delta"] == -750


def test_request_capacity_returns_as_events_age_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [1_000_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "daily.json"
    budget = _rolling(state, requests=1, window=10.0)
    budget.verify_ledger()
    budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=20)
    with pytest.raises(BudgetExceeded, match="request budget exhausted"):
        budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=20)

    now[0] += 11.0
    budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=20)

    assert budget.used_requests == 1
    assert len(json.loads(state.read_text(encoding="utf-8"))["events"]) == 2


def test_output_overshoot_locks_only_the_active_window(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [2_000_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "daily.json"
    budget = _rolling(state, output=100, window=10.0)
    budget.verify_ledger()
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    budget.reconcile_output(
        "qwen3.7-flash",
        reserved_output=100,
        actual_output=101,
        reservation_id=reservation.reservation_id,
    )

    with pytest.raises(BudgetExceeded, match="authorization locked"):
        budget.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)
    now[0] += 11.0
    budget.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)
    assert budget.used_output_tokens == 1


def test_marker_terms_cannot_be_changed_on_restart(tmp_path: Path) -> None:
    state = tmp_path / "daily.json"
    budget = _rolling(state, requests=2)
    budget.verify_ledger()

    with pytest.raises(BudgetExceeded, match="marker terms"):
        _rolling(state, requests=3, expected_auth_id=budget.auth_id)


def test_reconciliation_is_idempotent_and_preserves_sibling_reservations(tmp_path: Path) -> None:
    state = tmp_path / "daily.json"
    first = _rolling(state)
    first.verify_ledger()
    reservation = first.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    second = _rolling(state, expected_auth_id=first.auth_id)
    second.reserve("qwen3.7-flash", est_input_tokens=20, max_output_tokens=200)

    first.reconcile_output(
        "qwen3.7-flash",
        reserved_output=100,
        actual_output=40,
        reservation_id=reservation.reservation_id,
    )
    with pytest.raises(BudgetExceeded, match="already reconciled"):
        first.reconcile_output(
            "qwen3.7-flash",
            reserved_output=100,
            actual_output=40,
            reservation_id=reservation.reservation_id,
        )

    loaded = _rolling(state, expected_auth_id=first.auth_id)
    assert loaded.used_requests == 2
    assert loaded.used_input_tokens == 30
    assert loaded.used_output_tokens == 240
    assert len(json.loads(state.read_text(encoding="utf-8"))["events"]) == 3


def test_rolling_ledger_without_marker_fails_closed(tmp_path: Path) -> None:
    state = tmp_path / "daily.json"
    budget = _rolling(state)
    budget.verify_ledger()
    marker = state.with_suffix(".auth.json")
    original_ledger = state.read_bytes()
    marker.unlink()

    with pytest.raises(BudgetExceeded, match="activation marker is missing"):
        budget.verify_ledger()

    assert state.read_bytes() == original_ledger
    assert not marker.exists()


def test_refund_ages_out_with_its_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [3_000_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "daily.json"
    budget = _rolling(state, output=100, window=10.0)
    budget.verify_ledger()
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    now[0] += 1.0
    budget.reconcile_output(
        "qwen3.7-flash",
        reserved_output=100,
        actual_output=40,
        reservation_id=reservation.reservation_id,
    )

    # The reservation has aged out but its later refund event has not. Neither
    # may contribute to current usage; the append-only history stays intact.
    now[0] += 9.5
    budget.verify_ledger()

    assert budget.used_requests == 0
    assert budget.used_input_tokens == 0
    assert budget.used_output_tokens == 0
    assert budget.used_cost_usd == 0
    assert len(json.loads(state.read_text(encoding="utf-8"))["events"]) == 2


def test_positive_adjustment_ages_out_with_its_reservation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [3_100_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "daily.json"
    budget = _rolling(state, output=200, window=10.0)
    budget.verify_ledger()
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    now[0] += 1.0
    budget.reconcile_output(
        "qwen3.7-flash",
        reserved_output=100,
        actual_output=140,
        reservation_id=reservation.reservation_id,
    )
    assert budget.used_output_tokens == 140

    now[0] += 9.5
    budget.verify_ledger()

    assert budget.used_requests == 0
    assert budget.used_output_tokens == 0
    assert budget.used_cost_usd == 0
    assert len(json.loads(state.read_text(encoding="utf-8"))["events"]) == 2


def test_live_budget_cannot_recreate_deleted_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = [3_200_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "daily.json"
    budget = _rolling(state, window=10.0)
    budget.verify_ledger()
    budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    now[0] += 11.0
    budget.verify_ledger()
    assert budget.used_requests == 0

    state.unlink()
    state.with_suffix(".auth.json").unlink()
    with pytest.raises(BudgetExceeded, match="disappeared; refusing to spend"):
        budget.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)

    assert not state.exists()
    assert not state.with_suffix(".auth.json").exists()


@pytest.mark.parametrize("age_history", [False, True])
def test_verify_cannot_recreate_deleted_authorization(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, age_history: bool
) -> None:
    now = [3_250_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    state = tmp_path / "daily.json"
    budget = _rolling(state, window=10.0)
    budget.verify_ledger()
    if age_history:
        budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
        now[0] += 11.0
        budget.verify_ledger()
        assert budget.used_requests == 0

    state.unlink()
    state.with_suffix(".auth.json").unlink()
    with pytest.raises(BudgetExceeded, match="disappeared after activation"):
        budget.verify_ledger()

    assert not state.exists()
    assert not state.with_suffix(".auth.json").exists()


@pytest.mark.parametrize("mutation", ["missing", "empty"])
def test_rolling_history_cannot_be_removed_to_reset_usage(tmp_path: Path, mutation: str) -> None:
    state = tmp_path / "daily.json"
    budget = _rolling(state)
    budget.verify_ledger()
    budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    ledger = json.loads(state.read_text(encoding="utf-8"))
    if mutation == "missing":
        del ledger["events"]
    else:
        ledger["events"] = []
    state.write_text(json.dumps(ledger), encoding="utf-8")

    with pytest.raises(BudgetExceeded, match=r"corrupt|history cannot account"):
        _rolling(state, expected_auth_id=budget.auth_id)


def test_rolling_history_rejects_impossible_refund(tmp_path: Path) -> None:
    state = tmp_path / "daily.json"
    budget = _rolling(state, output=100)
    budget.verify_ledger()
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    budget.reconcile_output(
        "qwen3.7-flash",
        reserved_output=100,
        actual_output=0,
        reservation_id=reservation.reservation_id,
    )
    ledger = json.loads(state.read_text(encoding="utf-8"))
    ledger["events"][-1]["delta"] = -101
    ledger["events"][-1]["cost_delta"] = -101 / 1_000_000 * PRICES["qwen3.7-flash"].output_per_m
    state.write_text(json.dumps(ledger), encoding="utf-8")

    with pytest.raises(BudgetExceeded, match="inconsistent reconciliation"):
        _rolling(state, output=100, expected_auth_id=budget.auth_id)


def test_in_memory_rolling_budget_rolls_and_clears_overshoot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [3_300_000.0]
    monkeypatch.setattr(api_budget.time, "time", lambda: now[0])
    budget = RequestBudget(
        max_requests=2,
        max_input_tokens=100_000,
        max_output_tokens=100,
        max_cost_usd=0.10,
        deadline_seconds=10.0,
        rolling_window_seconds=10.0,
        prices=dict(PRICES),
    )
    reservation = budget.reserve("qwen3.7-flash", est_input_tokens=10, max_output_tokens=100)
    budget.reconcile_output(
        "qwen3.7-flash",
        reserved_output=100,
        actual_output=101,
        reservation_id=reservation.reservation_id,
    )
    with pytest.raises(BudgetExceeded, match="authorization locked"):
        budget.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)

    now[0] += 11.0
    budget.reserve("qwen3.7-flash", est_input_tokens=1, max_output_tokens=1)
    assert budget.used_requests == 1
    assert budget.used_output_tokens == 1
