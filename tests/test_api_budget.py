"""Proves a three-request authorization cannot produce a fourth outbound request.

Mocked upstream only — no provider is contacted. The counter in ``_Upstream``
represents actual transmission, so the assertions are about real outbound calls,
not about our own bookkeeping.
"""

from __future__ import annotations

import json
import threading
import time
from pathlib import Path
from typing import Any

import pytest

from core.api_budget import BudgetedCompleter, BudgetExceeded, Price, RequestBudget
from core.model_bridge import BridgeConfig, BridgeHTTPServer, BridgeServer


def _bridge_completer(
    route: Any, messages: list[dict[str, Any]], max_tokens: int, tools: Any
) -> dict[str, Any]:
    return {
        "message": {"role": "assistant", "content": "ok"},
        "finish_reason": "stop",
        "usage": {"prompt_tokens": 5, "completion_tokens": 1},
    }


class _Upstream:
    """Counts transmissions; optionally fails like an auth rejection."""

    def __init__(self, *, fail: bool = False) -> None:
        self.calls = 0
        self._fail = fail
        self._lock = threading.Lock()

    def __call__(
        self, model: str, messages: list[dict[str, Any]], max_tokens: int
    ) -> dict[str, Any]:
        with self._lock:
            self.calls += 1
        if self._fail:
            raise RuntimeError("401 Invalid API key")
        return {"message": {"role": "assistant", "content": "ok"}}


def _budget(requests: int = 3) -> RequestBudget:
    return RequestBudget(
        max_requests=requests,
        max_input_tokens=100_000,
        max_output_tokens=100_000,
        max_cost_usd=0.01,
        deadline_seconds=30.0,
        prices={"gpt-4o-mini": Price(0.15, 0.60), "free-local": Price(0.0, 0.0)},
    )


def _messages() -> list[dict[str, Any]]:
    return [{"role": "user", "content": "hi"}]


def test_three_requests_then_refused() -> None:
    upstream = _Upstream()
    completer = BudgetedCompleter(budget=_budget(3), upstream=upstream)
    for _ in range(3):
        completer("gpt-4o-mini", _messages(), 16)
    with pytest.raises(BudgetExceeded):
        completer("gpt-4o-mini", _messages(), 16)
    assert upstream.calls == 3, "a fourth request must never reach the provider"


def test_authentication_failures_still_consume_the_budget() -> None:
    upstream = _Upstream(fail=True)
    budget = _budget(3)
    completer = BudgetedCompleter(budget=budget, upstream=upstream)
    for _ in range(3):
        with pytest.raises(RuntimeError):
            completer("gpt-4o-mini", _messages(), 16)
    with pytest.raises(BudgetExceeded):
        completer("gpt-4o-mini", _messages(), 16)
    assert upstream.calls == 3
    assert budget.used_requests == 3 and budget.remaining_requests == 0


