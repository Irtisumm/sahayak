"""Deterministic request/token/cost budget for the provider boundary.

The previous sprint exceeded its authorized request count because limits were
advisory (documented, not enforced). This module makes them structural: every
attempted external request must first take a reservation, and its request slot is
consumed PERMANENTLY — it is never refunded or reset, including on authentication
failure, exception, retry or a tool loop. After a successful provider response,
reported token usage reconciles the reservation; failed attempts retain it.

Invariants

* counting happens BEFORE transmission, so a rejected request still counts;
* reservation and counters move together under an in-process lock AND a
  cross-process file lock, so neither threads nor separate processes can both
  pass the check and each send a request (QA-verified bypass, fixed here);
* expiry is EPOCH-based (`time.time()`), so a reboot cannot revive an expired
  authorization (the earlier monotonic-based design failed open after restart);
* an activation marker survives next to the ledger: if the ledger disappears
  while the marker remains, the authorization fails closed instead of renewing;
* unknown pricing fails closed (refuse) rather than assuming zero cost;
* nothing resets a spent authorization — a new authorization needs a new
  ledger+marker pair (deleting both deliberately is an owner action, not an API).

USD per 1M tokens (verified 2026-12-14):
  gpt-4o-mini        $0.15 in / $0.60 out
  gemini-3.5-flash-lite  $0.10 in / $0.40 out (free tier currently $0)
"""

from __future__ import annotations

import contextlib
import hmac
import json
import math
import os
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final


class BudgetExceeded(RuntimeError):
    """Refused BEFORE any outbound request. Never a post-hoc check."""


@dataclass(frozen=True, slots=True)
class Price:
    """USD per 1,000,000 tokens."""

    input_per_m: float
    output_per_m: float


PRICES: Final[dict[str, Price]] = {
    "gpt-4o-mini": Price(0.15, 0.60),
    "gemini-3.5-flash-lite": Price(0.10, 0.40),
    "qwen3.7-flash": Price(0.03, 0.13),
    # Local budgeted bridge's single Hermes-visible alias maps to the same
    # upstream Token Harbor model and must reserve at the same price.
    "sahayak-qwen37-flash": Price(0.03, 0.13),
    "qwen3:4b": Price(0.0, 0.0),  # local: no billed cost
}


@dataclass(frozen=True, slots=True)
class Reservation:
    number: int
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float
    reservation_id: str = ""
    fixed_cost_usd: float = 0.0
    price: Price | None = None


