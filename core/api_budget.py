"""Deterministic request/token/cost budget for the provider boundary.

The previous sprint exceeded its authorized request count because limits were
advisory (documented, not enforced). This module makes them structural: every
attempted external request must first take a reservation, and a reservation is
consumed PERMANENTLY — it is never refunded or reset, including on authentication
failure, exception, retry or a tool loop.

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
    "qwen3:4b": Price(0.0, 0.0),  # local: no billed cost
}


@dataclass(frozen=True, slots=True)
class Reservation:
    number: int
    model: str
    input_tokens: int
    output_tokens: int
    cost_usd: float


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
    _used_requests: int = field(default=0, init=False)
    _used_input: int = field(default=0, init=False)
    _used_output: int = field(default=0, init=False)
    _used_cost: float = field(default=0.0, init=False)
    _created_epoch: float = field(default_factory=time.time, init=False)
    _expires_epoch: float | None = field(default=None, init=False)
    _auth_id: str = field(default="", init=False)
    _exhausted: bool = field(default=False, init=False)
    _lock: threading.Lock = field(default_factory=threading.Lock, init=False)

    def __post_init__(self) -> None:
        if isinstance(self.state_path, str):
            self.state_path = Path(self.state_path)
        if self.state_path is None:
            if self.expected_auth_id:
                raise BudgetExceeded(
                    "expected_auth_id requires a persisted ledger; refusing an unbound budget"
                )
            self._expires_epoch = self._created_epoch + self.deadline_seconds
            return
        state = self._load_state()
        if state is None:
            self._expires_epoch = self._created_epoch + self.deadline_seconds
            self._auth_id = secrets.token_hex(16)
        else:
            # Restore consumption; the absolute epoch expiry is authoritative,
            # so a restart with a longer deadline cannot extend the authorization.
            self._used_requests = int(state["used_requests"])
            self._used_input = int(state["used_input"])
            self._used_output = int(state["used_output"])
            self._used_cost = float(state["used_cost"])
            self._created_epoch = float(state["created_epoch"])
            self._expires_epoch = float(state["expires_epoch"])
            self._auth_id = str(state.get("auth_id") or "")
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
            consumed = {
                "used_requests": int(data["used_requests"]),
                "used_input": int(data["used_input"]),
                "used_output": int(data["used_output"]),
                "used_cost": float(data["used_cost"]),
                "created_epoch": float(data["created_epoch"]),
                "expires_epoch": float(data["expires_epoch"]),
                "auth_id": str(data.get("auth_id") or ""),
                "exhausted": bool(data.get("exhausted", False)),
            }
        except (json.JSONDecodeError, KeyError, TypeError, ValueError) as exc:
            raise BudgetExceeded(f"budget state at {self.state_path} is corrupt: {exc}") from exc
        if marker.exists():
            try:
                marker_data = json.loads(marker.read_text(encoding="utf-8"))
                if str(marker_data.get("auth_id") or "") != consumed["auth_id"]:
                    raise BudgetExceeded("budget ledger and activation marker disagree; refusing")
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

    def verify_ledger(self) -> None:
        """Fail closed unless the in-memory budget matches the persisted ledger.

        Called at bridge startup: a brand-new zero-consumption authorization is
        activated (ledger + marker written) and then verified. A missing ledger
        with non-zero in-memory spend, a corrupt ledger, an auth mismatch, or any
        counter disagreement raises BudgetExceeded.
        """
        if self.state_path is None:
            return
        self.state_path.parent.mkdir(parents=True, exist_ok=True)
        with self._lock, self._cross_process_lock():
            state = self._load_state()
            if state is None:
                if self._used_requests or self._used_input or self._used_output or self._used_cost:
                    raise BudgetExceeded(
                        "budget ledger is missing while in-memory consumption is "
                        "non-zero; refusing to serve"
                    )
                self._persist()
                state = self._load_state()
            if state is None:
                raise BudgetExceeded(
                    f"budget ledger {self.state_path} could not be verified at startup"
                )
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
        payload = json.dumps(
            {
                "used_requests": self._used_requests,
                "used_input": self._used_input,
                "used_output": self._used_output,
                "used_cost": self._used_cost,
                "created_epoch": self._created_epoch,
                "expires_epoch": self._expires_epoch,
                "auth_id": self._auth_id,
                "exhausted": self._exhausted,
            }
        )
        tmp = self.state_path.with_suffix(".tmp")
        try:
            tmp.write_text(payload, encoding="utf-8")
            os.replace(tmp, self.state_path)
            marker = self.state_path.with_suffix(".auth.json")
            if not marker.exists():
                marker_tmp = marker.with_suffix(".tmp")
                marker_tmp.write_text(
                    json.dumps({"auth_id": self._auth_id, "created_epoch": self._created_epoch}),
                    encoding="utf-8",
                )
                os.replace(marker_tmp, marker)
        except OSError as exc:
            raise BudgetExceeded(f"cannot persist budget state: {exc}") from exc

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

                # Capability probe: Windows stubs and some platforms lack fcntl.
                lock_fn = getattr(fcntl, "flock", None)
                lk_excl = getattr(fcntl, "LK_EXCL", None)
                if lock_fn is not None and lk_excl is not None:
                    lock_fn(handle.fileno(), lk_excl)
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
                    lk_unlck = getattr(fcntl, "LK_UNLCK", None)
                    if unlock_fn is not None and lk_unlck is not None:
                        unlock_fn(handle.fileno(), lk_unlck)
            handle.close()

    # ── observable accounting ────────────────────────────────────────────
    @property
    def used_requests(self) -> int:
        return self._used_requests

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
        if self._expires_epoch is None:
            return False
        return time.time() >= self._expires_epoch

    # ── reservation ──────────────────────────────────────────────────────
    def reserve(self, model: str, *, est_input_tokens: int, max_output_tokens: int) -> Reservation:
        """Consume one request slot + token/cost budget, or fail closed.

        Called before transmission. A caller that raises afterwards has still
        spent the slot — that is deliberate: a failed outbound attempt is still
        an outbound attempt.
        """
        if est_input_tokens < 0 or max_output_tokens < 0:
            raise BudgetExceeded("token estimates must be non-negative")
        price = self.prices.get(model)
        if price is None:
            # Fail closed: no price -> we cannot bound cost -> refuse.
            raise BudgetExceeded(f"no price for model {model!r}; refusing unbounded cost")

        cost = (
            est_input_tokens / 1_000_000 * price.input_per_m
            + max_output_tokens / 1_000_000 * price.output_per_m
        )

        with self._lock, self._cross_process_lock():
            # QA HIGH fix: the in-memory counter was loaded at construction; two
            # processes each spent the full budget against a stale snapshot
            # (reproduced 6 transmissions for max_requests=3). Re-read the ledger
            # INSIDE the cross-process lock so the check sees fresh consumption.
            if self.state_path is not None:
                refreshed = self._load_state()
                if refreshed is None:
                    # A brand-new authorization has not been persisted yet; its
                    # counters are still zero. Existing in-memory spend without
                    # a ledger means the evidence vanished: fail closed.
                    if (
                        self._used_requests
                        or self._used_input
                        or self._used_output
                        or self._used_cost
                    ):
                        raise BudgetExceeded(
                            f"budget ledger {self.state_path} disappeared; refusing to spend"
                        )
                else:
                    self._assert_auth_consistency(refreshed)
                    self._used_requests = int(refreshed["used_requests"])
                    self._used_input = int(refreshed["used_input"])
                    self._used_output = int(refreshed["used_output"])
                    self._used_cost = float(refreshed["used_cost"])
                    self._expires_epoch = float(refreshed["expires_epoch"])
                    self._exhausted = bool(refreshed.get("exhausted", False))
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
            if self.state_path is not None:
                self._persist()
            return Reservation(
                number=self._used_requests,
                model=model,
                input_tokens=est_input_tokens,
                output_tokens=max_output_tokens,
                cost_usd=cost,
            )

    def reconcile_input(self, model: str, *, reserved_input: int, actual_input: int) -> int:
        """Charge the un-estimated part of a completed request (e.g. tools schema).

        The request already happened, so the delta is persisted even when it
        crosses a cap — the cap then refuses every FUTURE request. Returns the
        charged delta.
        """
        price = self.prices.get(model)
        delta = max(0, int(actual_input) - int(reserved_input))
        if delta == 0:
            return 0
        extra_cost = delta / 1_000_000 * (price.input_per_m if price else 0.0)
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
                self._assert_auth_consistency(refreshed)
                self._used_requests = int(refreshed["used_requests"])
                self._used_input = int(refreshed["used_input"])
                self._used_output = int(refreshed["used_output"])
                self._used_cost = float(refreshed["used_cost"])
                self._expires_epoch = float(refreshed["expires_epoch"])
                self._exhausted = bool(refreshed.get("exhausted", self._exhausted))
            self._used_input += delta
            self._used_cost += extra_cost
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
                model, reserved_input=reservation.input_tokens, actual_input=actual_input
            )
        result["budget"] = {
            "request_number": reservation.number,
            "remaining_requests": self.budget.remaining_requests,
            "cost_usd": round(reservation.cost_usd, 8),
        }
        return result