def test_concurrency_cannot_bypass_the_budget() -> None:
    upstream = _Upstream()
    budget = _budget(3)
    completer = BudgetedCompleter(budget=budget, upstream=upstream)
    errors: list[BaseException] = []

    def _worker() -> None:
        try:
            completer("gpt-4o-mini", _messages(), 8)
        except BaseException as exc:
            errors.append(exc)

    threads = [threading.Thread(target=_worker) for _ in range(24)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()

    assert upstream.calls == 3, f"exactly 3 transmissions expected, saw {upstream.calls}"
    assert len(errors) == 21
    assert all(isinstance(err, BudgetExceeded) for err in errors)


def test_retry_needs_its_own_reservation() -> None:
    upstream = _Upstream(fail=True)
    budget = _budget(3)
    completer = BudgetedCompleter(budget=budget, upstream=upstream)
    # Simulate a caller-level retry loop: each retry is another outbound attempt.
    for _ in range(4):
        try:
            completer("gpt-4o-mini", _messages(), 16)
        except BudgetExceeded:
            break
        except RuntimeError:
            continue
    assert upstream.calls == 3


def test_tool_loop_is_bounded_by_requests() -> None:
    upstream = _Upstream()
    completer = BudgetedCompleter(budget=_budget(3), upstream=upstream)
    turns = 0
    while True:
        try:
            completer("gpt-4o-mini", _messages(), 8)
            turns += 1
        except BudgetExceeded:
            break
    assert turns == 3
    assert upstream.calls == 3


def test_unknown_pricing_fails_closed_before_transmission() -> None:
    upstream = _Upstream()
    completer = BudgetedCompleter(budget=_budget(3), upstream=upstream)
    with pytest.raises(BudgetExceeded):
        completer("some-unpriced-model", _messages(), 8)
    assert upstream.calls == 0


def test_cost_cap_refuses_oversized_request() -> None:
    budget = RequestBudget(
        max_requests=1,
        max_input_tokens=10_000_000,
        max_output_tokens=10_000_000,
        max_cost_usd=0.000001,  # intentionally tiny
        deadline_seconds=30.0,
        prices={"gpt-4o-mini": Price(0.15, 0.60)},
    )
    upstream = _Upstream()
    with pytest.raises(BudgetExceeded):
        BudgetedCompleter(budget=budget, upstream=upstream)("gpt-4o-mini", _messages(), 4096)
    assert upstream.calls == 0


def test_deadline_refuses_before_transmission() -> None:
    budget = RequestBudget(
        max_requests=5,
        max_input_tokens=1000,
        max_output_tokens=1000,
        max_cost_usd=1.0,
        deadline_seconds=0.05,
        prices={"gpt-4o-mini": Price(0.15, 0.60)},
    )
    upstream = _Upstream()
    completer = BudgetedCompleter(budget=budget, upstream=upstream)
    time.sleep(0.1)
    with pytest.raises(BudgetExceeded):
        completer("gpt-4o-mini", _messages(), 8)
    assert upstream.calls == 0


def test_consumed_authorization_never_resets_itself() -> None:
    budget = _budget(1)
    upstream = _Upstream()
    completer = BudgetedCompleter(budget=budget, upstream=upstream)
    completer("gpt-4o-mini", _messages(), 8)
    for _ in range(5):
        with pytest.raises(BudgetExceeded):
            completer("gpt-4o-mini", _messages(), 8)
    assert upstream.calls == 1
    assert budget.used_requests == 1


def test_deps_wires_a_budget_only_for_authorized_cloud() -> None:
    """The production boundary (core.deps) must fail closed for cloud."""
    from core.config import Settings
    from core.deps import Deps

    settings = Settings(
        _env_file=None,
        llm_allow_cloud=True,
        llm_model_cloud="gemini/gemini-3.5-flash-lite",
        llm_budget_max_requests=3,
        llm_budget_max_cost_usd=0.01,
    )
    budget = Deps._cloud_budget(settings)
    assert budget is not None
    assert budget.max_requests == 3
    assert "gemini-3.5-flash-lite" in budget.prices

    assert Deps._cloud_budget(Settings(_env_file=None)) is None


def test_restart_cannot_reset_the_budget(tmp_path: object) -> None:
    """Recreating the client (or the whole process) must not refresh the ledger."""
    from pathlib import Path as _P

    state = _P(str(tmp_path)) / "budget.json"
    first = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    completer = BudgetedCompleter(budget=first, upstream=_Upstream())
    for _ in range(2):
        completer("gpt-4o-mini", _messages(), 8)

    # A brand-new authorization object over the SAME ledger: consumption survives.
    second = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    assert second.used_requests == 2
    assert second.remaining_requests == 1
    again = BudgetedCompleter(budget=second, upstream=_Upstream())
    again("gpt-4o-mini", _messages(), 8)
    with pytest.raises(BudgetExceeded):
        again("gpt-4o-mini", _messages(), 8)


def test_restart_cannot_extend_the_deadline(tmp_path: object) -> None:
    from pathlib import Path as _P

    state = _P(str(tmp_path)) / "budget.json"
    first = RequestBudget(
        max_requests=5,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=0.2,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    BudgetedCompleter(budget=first, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)
    time.sleep(0.3)

    # Restart with a LONGER deadline: the restored origin must keep it expired.
    second = RequestBudget(
        max_requests=5,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=600.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    upstream = _Upstream()
    with pytest.raises(BudgetExceeded):
        BudgetedCompleter(budget=second, upstream=upstream)("gpt-4o-mini", _messages(), 8)
    assert upstream.calls == 0


def test_corrupt_ledger_fails_closed(tmp_path: object) -> None:
    from pathlib import Path as _P

    state = _P(str(tmp_path)) / "budget.json"
    state.write_text("{ not json", encoding="utf-8")
    upstream = _Upstream()
    with pytest.raises(BudgetExceeded):
        BudgetedCompleter(
            budget=RequestBudget(
                max_requests=3,
                max_input_tokens=10_000,
                max_output_tokens=10_000,
                max_cost_usd=1.0,
                deadline_seconds=60.0,
                prices={"gpt-4o-mini": Price(0.15, 0.6)},
                state_path=state,
            ),
            upstream=upstream,
        )("gpt-4o-mini", _messages(), 8)
    assert upstream.calls == 0


def test_two_processes_cannot_overspend(tmp_path: Path) -> None:
    """The QA reproduction: two fresh processes over ONE ledger each spend the
    full budget. After the read-inside-lock fix, total transmissions <= max."""
    import subprocess
    import sys as _sys

    state = tmp_path / "led.json"
    probe = (
        "import sys;"
        "from core.api_budget import RequestBudget, Price;"
        "b=RequestBudget(max_requests=3,max_input_tokens=10000,max_output_tokens=10000,"
        "max_cost_usd=1.0,deadline_seconds=60.0,"
        "prices={'gpt-4o-mini':Price(0.15,0.6)},state_path=sys.argv[1]);"
        "n=0\n"
        "for _ in range(2):\n"
        "    try:\n"
        "        b.reserve('gpt-4o-mini',est_input_tokens=10,max_output_tokens=5)\n"
        "        n+=1\n"
        "    except Exception:\n"
        "        pass\n"
        "print(n)"
    )
    results: list[int] = []
    procs = [
        subprocess.Popen(
            [_sys.executable, "-c", probe, str(state)],
            cwd=str(Path(__file__).resolve().parents[1]),
            stdout=subprocess.PIPE,
            text=True,
        )
        for _ in range(2)
    ]
    for proc in procs:
        out, _ = proc.communicate(timeout=120)
        results.append(int(out.strip().splitlines()[-1]))
    total = sum(results)
    assert total <= 3, f"two processes transmitted {total} times under a 3-request authorization"


def test_exhausted_flag_survives_a_restart(tmp_path: Path) -> None:
    """QA: the exhausted lock flag must persist - a reload cannot resume spend."""

    state = tmp_path / "led.json"
    budget = RequestBudget(
        max_requests=2,
        max_input_tokens=100,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )

    # Provider reports far more input than the estimate: reserve fits (30<=100)
    # but the post-call reconcile charges the real usage over the cap.
    class _Reporting(_Upstream):
        def __call__(self, model, messages, max_tokens):
            return {
                "message": {"role": "assistant", "content": "ok"},
                "usage": {"prompt_tokens": 5000, "completion_tokens": 10},
            }

    completer = BudgetedCompleter(budget=budget, upstream=_Reporting())
    completer("gpt-4o-mini", [{"role": "user", "content": "x" * 90}], 4)
    assert budget._exhausted

    reloaded = RequestBudget(
        max_requests=2,
        max_input_tokens=100,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    assert reloaded._exhausted
    with pytest.raises(BudgetExceeded):
        BudgetedCompleter(budget=reloaded, upstream=_Reporting())("gpt-4o-mini", _messages(), 8)


def test_new_authorization_cannot_inherit_another_ledger(tmp_path: Path) -> None:
    """A fresh authorization over a DIFFERENT ledger starts at zero even when
    another authorization is exhausted (QA: v3/v4 inheritance anomaly)."""
    exhausted = RequestBudget(
        max_requests=2,
        max_input_tokens=100,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=tmp_path / "auth_a.json",
    )
    BudgetedCompleter(budget=exhausted, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)
    assert exhausted.used_requests == 1

    fresh = RequestBudget(
        max_requests=2,
        max_input_tokens=100,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=tmp_path / "auth_b.json",
    )
    assert fresh.used_requests == 0
    assert not fresh._exhausted
    BudgetedCompleter(budget=fresh, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)


def test_sibling_budget_on_same_ledger_sees_consumption(tmp_path: Path) -> None:
    """Two budget objects over ONE ledger share consumption via the re-read."""
    state = tmp_path / "shared.json"
    prices = {"gpt-4o-mini": Price(0.15, 0.6)}
    first = RequestBudget(
        max_requests=2,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(prices),
        state_path=state,
    )
    BudgetedCompleter(budget=first, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)

    second = RequestBudget(
        max_requests=2,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(prices),
        state_path=state,
    )
    assert second.used_requests == 1, "a sibling over the same ledger must see the spend"
    with pytest.raises(BudgetExceeded):
        BudgetedCompleter(budget=second, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)
        BudgetedCompleter(budget=second, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)


# ── authorization binding + bridge startup hardening ──────────────────────────


def test_authorization_binding_mismatch_fails_closed(tmp_path: Path) -> None:
    """A budget bound to a different auth_id refuses to load the ledger."""
    state = tmp_path / "bound.json"
    prices = {"gpt-4o-mini": Price(0.15, 0.6)}
    first = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(prices),
        state_path=state,
    )
    BudgetedCompleter(budget=first, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)
    assert first.used_requests == 1

    with pytest.raises(BudgetExceeded):
        RequestBudget(
            max_requests=3,
            max_input_tokens=10_000,
            max_output_tokens=10_000,
            max_cost_usd=1.0,
            deadline_seconds=60.0,
            prices=dict(prices),
            state_path=state,
            expected_auth_id="0" * 32,
        )

    matching = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(prices),
        state_path=state,
        expected_auth_id=first.auth_id,
    )
    assert matching.used_requests == 1


def test_authorization_swap_on_disk_refuses_reserve(tmp_path: Path) -> None:
    """If the ledger/marker auth_id is swapped while live, reserve fails closed."""
    state = tmp_path / "swap.json"
    budget = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    BudgetedCompleter(budget=budget, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)

    ledger = json.loads(state.read_text(encoding="utf-8"))
    ledger["auth_id"] = "f" * 32
    state.write_text(json.dumps(ledger), encoding="utf-8")
    marker = state.with_suffix(".auth.json")
    marker_data = json.loads(marker.read_text(encoding="utf-8"))
    marker_data["auth_id"] = "f" * 32
    marker.write_text(json.dumps(marker_data), encoding="utf-8")

    with pytest.raises(BudgetExceeded):
        budget.reserve("gpt-4o-mini", est_input_tokens=8, max_output_tokens=8)
    assert budget.used_requests == 1, "the refused reserve must not move counters"


def test_stale_bridge_cannot_serve_a_different_authorization(tmp_path: Path) -> None:
    """A BridgeServer expecting another auth_id refuses to start/serve."""
    state = tmp_path / "ledger.json"
    prices = {"gpt-4o-mini": Price(0.15, 0.6)}
    budget = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(prices),
        state_path=state,
    )
    BudgetedCompleter(budget=budget, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)

    loaded = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices=dict(prices),
        state_path=state,
    )
    with pytest.raises(BudgetExceeded):
        BridgeServer(
            BridgeConfig(token="test-token", port=0, budget=loaded),
            _bridge_completer,
            expected_auth_id="0" * 32,
        )

    bridge = BridgeServer(
        BridgeConfig(token="test-token", port=0, budget=loaded),
        _bridge_completer,
        expected_auth_id=loaded.auth_id,
    )
    bridge.bind()
    bridge.close()