@dataclass(slots=True)
class RequestBudget:
    """One authorization. Consumption is permanent by construction."""

    max_requests: int
    max_input_tokens: int
    max_output_tokens: int
    max_cost_usd: float
    deadline_seconds: float
    prices: dict[str, Price] = field(default_factory=lambda: dict(PRICES))
    state_path: Path | None = None
    # Optional binding: when set, this budget refuses to load or spend against
    # any ledger whose auth_id differs (stale bridge protection).
    expected_auth_id: str | None = None
    # Standing authorizations use a rolling window and append-only usage events.
    # Fixed authorizations leave this unset and retain their original schema.
    rolling_window_seconds: float | None = None
    # Per-request reviewed price overrides. Unlike mutating ``prices`` at call
    # time (unsafe for concurrent calls and ledger replay), each reservation can
    # carry an explicit reviewed ``Price``; the ledger persists that price on
    # the reservation event so historical validation never depends on the
    # current global table. Unknown models still fail closed.
    _used_requests: int = field(default=0, init=False)
    _used_input: int = field(default=0, init=False)
    _used_output: int = field(default=0, init=False)
    _used_cost: float = field(default=0.0, init=False)
    _created_epoch: float = field(default_factory=time.time, init=False)
    _expires_epoch: float | None = field(default=None, init=False)
    _auth_id: str = field(default="", init=False)
    _exhausted: bool = field(default=False, init=False)
    _events: list[dict[str, Any]] = field(default_factory=list, init=False)
    _persisted: bool = field(default=False, init=False)
    _reservations: dict[str, Reservation] = field(default_factory=dict, init=False)
    _reconciled: set[tuple[str, str]] = field(default_factory=set, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self) -> None:
        integer_limits = {
            "max_requests": self.max_requests,
            "max_input_tokens": self.max_input_tokens,
            "max_output_tokens": self.max_output_tokens,
        }
        if any(
            isinstance(value, bool) or not isinstance(value, int) or value < 0
            for value in integer_limits.values()
        ):
            raise BudgetExceeded("request and token limits must be non-negative integers")
        if (
            isinstance(self.max_cost_usd, bool)
            or not isinstance(self.max_cost_usd, (int, float))
            or not math.isfinite(self.max_cost_usd)
            or self.max_cost_usd < 0
        ):
            raise BudgetExceeded("max_cost_usd must be finite and non-negative")
        if (
            isinstance(self.deadline_seconds, bool)
            or not math.isfinite(self.deadline_seconds)
            or self.deadline_seconds < 0
        ):
            raise BudgetExceeded("deadline_seconds must be finite and non-negative")
        if self.rolling_window_seconds is not None and (
            isinstance(self.rolling_window_seconds, bool)
            or not math.isfinite(self.rolling_window_seconds)
            or self.rolling_window_seconds <= 0
        ):
            raise BudgetExceeded("rolling_window_seconds must be finite and positive")
        if isinstance(self.state_path, str):
            self.state_path = Path(self.state_path)
        if self.state_path is None:
            if self.expected_auth_id:
                raise BudgetExceeded(
                    "expected_auth_id requires a persisted ledger; refusing an unbound budget"
                )
            self._expires_epoch = (
                None
                if self.rolling_window_seconds is not None
                else self._created_epoch + self.deadline_seconds
            )
            return
        # Serialize the initial read with every cooperating writer. On Windows,
        # reading while another process os.replace()s the ledger can otherwise
        # raise a transient sharing-violation PermissionError before the first
        # reservation lock is acquired.
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._cross_process_lock():
            state = self._load_state()
        if state is None:
            self._expires_epoch = (
                None
                if self.rolling_window_seconds is not None
                else self._created_epoch + self.deadline_seconds
            )
            self._auth_id = secrets.token_hex(16)
        else:
            self._persisted = True
            self._created_epoch = float(state["created_epoch"])
            self._auth_id = str(state.get("auth_id") or "")
            if self.rolling_window_seconds is not None:
                self._refresh_from_state(state)
            else:
                if state.get("rolling_window_seconds") is not None:
                    raise BudgetExceeded("fixed budget cannot load a rolling authorization")
                # Absolute epoch expiry is authoritative: a restart cannot extend it.
                self._used_requests = int(state["used_requests"])
                self._used_input = int(state["used_input"])
                self._used_output = int(state["used_output"])
                self._used_cost = float(state["used_cost"])
                self._expires_epoch = float(state["expires_epoch"])
                self._exhausted = bool(state.get("exhausted", False))
        if self.expected_auth_id and not self._auth_id_matches(self.expected_auth_id):
            raise BudgetExceeded(
                "budget authorization binding mismatch: ledger auth_id does not "
                "match expected_auth_id; refusing"
            )

    # ── persistence ────────────────────────────────────────────────────────
    def _load_state(self) -> dict[str, Any] | None:
        assert self.state_path is not None
        marker = self.state_path.with_suffix(".auth.json")
        try:
            raw = self.state_path.read_text(encoding="utf-8")
        except FileNotFoundError:
            if marker.exists():
                # Activation marker survived but the ledger is gone: the
                # authorization was destroyed, not renewed. Fail closed.
                raise BudgetExceeded(
                    f"budget ledger {self.state_path} is missing while its "
                    "activation marker exists; refusing to treat it as fresh"
                ) from None
            return None
        except OSError as exc:
            raise BudgetExceeded(f"cannot read budget ledger: {exc}") from exc
        try:
            data = json.loads(raw)
            # FORMAT MIGRATION (not a renewal): the first ledger version stored
            # monotonic timestamps. Translate the REMAINING window to epoch so
            # consumed counts and the original deadline are preserved exactly.
            if "expires_epoch" not in data and "expires_at" in data:
                remaining = float(data["expires_at"]) - time.monotonic()
                data["created_epoch"] = time.time() - float(data.get("age_hint", 0))
                data["expires_epoch"] = time.time() + max(0.0, remaining)
            rolling_window = data.get("rolling_window_seconds")
            expires_raw = data.get("expires_epoch")
            consumed = {
                "used_requests": int(data["used_requests"]),
                "used_input": int(data["used_input"]),
                "used_output": int(data["used_output"]),
                "used_cost": float(data["used_cost"]),
                "created_epoch": float(data["created_epoch"]),
                "expires_epoch": float(expires_raw) if expires_raw is not None else None,
                "auth_id": str(data.get("auth_id") or ""),
                "exhausted": bool(data.get("exhausted", False)),
                "rolling_window_seconds": (
                    float(rolling_window) if rolling_window is not None else None
                ),
                "events": data["events"] if rolling_window is not None else [],
            }
            if rolling_window is None and (
                consumed["expires_epoch"] is None or not math.isfinite(consumed["expires_epoch"])
            ):
                raise ValueError("fixed authorization has no finite expires_epoch")
            if not math.isfinite(consumed["used_cost"]) or not math.isfinite(
                consumed["created_epoch"]
            ):
                raise ValueError("non-finite budget counter")
            if rolling_window is not None and (
                min(
                    consumed["used_requests"],
                    consumed["used_input"],
                    consumed["used_output"],
                )
                < 0
                or consumed["used_cost"] < 0
            ):
                raise ValueError("negative rolling budget counter")
        except (json.JSONDecodeError, KeyError, TypeError, ValueError, OverflowError) as exc:
            raise BudgetExceeded(f"budget state at {self.state_path} is corrupt: {exc}") from exc
        if rolling_window is not None and not marker.exists():
            raise BudgetExceeded(
                "rolling authorization activation marker is missing; refusing to recreate it"
            )
        if marker.exists():
            try:
                marker_data = json.loads(marker.read_text(encoding="utf-8"))
                if str(marker_data.get("auth_id") or "") != consumed["auth_id"]:
                    raise BudgetExceeded("budget ledger and activation marker disagree; refusing")
                if rolling_window is not None:
                    marker_terms = {
                        "rolling_window_seconds": float(rolling_window),
                        "max_requests": self.max_requests,
                        "max_input_tokens": self.max_input_tokens,
                        "max_output_tokens": self.max_output_tokens,
                        "max_cost_usd": self.max_cost_usd,
                    }
                    if any(marker_data.get(k) != v for k, v in marker_terms.items()):
                        raise BudgetExceeded(
                            "rolling authorization marker terms are missing or changed; refusing"
                        )
            except (json.JSONDecodeError, OSError) as exc:
                raise BudgetExceeded(f"cannot read activation marker: {exc}") from exc
        return consumed

    def _auth_id_matches(self, expected: str) -> bool:
        return bool(self._auth_id) and hmac.compare_digest(expected, self._auth_id)

    def _assert_auth_consistency(self, state: dict[str, Any]) -> None:
        """Refuse if the ledger on disk belongs to a different authorization."""
        loaded_auth = str(state.get("auth_id") or "")
        if self._auth_id:
            if not loaded_auth or not hmac.compare_digest(loaded_auth, self._auth_id):
                raise BudgetExceeded(
                    "budget ledger auth_id changed; refusing to spend under a "
                    "different authorization"
                )
        elif loaded_auth:
            self._auth_id = loaded_auth
        if self.expected_auth_id and not self._auth_id_matches(self.expected_auth_id):
            raise BudgetExceeded(
                "budget authorization binding mismatch: ledger auth_id does not "
                "match expected_auth_id; refusing"
            )

    def _validate_events(self, raw: Any) -> list[dict[str, Any]]:
        """Validate the standing ledger's append-only reservation/adjustment log."""
        if not isinstance(raw, list):
            raise BudgetExceeded("rolling authorization events must be a list")
        events: list[dict[str, Any]] = []
        event_ids: set[str] = set()
        reservation_ids: set[str] = set()
        reservations: dict[str, dict[str, Any]] = {}
        adjustments: set[tuple[str, str]] = set()
        try:
            for item in raw:
                if not isinstance(item, dict):
                    raise ValueError("event must be an object")
                event = dict(item)
                kind = str(event.get("kind") or "")
                event_id = str(event.get("id") or "")
                at = float(event["at"])
                if kind not in {"reservation", "reconciliation"} or not event_id:
                    raise ValueError("invalid event kind or id")
                if event_id in event_ids or not math.isfinite(at) or at < 0:
                    raise ValueError("duplicate event id or invalid timestamp")
                event_ids.add(event_id)
                event["at"] = at
                if kind == "reservation":
                    model = str(event.get("model") or "")
                    input_tokens = int(event["input_tokens"])
                    output_tokens = int(event["output_tokens"])
                    cost = float(event["cost_usd"])
                    price_values = event.get("price")
                    fixed_cost = float(event.get("fixed_cost_usd", 0.0))
                    price: Price | None
                    if isinstance(price_values, dict):
                        price = Price(
                            float(price_values.get("input_per_m", 0.0)),
                            float(price_values.get("output_per_m", 0.0)),
                        )
                    else:
                        # Backward-compatible verification for existing ledgers.
                        price = self.prices.get(model)
                    expected_cost = (
                        input_tokens / 1_000_000 * price.input_per_m
                        + output_tokens / 1_000_000 * price.output_per_m
                        + fixed_cost
                        if price
                        else math.nan
                    )
                    if (
                        event_id in reservation_ids
                        or not model
                        or min(input_tokens, output_tokens) < 0
                        or not math.isfinite(cost)
                        or cost < 0
                        or not math.isfinite(fixed_cost)
                        or fixed_cost < 0
                        or (price is not None and (price.input_per_m < 0 or price.output_per_m < 0))
                        or not math.isclose(cost, expected_cost, rel_tol=1e-12, abs_tol=1e-15)
                    ):
                        raise ValueError("invalid reservation event")
                    reservation_ids.add(event_id)
                    event["input_tokens"] = input_tokens
                    event["output_tokens"] = output_tokens
                    event["cost_usd"] = cost
                    event["fixed_cost_usd"] = fixed_cost
                    if price is not None:
                        event["price"] = {
                            "input_per_m": price.input_per_m,
                            "output_per_m": price.output_per_m,
                        }
                    reservations[event_id] = event
                else:
                    reservation_id = str(event.get("reservation_id") or "")
                    dimension = str(event.get("dimension") or "")
                    delta = int(event["delta"])
                    cost_delta = float(event["cost_delta"])
                    key = (reservation_id, dimension)
                    if (
                        reservation_id not in reservation_ids
                        or dimension not in {"input", "output"}
                        or key in adjustments
                        or not math.isfinite(cost_delta)
                        or (dimension == "input" and delta < 0)
                    ):
                        raise ValueError("invalid or duplicate reconciliation event")
                    reservation = reservations[reservation_id]
                    price_record = reservation.get("price")
                    if isinstance(price_record, dict):
                        price = Price(
                            float(price_record["input_per_m"]),
                            float(price_record["output_per_m"]),
                        )
                    else:
                        price = self.prices[str(reservation["model"])]
                    rate = price.input_per_m if dimension == "input" else price.output_per_m
                    expected_cost_delta = delta / 1_000_000 * rate
                    if (
                        at < float(reservation["at"])
                        or (dimension == "output" and delta < -int(reservation["output_tokens"]))
                        or not math.isclose(
                            cost_delta, expected_cost_delta, rel_tol=1e-12, abs_tol=1e-15
                        )
                    ):
                        raise ValueError("inconsistent reconciliation event")
                    adjustments.add(key)
                    event["delta"] = delta
                    event["cost_delta"] = cost_delta
                events.append(event)
        except (KeyError, TypeError, ValueError) as exc:
            raise BudgetExceeded(f"rolling authorization history is corrupt: {exc}") from exc
        return events

    def _validate_rolling_history(
        self, state: dict[str, Any], events: list[dict[str, Any]]
    ) -> None:
        """Ensure retained history can account for every persisted counter.

        Counters may exceed the CURRENT-window totals after events age out, but
        they can never exceed the all-time totals unless history was truncated.
        """
        requests = input_tokens = output_tokens = 0
        cost = 0.0
        for event in events:
            if event["kind"] == "reservation":
                requests += 1
                input_tokens += int(event["input_tokens"])
                output_tokens += int(event["output_tokens"])
                cost += float(event["cost_usd"])
            elif event["dimension"] == "input":
                input_tokens += int(event["delta"])
                cost += float(event["cost_delta"])
            else:
                output_tokens += int(event["delta"])
                cost += float(event["cost_delta"])
        checks = (
            ("used_requests", int(state["used_requests"]), requests),
            ("used_input", int(state["used_input"]), input_tokens),
            ("used_output", int(state["used_output"]), output_tokens),
            ("used_cost", float(state["used_cost"]), cost),
        )
        for name, persisted, all_time in checks:
            if persisted > all_time + (1e-12 if name == "used_cost" else 0):
                raise BudgetExceeded(
                    f"rolling authorization history cannot account for {name}; refusing"
                )

    def _recompute_rolling(self) -> None:
        """Derive current-window counters without discarding historical events."""
        assert self.rolling_window_seconds is not None
        now = time.time()
        cutoff = now - self.rolling_window_seconds
        reservation_times = {
            str(event["id"]): float(event["at"])
            for event in self._events
            if event["kind"] == "reservation"
        }
        requests = input_tokens = output_tokens = 0
        cost = 0.0
        for event in self._events:
            at = float(event["at"])
            if at > now + 1.0:
                raise BudgetExceeded("rolling authorization contains a future event; refusing")
            if at <= cutoff:
                continue
            if event["kind"] == "reservation":
                requests += 1
                input_tokens += int(event["input_tokens"])
                output_tokens += int(event["output_tokens"])
                cost += float(event["cost_usd"])
            else:
                # Every adjustment belongs to its reservation's rolling window.
                # Otherwise the reservation could age out first and leave a refund
                # fabricating headroom or an overage charging a fresh window.
                if reservation_times[str(event["reservation_id"])] <= cutoff:
                    continue
                if event["dimension"] == "input":
                    input_tokens += int(event["delta"])
                else:
                    output_tokens += int(event["delta"])
                cost += float(event["cost_delta"])
        self._used_requests = requests
        self._used_input = input_tokens
        self._used_output = output_tokens
        self._used_cost = cost
        self._exhausted = (
            input_tokens > self.max_input_tokens
            or output_tokens > self.max_output_tokens
            or cost > self.max_cost_usd + 1e-12
        )

    def _refresh_from_state(self, state: dict[str, Any]) -> None:
        """Refresh counters while holding both locks."""
        self._assert_auth_consistency(state)
        self._created_epoch = float(state["created_epoch"])
        if self.rolling_window_seconds is not None:
            if state.get("rolling_window_seconds") != self.rolling_window_seconds:
                raise BudgetExceeded("rolling authorization window mismatch; refusing")
            self._expires_epoch = None
            events = self._validate_events(state.get("events"))
            self._validate_rolling_history(state, events)
            self._events = events
            self._recompute_rolling()
            return
        if state.get("rolling_window_seconds") is not None:
            raise BudgetExceeded("fixed budget cannot load a rolling authorization")
        self._used_requests = int(state["used_requests"])
        self._used_input = int(state["used_input"])
        self._used_output = int(state["used_output"])
        self._used_cost = float(state["used_cost"])
        self._expires_epoch = float(state["expires_epoch"])
        self._exhausted = bool(state.get("exhausted", False))

    def verify_ledger(self) -> None:
        """Fail closed unless the in-memory budget matches the persisted ledger.

        Called at bridge startup: an unbound, brand-new zero-consumption budget is
        activated (ledger + marker written) and then verified. A budget bound to
        an existing owner authorization never activates or recreates a ledger.
        A missing ledger with non-zero in-memory spend, a corrupt ledger, an auth
        mismatch, or any counter disagreement raises BudgetExceeded.
        """
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._cross_process_lock():
            state = self._load_state()
            if state is None:
                if self.expected_auth_id:
                    raise BudgetExceeded(
                        "bound budget ledger is missing; refusing to activate or recreate "
                        "an owner authorization"
                    )
                if (
                    self._persisted
                    or self._used_requests
                    or self._used_input
                    or self._used_output
                    or self._used_cost
                    or self._events
                ):
                    raise BudgetExceeded(
                        f"budget ledger {self.state_path} disappeared after activation; "
                        "refusing to recreate it"
                    )
                self._persist()
                state = self._load_state()
            if state is None:
                raise BudgetExceeded(
                    f"budget ledger {self.state_path} could not be verified at startup"
                )
            if self.rolling_window_seconds is not None:
                # A restart may cross a rolling-window boundary. Refresh only the
                # derived counters; the immutable event history remains intact.
                self._refresh_from_state(state)
                self._persist()
                state = self._load_state()
                if state is None:
                    raise BudgetExceeded("rolling ledger disappeared during verification")
            self._assert_auth_consistency(state)
            checks: tuple[tuple[str, int | float, type[int] | type[float]], ...] = (
                ("used_requests", self._used_requests, int),
                ("used_input", self._used_input, int),
                ("used_output", self._used_output, int),
                ("used_cost", self._used_cost, float),
            )
            for name, in_memory, cast in checks:
                persisted = cast(state[name])
                if in_memory != persisted:
                    raise BudgetExceeded(
                        f"in-memory budget {name}={in_memory!r} does not match "
                        f"persisted ledger {name}={persisted!r}; refusing to serve"
                    )
            if bool(state.get("exhausted", False)) != self._exhausted:
                raise BudgetExceeded(
                    "in-memory exhausted flag does not match persisted ledger; refusing to serve"
                )

    def _persist(self) -> None:
        assert self.state_path is not None
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        data: dict[str, Any] = {
            "used_requests": self._used_requests,
            "used_input": self._used_input,
            "used_output": self._used_output,
            "used_cost": self._used_cost,
            "created_epoch": self._created_epoch,
            "expires_epoch": self._expires_epoch,
            "auth_id": self._auth_id,
            "exhausted": self._exhausted,
        }
        if self.rolling_window_seconds is not None:
            data["rolling_window_seconds"] = self.rolling_window_seconds
            data["events"] = self._events
        payload = json.dumps(data)
        tmp = self.state_path.with_suffix(".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.state_path)
            marker = self.state_path.with_suffix(".auth.json")
            if not marker.exists():
                marker_tmp = marker.with_suffix(".tmp")
                marker_data: dict[str, Any] = {
                    "auth_id": self._auth_id,
                    "created_epoch": self._created_epoch,
                }
                if self.rolling_window_seconds is not None:
                    marker_data.update(
                        {
                            "rolling_window_seconds": self.rolling_window_seconds,
                            "max_requests": self.max_requests,
                            "max_input_tokens": self.max_input_tokens,
                            "max_output_tokens": self.max_output_tokens,
                            "max_cost_usd": self.max_cost_usd,
                        }
                    )
                marker_tmp.write_text(json.dumps(marker_data), encoding="utf-8")
                os.replace(marker_tmp, marker)
        except OSError as exc:
            raise BudgetExceeded(f"cannot persist budget state: {exc}") from exc
        self._persisted = True

    @contextlib.contextmanager
    def _cross_process_lock(self) -> Iterator[None]:
        """Serialize check+persist across processes (Windows: msvcrt; POSIX: flock)."""
        if self.state_path is None:
            yield
            return
        lock_path = self.state_path.with_suffix(".lock")
        handle = open(lock_path, "a+")
        try:
            if os.name == "nt":
                import msvcrt

                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_LOCK, 1)
            else:
                import fcntl

                lock_fn = getattr(fcntl, "flock", None)
                lock_ex = getattr(fcntl, "LOCK_EX", None)
                if not callable(lock_fn) or lock_ex is None:
                    raise BudgetExceeded("POSIX cross-process budget locking is unavailable")
                lock_fn(handle.fileno(), lock_ex)
            yield
        finally:
            with contextlib.suppress(Exception):
                if os.name == "nt":
                    import msvcrt

                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
                else:
                    import fcntl

                    unlock_fn = getattr(fcntl, "flock", None)
                    lock_un = getattr(fcntl, "LOCK_UN", None)
                    if callable(unlock_fn) and lock_un is not None:
                        unlock_fn(handle.fileno(), lock_un)
            handle.close()

    # ── observable accounting ────────────────────────────────────────────
    @property
    def used_requests(self) -> int:
        return self._used_requests

    @property
    def used_input_tokens(self) -> int:
        return self._used_input

    @property
    def used_output_tokens(self) -> int:
        return self._used_output

    @property
    def remaining_requests(self) -> int:
        return max(0, self.max_requests - self._used_requests)

    @property
    def used_cost_usd(self) -> float:
        return self._used_cost

    @property
    def auth_id(self) -> str:
        return self._auth_id

    @property
    def exhausted(self) -> bool:
        return self._exhausted

    @property
    def expired(self) -> bool:
        if self.rolling_window_seconds is not None or self._expires_epoch is None:
            return False
        return time.time() >= self._expires_epoch

    # ── reservation ──────────────────────────────────────────────────────
    def reserve(
        self,
        model: str,
        *,
        est_input_tokens: int,
        max_output_tokens: int,
        price: Price | None = None,
        fixed_cost_usd: float = 0.0,
    ) -> Reservation:
        """Consume one request slot + token/cost budget, or fail closed.

        Called before transmission. A caller that raises afterwards has still
        spent the slot — that is deliberate: a failed outbound attempt is still
        an outbound attempt.

        ``price`` is an explicitly reviewed per-provider token price (USD per
        1M tokens); when omitted the centrally reviewed ``self.prices`` entry is
        used. ``fixed_cost_usd`` accounts for a fixed/subscription per-request
        fee (billed conservatively on every attempt, never refunded); fixed
        requests still reserve their token allowance against the shared caps.
        """
        if (
            isinstance(est_input_tokens, bool)
            or not isinstance(est_input_tokens, int)
            or est_input_tokens < 0
            or isinstance(max_output_tokens, bool)
            or not isinstance(max_output_tokens, int)
            or max_output_tokens < 0
        ):
            raise BudgetExceeded("token estimates must be non-negative integers")
        if not isinstance(model, str) or not model.strip():
            raise BudgetExceeded("model identifier is required")
        if isinstance(fixed_cost_usd, bool) or not isinstance(fixed_cost_usd, (int, float)):
            raise BudgetExceeded("fixed cost must be a finite non-negative number")
        fixed_cost = float(fixed_cost_usd)
        if not math.isfinite(fixed_cost) or fixed_cost < 0:
            raise BudgetExceeded("fixed cost must be a finite non-negative number")
        price = price if price is not None else self.prices.get(model)
        if price is None:
            # Fail closed: no price -> we cannot bound cost -> refuse.
            raise BudgetExceeded(f"no price for model {model!r}; refusing unbounded cost")
        if (
            not math.isfinite(price.input_per_m)
            or not math.isfinite(price.output_per_m)
            or price.input_per_m < 0
            or price.output_per_m < 0
        ):
            raise BudgetExceeded("reviewed price is invalid")
        cost = (
            est_input_tokens / 1_000_000 * price.input_per_m
            + max_output_tokens / 1_000_000 * price.output_per_m
            + fixed_cost
        )

        with self._lock, self._cross_process_lock():
            if self.rolling_window_seconds is not None and self.state_path is None:
                self._recompute_rolling()
            # QA HIGH fix: the in-memory counter was loaded at construction; two
            # processes each spent the full budget against a stale snapshot
            # (reproduced 6 transmissions for max_requests=3). Re-read the ledger
            # INSIDE the cross-process lock so the check sees fresh consumption.
            if self.state_path is not None:
                refreshed = self._load_state()
                if refreshed is None:
                    # Only a genuinely new, unbound authorization may persist its
                    # first reservation. Once activated, missing files always fail
                    # closed — even when every rolling event has aged to zero.
                    if (
                        self._persisted
                        or self.expected_auth_id
                        or self._used_requests
                        or self._used_input
                        or self._used_output
                        or self._used_cost
                        or self._events
                    ):
                        raise BudgetExceeded(
                            f"budget ledger {self.state_path} disappeared; refusing to spend"
                        )
                else:
                    self._refresh_from_state(refreshed)
            if self.expired:
                raise BudgetExceeded(f"authorization expired at epoch {self._expires_epoch}")
            if self._exhausted:
                raise BudgetExceeded(
                    "authorization locked: a completed request pushed consumption past a cap"
                )
            if self._used_requests + 1 > self.max_requests:
                raise BudgetExceeded(
                    f"request budget exhausted ({self._used_requests}/{self.max_requests})"
                )
            if self._used_input + est_input_tokens > self.max_input_tokens:
                raise BudgetExceeded("input token budget exhausted")
            if self._used_output + max_output_tokens > self.max_output_tokens:
                raise BudgetExceeded("output token budget exhausted")
            if self._used_cost + cost > self.max_cost_usd + 1e-12:
                raise BudgetExceeded(
                    f"cost budget exhausted (${self._used_cost:.6f} + ${cost:.6f} > ${self.max_cost_usd})"
                )
            self._used_requests += 1
            self._used_input += est_input_tokens
            self._used_output += max_output_tokens
            self._used_cost += cost
            reservation_id = secrets.token_hex(16)
            if self.rolling_window_seconds is not None:
                self._events.append(
                    {
                        "kind": "reservation",
                        "id": reservation_id,
                        "at": time.time(),
                        "model": model,
                        "input_tokens": est_input_tokens,
                        "output_tokens": max_output_tokens,
                        "cost_usd": cost,
                        "price": {
                            "input_per_m": price.input_per_m,
                            "output_per_m": price.output_per_m,
                        },
                        "fixed_cost_usd": fixed_cost,
                    }
                )
            if self.state_path is not None:
                self._persist()
            reservation = Reservation(
                number=self._used_requests,
                model=model,
                input_tokens=est_input_tokens,
                output_tokens=max_output_tokens,
                cost_usd=cost,
                reservation_id=reservation_id,
                fixed_cost_usd=fixed_cost,
                price=price,
            )
            self._reservations[reservation_id] = reservation
            return reservation

    def _reconcile_rolling(
        self,
        model: str,
        *,
        dimension: str,
        reserved: int,
        actual: int,
        reservation_id: str | None,
    ) -> int:
        """Append one usage adjustment to a standing ledger's immutable history."""
        assert self.rolling_window_seconds is not None
        if not reservation_id:
            raise BudgetExceeded("rolling reconciliation requires a reservation_id")
        if reserved < 0 or actual < 0:
            raise BudgetExceeded("token usage must be non-negative")
        delta = max(0, actual - reserved) if dimension == "input" else actual - reserved
        with self._lock, self._cross_process_lock():
            if self.state_path is None:
                self._recompute_rolling()
            if self.state_path is not None:
                refreshed = self._load_state()
                if refreshed is None:
                    raise BudgetExceeded(
                        f"budget ledger {self.state_path} disappeared; refusing to reconcile"
                    )
                self._refresh_from_state(refreshed)
            reservation = next(
                (event for event in self._events if event["id"] == reservation_id), None
            )
            if (
                reservation is None
                or reservation["kind"] != "reservation"
                or reservation["model"] != model
                or int(reservation[f"{dimension}_tokens"]) != reserved
            ):
                raise BudgetExceeded("rolling reconciliation reservation mismatch")
            price_data = reservation.get("price")
            price: Price | None
            if isinstance(price_data, dict):
                price = Price(
                    float(price_data.get("input_per_m", 0.0)),
                    float(price_data.get("output_per_m", 0.0)),
                )
            else:
                price = self.prices.get(model)
            if price is None:
                raise BudgetExceeded(f"no price for model {model!r}; refusing reconciliation")
            rate = price.input_per_m if dimension == "input" else price.output_per_m
            if any(
                event["kind"] == "reconciliation"
                and event["reservation_id"] == reservation_id
                and event["dimension"] == dimension
                for event in self._events
            ):
                raise BudgetExceeded("rolling reservation was already reconciled")
            cutoff = time.time() - self.rolling_window_seconds
            if float(reservation["at"]) <= cutoff:
                return 0
            cost_delta = delta / 1_000_000 * rate
            if delta:
                self._events.append(
                    {
                        "kind": "reconciliation",
                        "id": secrets.token_hex(16),
                        "at": time.time(),
                        "reservation_id": reservation_id,
                        "dimension": dimension,
                        "delta": delta,
                        "cost_delta": cost_delta,
                    }
                )
                if dimension == "input":
                    self._used_input += delta
                else:
                    self._used_output += delta
                self._used_cost += cost_delta
            if (
                self._used_input > self.max_input_tokens
                or self._used_output > self.max_output_tokens
                or self._used_cost > self.max_cost_usd + 1e-12
            ):
                self._exhausted = True
            if self.state_path is not None:
                self._persist()
        return delta

    def _check_fixed_reconciliation(
        self,
        model: str,
        *,
        dimension: str,
        reserved: int,
        reservation_id: str | None,
    ) -> None:
        """Reject duplicate/mismatched fixed reservations in this live process.

        Legacy fixed-ledger files keep their original schema. Their reservation
        IDs therefore provide idempotency for the live bridge process without
        rewriting historical authorization evidence.
        """
        if not reservation_id:
            return
        reservation = self._reservations.get(reservation_id)
        expected = (
            (reservation.input_tokens if dimension == "input" else reservation.output_tokens)
            if reservation is not None
            else None
        )
        if reservation is None or reservation.model != model or expected != reserved:
            raise BudgetExceeded("fixed reconciliation reservation mismatch")
        key = (reservation_id, dimension)
        if key in self._reconciled:
            raise BudgetExceeded("fixed reservation was already reconciled")
        self._reconciled.add(key)

    def reconcile_input(
        self,
        model: str,
        *,
        reserved_input: int,
        actual_input: int,
        reservation_id: str | None = None,
    ) -> int:
        """Charge the un-estimated part of a completed request (e.g. tools schema).

        The request already happened, so the delta is persisted even when it
        crosses a cap — the cap then refuses every FUTURE request. Returns the
        charged delta.
        """
        if self.rolling_window_seconds is not None:
            return self._reconcile_rolling(
                model,
                dimension="input",
                reserved=int(reserved_input),
                actual=int(actual_input),
                reservation_id=reservation_id,
            )
        delta = max(0, int(actual_input) - int(reserved_input))
        if delta == 0:
            return 0
        with self._lock, self._cross_process_lock():
            # QA Med fix: re-read like reserve() does - otherwise a reconcile in
            # one process persists stale counters and erases another process's
            # reservations.
            if self.state_path is not None:
                refreshed = self._load_state()
                if refreshed is None:
                    raise BudgetExceeded(
                        f"budget ledger {self.state_path} disappeared; refusing to reconcile"
                    )
                self._refresh_from_state(refreshed)
            self._check_fixed_reconciliation(
                model,
                dimension="input",
                reserved=int(reserved_input),
                reservation_id=reservation_id,
            )
            reservation = self._reservations.get(str(reservation_id)) if reservation_id else None
            if reservation is None or reservation.price is None:
                raise BudgetExceeded("fixed input reconciliation reservation mismatch")
            self._used_input += delta
            self._used_cost += delta / 1_000_000 * reservation.price.input_per_m
            # QA MED policy (explicit): ONE overshoot locks the authorization -
            # the overshooting request already happened, but nothing further may
            # transmit under an authorization whose cap was crossed.
            if (
                self._used_input > self.max_input_tokens
                or self._used_cost > self.max_cost_usd + 1e-12
            ):
                self._exhausted = True
            if self.state_path is not None:
                self._persist()
        return delta

    def reconcile_output(
        self,
        model: str,
        *,
        reserved_output: int,
        actual_output: int,
        reservation_id: str | None = None,
    ) -> int:
        """Reconcile a successful response's output reservation with real usage.

        Unlike request reservations, unused output allowance is returned after a
        successful response. A positive delta is persisted even when it crosses a
        cap, which locks future requests. Callers must not invoke this for failed
        upstream attempts or missing usage reports.
        """
        if self.rolling_window_seconds is not None:
            return self._reconcile_rolling(
                model,
                dimension="output",
                reserved=int(reserved_output),
                actual=int(actual_output),
                reservation_id=reservation_id,
            )
        if not reservation_id:
            raise BudgetExceeded("fixed output reconciliation requires a reservation_id")
        if reserved_output < 0 or actual_output < 0:
            raise BudgetExceeded("token usage must be non-negative")
        delta = int(actual_output) - int(reserved_output)
        with self._lock, self._cross_process_lock():
            if self.state_path is not None:
                refreshed = self._load_state()
                if refreshed is None:
                    raise BudgetExceeded(
                        f"budget ledger {self.state_path} disappeared; refusing to reconcile"
                    )
                self._refresh_from_state(refreshed)
            self._check_fixed_reconciliation(
                model,
                dimension="output",
                reserved=int(reserved_output),
                reservation_id=reservation_id,
            )
            reservation = self._reservations.get(str(reservation_id))
            if reservation is None or reservation.price is None:
                raise BudgetExceeded("fixed output reconciliation reservation mismatch")
            cost_delta = delta / 1_000_000 * reservation.price.output_per_m
            self._used_output += delta
            self._used_cost += cost_delta
            if (
                self._used_output > self.max_output_tokens
                or self._used_cost > self.max_cost_usd + 1e-12
            ):
                self._exhausted = True
            if self.state_path is not None:
                self._persist()
        return delta