def test_bridge_startup_refuses_in_memory_ledger_mismatch(tmp_path: Path) -> None:
    """In-memory counters that disagree with the persisted file fail closed."""
    state = tmp_path / "mismatch.json"
    budget = RequestBudget(
        max_requests=3,
        max_input_tokens=10_000,
        max_output_tokens=10_000,
        max_cost_usd=1.0,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    BudgetedCompleter(budget=budget, upstream=_Upstream())("gpt-4o-mini", _messages(), 8)
    budget._used_requests = 0  # stale in-memory snapshot vs ledger's 1

    with pytest.raises(BudgetExceeded):
        BridgeServer(
            BridgeConfig(token="test-token", port=0, budget=budget),
            _bridge_completer,
        )


def test_bridge_startup_logs_auth_id_and_limits(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    state = tmp_path / "fresh.json"
    budget = RequestBudget(
        max_requests=4,
        max_input_tokens=12_345,
        max_output_tokens=2_345,
        max_cost_usd=0.0123,
        deadline_seconds=60.0,
        prices={"gpt-4o-mini": Price(0.15, 0.6)},
        state_path=state,
    )
    capsys.readouterr()
    bridge = BridgeServer(
        BridgeConfig(token="test-token", port=0, budget=budget),
        _bridge_completer,
    )
    out = capsys.readouterr().out
    assert bridge.config.budget.auth_id in out
    assert "max_requests=4" in out
    assert "max_input_tokens=12345" in out
    assert "max_output_tokens=2345" in out
    assert str(state) in out
    assert state.exists(), "fresh startup activates the ledger and marker"


def test_hermes_three_attempt_retry_loop_cannot_bypass_request_limit() -> None:
    """3 attempts of ONE logical turn take 3 reservations; at max=2 the third is refused."""
    upstream = _Upstream(fail=True)
    budget = _budget(2)
    completer = BudgetedCompleter(budget=budget, upstream=upstream)
    outcomes: list[str] = []
    for _attempt in range(3):
        try:
            completer("gpt-4o-mini", _messages(), 16)
            outcomes.append("ok")
        except BudgetExceeded:
            outcomes.append("refused")
        except RuntimeError:
            outcomes.append("upstream_error")
    assert outcomes == ["upstream_error", "upstream_error", "refused"]
    assert upstream.calls == 2
    assert budget.used_requests == 2
    assert budget.remaining_requests == 0


def test_bridge_bind_failure_is_fatal_and_port_is_exclusive(tmp_path: Path) -> None:
    """Binding the same port twice raises in the caller; allow_reuse_address is False."""
    assert BridgeHTTPServer.allow_reuse_address is False
    first = BridgeServer(
        BridgeConfig(token="test-token", port=0, budget=_budget(1)),
        _bridge_completer,
    )
    first.bind()
    try:
        port = first.server_address[1]
        second = BridgeServer(
            BridgeConfig(token="test-token", port=port, budget=_budget(1)),
            _bridge_completer,
        )
        with pytest.raises(OSError):
            second.bind()
        assert second._server is None
    finally:
        first.close()