Completer = Callable[[str, list[dict[str, Any]], int], dict[str, Any]]


def default_estimate(messages: list[dict[str, Any]]) -> int:
    """Rough input-token estimate: characters / 3, never below 1."""
    return max(1, sum(len(str(message.get("content") or "")) for message in messages) // 3)


@dataclass(slots=True)
class BudgetedCompleter:
    """The only supported path to a provider: reserve, then transmit once.

    There is no retry loop here on purpose. A retry is another outbound request
    and must take its own reservation, which is bounded by the same authorization.
    """

    budget: RequestBudget
    upstream: Completer
    estimate_input: Callable[..., int] = default_estimate

    def __call__(
        self, model: str, messages: list[dict[str, Any]], max_tokens: int, tools: Any = None
    ) -> dict[str, Any]:
        estimate = int(
            self.estimate_input(messages) + (len(json.dumps(tools)) // 3 if tools else 0)
        )
        reservation = self.budget.reserve(
            model,
            est_input_tokens=estimate,
            max_output_tokens=max_tokens,
        )
        # The slot is spent at this point even if the call below fails.
        result = self.upstream(model, messages, max_tokens)
        usage = result.setdefault("usage", {})
        actual_input = int(usage.get("prompt_tokens", 0) or 0)
        if actual_input:
            # Post-call reconciliation: charge what the estimate missed (the
            # tools schema is the usual gap). The authorization is already
            # spent; the ledger just becomes honest about it.
            self.budget.reconcile_input(
                model,
                reserved_input=reservation.input_tokens,
                actual_input=actual_input,
                reservation_id=reservation.reservation_id,
            )
        actual_output = int(usage.get("completion_tokens", 0) or 0)
        if actual_output > 0:
            self.budget.reconcile_output(
                model,
                reserved_output=reservation.output_tokens,
                actual_output=actual_output,
                reservation_id=reservation.reservation_id,
            )
        result["budget"] = {
            "request_number": reservation.number,
            "remaining_requests": self.budget.remaining_requests,
            "cost_usd": round(reservation.cost_usd, 8),
        }
        return result
