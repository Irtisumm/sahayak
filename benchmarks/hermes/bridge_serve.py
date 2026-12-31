"""Lead-controlled Model Bridge server for container acceptance runs.

Holds the ONLY provider key (from the owner's ACL-restricted bench file) and the
ONE persisted authorization ledger. Container workers authenticate with the
loopback token passed via their environment - never a provider key.
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

WT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(WT))
sys.path.insert(0, str(WT / "benchmarks" / "cloud"))


def _bridge_credential() -> str:
    """Read the owner-provided credential lazily from env or the ACL file."""
    try:
        from _creds import resolve  # type: ignore[import-not-found]
    except ModuleNotFoundError:
        return os.environ.get("TOKEN_HARBOR_API_KEY", "").strip()
    return str(resolve("TOKEN_HARBOR_API_KEY"))


import httpx  # noqa: E402

from core.api_budget import Price, RequestBudget  # noqa: E402
from core.model_bridge import (  # noqa: E402
    BridgeConfig,
    BridgeHTTPServer,
    BridgeServer,
    ProviderSelection,
)
from core.models.provider_registry import canonical_config_hash  # noqa: E402
from core.models.provider_repository import ProviderRepository  # noqa: E402

# Fixed acceptance ledgers remain untouched as audit evidence. Normal operation
# uses this separately activated rolling authorization; the launcher never mints
# or renews it and the activation marker binds every cap below. These are the
# owner-approved ceilings; env overrides may only lower them.
DAILY_WINDOW_SECONDS = 86_400.0
# Owner-authorized rolling ceilings (2026-12-20). Environment values may only
# LOWER these; raising them again requires explicit owner approval.
DAILY_MAX_REQUESTS = 2000
DAILY_MAX_INPUT = 30_000_000
DAILY_MAX_OUTPUT = 1_500_000
DAILY_MAX_COST = 2.0
LEDGER = WT / "benchmarks" / "hermes" / "daily_budget.json"


@dataclass(frozen=True, slots=True)
class BridgeLimits:
    max_requests: int
    max_input_tokens: int
    max_output_tokens: int
    max_cost_usd: float


def bridge_limits_from_env(env: dict[str, str] | None = None) -> BridgeLimits:
    """Return the active rolling cap; env may only lower the approved ceilings."""
    source = os.environ if env is None else env

    def lower_int(name: str, default: int) -> int:
        raw = source.get(name, "").strip()
        if not raw:
            return default
        try:
            value = int(raw)
        except ValueError as exc:
            raise ValueError(f"{name} must be an integer") from exc
        if value < 1 or value > default:
            raise ValueError(f"{name} must be between 1 and {default}")
        return value

    max_requests = lower_int("SAHAYAK_BRIDGE_MAX_REQUESTS", DAILY_MAX_REQUESTS)
    max_input = lower_int("SAHAYAK_BRIDGE_MAX_INPUT_TOKENS", DAILY_MAX_INPUT)
    max_output = lower_int("SAHAYAK_BRIDGE_MAX_OUTPUT_TOKENS", DAILY_MAX_OUTPUT)
    raw_cost = source.get("SAHAYAK_BRIDGE_MAX_COST_USD", "").strip()
    if raw_cost:
        try:
            max_cost = float(raw_cost)
        except ValueError as exc:
            raise ValueError("SAHAYAK_BRIDGE_MAX_COST_USD must be a number") from exc
        if not math.isfinite(max_cost) or max_cost <= 0 or max_cost > DAILY_MAX_COST:
            raise ValueError(f"SAHAYAK_BRIDGE_MAX_COST_USD must be > 0 and <= {DAILY_MAX_COST}")
    else:
        max_cost = DAILY_MAX_COST
    return BridgeLimits(
        max_requests=max_requests,
        max_input_tokens=max_input,
        max_output_tokens=max_output,
        max_cost_usd=max_cost,
    )


def bridge_host_from_env() -> str:
    """Bind loopback locally or one explicit VPS gateway IP; never a wildcard."""

    raw = os.environ.get("SAHAYAK_BRIDGE_HOST", "127.0.0.1").strip()
    try:
        host = ipaddress.ip_address(raw)
    except ValueError as exc:
        raise ValueError("SAHAYAK_BRIDGE_HOST must be one explicit IP address") from exc
    if host.is_unspecified or host.is_multicast:
        raise ValueError("SAHAYAK_BRIDGE_HOST refuses wildcard/multicast listeners")
    return str(host)


PRODUCTION_VISIBLE_MODEL = "sahayak-qwen37-flash"


def bridge_visible_model_from_env() -> str:
    """Return the stable Hermes alias, independent of the upstream provider."""

    raw = os.environ.get("SAHAYAK_BRIDGE_VISIBLE_MODEL", PRODUCTION_VISIBLE_MODEL).strip()
    if raw != PRODUCTION_VISIBLE_MODEL:
        raise ValueError(
            "SAHAYAK_BRIDGE_VISIBLE_MODEL must keep the fixed legacy Hermes alias "
            f"{PRODUCTION_VISIBLE_MODEL!r}, got {raw!r}"
        )
    return raw


class _BridgeProviderRuntime:
    """Trusted owner-scoped resolver and credential-safe HTTP completer."""

    def __init__(
        self,
        settings: Any,
        session_factory: Any,
        *,
        repository_factory: Any = ProviderRepository,
    ) -> None:
        from core.deps import _OwnerResolver, _ProviderSelector

        self._session_factory = session_factory
        self._owner_resolver = _OwnerResolver(session_factory, settings.owner_telegram_id)
        self._selector = _ProviderSelector(session_factory, self._owner_resolver)
        self._master_key = settings.master_encryption_key
        self._repository_factory = repository_factory

    async def resolve_selection(
        self,
        *,
        selection_id: str | None,
        selection_version: int | None = None,
        selection_config_hash: str | None = None,
    ) -> ProviderSelection:
        """Resolve a current active owner provider, historical snapshot, or route."""
        is_snapshot = selection_version is not None or selection_config_hash is not None
        if is_snapshot:
            if (
                not isinstance(selection_version, int)
                or isinstance(selection_version, bool)
                or selection_version < 1
                or not isinstance(selection_config_hash, str)
                or not selection_config_hash
            ):
                raise RuntimeError("provider snapshot is incomplete")
            if selection_id is None or selection_id == "legacy-approved-token-harbor":
                raise RuntimeError("historical provider selection is not authorized")
            provider = await self._selector.select_snapshot(
                provider_id=selection_id,
                version=selection_version,
                config_hash=selection_config_hash,
            )
            if provider is None or provider.status == "revoked":
                raise RuntimeError("historical provider selection is unavailable")
            historical_snapshot = True
        else:
            owner_id = await self._owner_resolver.resolve_owner_id()
            if owner_id is None:
                raise RuntimeError("owner identity is unavailable")
            current_id = await self._selector.load_active_selection()
            async with self._session_factory() as session:
                repository = self._repository_factory(session, owner_id)
                if current_id is None:
                    provider = await repository.get_active()
                elif selection_id is not None and selection_id != current_id:
                    raise RuntimeError("provider selection is no longer current")
                else:
                    provider = await repository.get(current_id)
            if provider is None:
                if selection_id is not None:
                    raise RuntimeError("provider selection is no longer current")
                legacy_model = os.environ.get("LLM_MODEL_CLOUD", "openai/qwen3.7-flash").strip()
                legacy_url = os.environ.get(
                    "LLM_CLOUD_BASE_URL", "https://tokenharbor.ai/v1"
                ).strip()
                legacy_authorized = os.environ.get("LLM_ALLOW_CLOUD", "").strip().casefold()
                if (
                    legacy_authorized not in {"1", "true", "yes", "on"}
                    or legacy_model not in {"openai/qwen3.7-flash", "openai/sahayak-qwen37-flash"}
                    or legacy_url != "https://tokenharbor.ai/v1"
                    or not _bridge_credential()
                ):
                    raise RuntimeError(
                        "no active provider or authorized legacy route is configured"
                    )
                return ProviderSelection(
                    provider_id="legacy-approved-token-harbor",
                    provider_name="Approved legacy provider",
                    model_id="qwen3.7-flash",
                    base_url=legacy_url,
                    auth_ref=None,
                    pricing_in_per_million=0.03,
                    pricing_out_per_million=0.13,
                    context_window=1_000_000,
                    max_output_tokens=min(DAILY_MAX_OUTPUT, 65_536),
                    timeout_seconds=60.0,
                    capabilities=("chat", "tools"),
                    config_hash="approved-legacy-route-v1",
                    version=1,
                )
            if provider.provider_type not in {"llm", "custom"}:
                raise RuntimeError("active provider is unavailable")
            if provider.status != "active" or provider.validated_at is None:
                raise RuntimeError("active provider is not validated")
            if canonical_config_hash(provider) != provider.config_hash:
                raise RuntimeError("active provider configuration is stale")
            historical_snapshot = False

        pricing = provider.pricing
        if (
            not pricing.approved
            or not pricing.reviewed_by.strip()
            or pricing.reviewed_at.tzinfo is None
        ):
            raise RuntimeError("provider pricing is not approved")
        if pricing.accounting_model == "token":
            if pricing.input_per_million_usd is None or pricing.output_per_million_usd is None:
                raise RuntimeError("provider token pricing is incomplete")
            input_price = float(pricing.input_per_million_usd)
            output_price = float(pricing.output_per_million_usd)
            fixed_cost = 0.0
            included_input = None
            included_output = None
        elif pricing.accounting_model == "fixed_subscription":
            if (
                pricing.fixed_cost_usd is None
                or pricing.included_input_tokens is None
                or pricing.included_output_tokens is None
            ):
                raise RuntimeError("provider subscription pricing is incomplete")
            input_price = 0.0
            output_price = 0.0
            fixed_cost = float(pricing.fixed_cost_usd)
            included_input = int(pricing.included_input_tokens)
            included_output = int(pricing.included_output_tokens)
        else:
            raise RuntimeError("provider pricing model is unsupported")
        return ProviderSelection(
            provider_id=provider.id,
            provider_name=provider.name,
            model_id=provider.model_id,
            base_url=provider.base_url,
            auth_ref=provider.secret_id,
            pricing_in_per_million=input_price,
            pricing_out_per_million=output_price,
            context_window=provider.context_window,
            max_output_tokens=provider.max_output_tokens,
            timeout_seconds=provider.timeout_seconds,
            capabilities=tuple(provider.capabilities),
            config_hash=provider.config_hash,
            version=provider.version,
            historical_snapshot=historical_snapshot,
            pricing_model=pricing.accounting_model,
            fixed_cost_usd=fixed_cost,
            included_input_tokens=included_input,
            included_output_tokens=included_output,
        )

    async def complete(
        self,
        selection: ProviderSelection,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        tool_choice: Any = None,
    ) -> dict[str, Any]:
        """Revalidate and invoke the approved provider without exposing its key."""
        if selection.provider_id == "legacy-approved-token-harbor":
            return await self.legacy_complete(messages, max_tokens, tools, tool_choice)
        from core.security.crypto import SecretVault
        from core.security.pinned_http import create_pinned_async_client

        if not selection.historical_snapshot:
            try:
                current_id = await self._selector.load_active_selection()
            except Exception:
                raise RuntimeError("provider selection could not be verified") from None
            if current_id != selection.provider_id:
                raise RuntimeError("provider selection is no longer current")
        owner_id = await self._owner_resolver.resolve_owner_id()
        if owner_id is None:
            raise RuntimeError("owner identity is unavailable")
        async with self._session_factory() as session:
            repository = self._repository_factory(session, owner_id)
            if selection.historical_snapshot:
                provider = await repository.get_snapshot(
                    selection.provider_id, selection.version, selection.config_hash
                )
            else:
                provider = await repository.get(selection.provider_id)
        if (
            provider is None
            or provider.provider_type not in {"llm", "custom"}
            or provider.status == "revoked"
            or (not selection.historical_snapshot and provider.status != "active")
            or provider.validated_at is None
            or provider.version != selection.version
            or provider.config_hash != selection.config_hash
            or canonical_config_hash(provider) != selection.config_hash
        ):
            raise RuntimeError("provider configuration changed before completion")

        api_key: str | None = None
        if provider.auth_method == "secret_ref":
            if not self._master_key or not provider.secret_id:
                raise RuntimeError("provider credential is unavailable")
            scheme, separator, secret_id = provider.secret_id.partition("://")
            if not separator or scheme not in {"secret", "vault"} or not secret_id:
                raise RuntimeError("provider credential reference is invalid")
            async with self._session_factory() as session:
                api_key = await SecretVault(session, self._master_key).resolve(
                    secret_id, str(owner_id), "llm_provider"
                )
        elif provider.auth_method != "none" or provider.secret_id is not None:
            raise RuntimeError("provider authentication is invalid")

        payload: dict[str, Any] = {
            "model": provider.model_id,
            "messages": messages,
            "max_tokens": max_tokens,
        }
        if tools:
            payload["tools"] = tools
        if tool_choice is not None:
            payload["tool_choice"] = tool_choice
        headers = {"Content-Type": "application/json"}
        if api_key is not None:
            headers["Authorization"] = f"Bearer {api_key}"
        try:
            async with create_pinned_async_client(
                timeout=httpx.Timeout(
                    min(float(provider.timeout_seconds), selection.timeout_seconds)
                )
            ) as client:
                response = await client.post(
                    f"{provider.base_url.rstrip('/')}/chat/completions",
                    headers=headers,
                    json=payload,
                )
            response.raise_for_status()
            body = response.json()
            choice = body["choices"][0]
            message = choice["message"]
            usage = body.get("usage")
        except Exception:
            raise RuntimeError("provider completion failed") from None
        if not isinstance(message, dict):
            raise RuntimeError("provider returned an invalid completion")
        result_message: dict[str, Any] = {
            "role": "assistant",
            "content": str(message.get("content") or ""),
        }
        if isinstance(message.get("tool_calls"), list):
            result_message["tool_calls"] = message["tool_calls"]
        return {
            "message": result_message,
            "finish_reason": str(choice.get("finish_reason") or "stop"),
            "usage": usage if isinstance(usage, dict) else {},
        }

    async def legacy_complete(
        self,
        messages: list[dict[str, Any]],
        max_tokens: int,
        tools: list[dict[str, Any]] | None,
        tool_choice: Any = None,
    ) -> dict[str, Any]:
        """Complete only through the explicitly authorized legacy Token Harbor route."""
        legacy_model_id = os.environ.get("LLM_MODEL_CLOUD", "openai/qwen3.7-flash").strip()
        legacy_base_url = os.environ.get("LLM_CLOUD_BASE_URL", "https://tokenharbor.ai/v1").strip()
        if os.environ.get("LLM_ALLOW_CLOUD", "true").strip().casefold() not in {
            "1",
            "true",
            "yes",
            "on",
        }:
            raise RuntimeError("legacy provider route is not authorized")
        if legacy_model_id not in {
            "openai/qwen3.7-flash",
            "openai/sahayak-qwen37-flash",
        }:
            raise RuntimeError("legacy provider model does not match the authorized Hermes route")
        if legacy_base_url != "https://tokenharbor.ai/v1":
            raise RuntimeError("legacy provider endpoint does not match the authorized route")
        api_key = _bridge_credential()
        if not api_key:
            raise RuntimeError("legacy provider credential is unavailable")
        kwargs: dict[str, Any] = {
            "model": legacy_model_id,
            "api_base": legacy_base_url,
            "api_key": api_key,
            "messages": messages,
            "max_tokens": max_tokens,
            "num_retries": 0,
            "timeout": 60.0,
            "drop_params": True,
        }
        if tools:
            kwargs["tools"] = tools
        if tool_choice is not None:
            kwargs["tool_choice"] = tool_choice
        try:
            import litellm

            litellm.suppress_debug_info = True
            litellm.num_retries = 0
            response = litellm.completion(**kwargs)
            choice = response.choices[0]
            message = choice.message
            out_message: dict[str, Any] = {
                "role": "assistant",
                "content": message.content or "",
            }
            tool_calls = getattr(message, "tool_calls", None)
            if tool_calls:
                out_message["tool_calls"] = [
                    {
                        "id": call.id,
                        "type": "function",
                        "function": {
                            "name": call.function.name,
                            "arguments": call.function.arguments,
                        },
                    }
                    for call in tool_calls
                ]
            usage = getattr(response, "usage", None)
            return {
                "message": out_message,
                "finish_reason": getattr(choice, "finish_reason", None) or "stop",
                "usage": {
                    "prompt_tokens": int(getattr(usage, "prompt_tokens", 0) or 0),
                    "completion_tokens": int(getattr(usage, "completion_tokens", 0) or 0),
                    "total_tokens": int(getattr(usage, "total_tokens", 0) or 0),
                },
            }
        except Exception:
            raise RuntimeError("legacy provider completion failed") from None


def _build_production_config(
    *,
    token: str,
    host: str,
    port: int,
    max_output_tokens: int,
    budget: RequestBudget,
    settings: Any,
    session_factory: Any,
    visible_model: str,
) -> BridgeConfig:
    runtime = _BridgeProviderRuntime(settings, session_factory)
    return BridgeConfig(
        token=token,
        host=host,
        port=port,
        max_output_tokens=max_output_tokens,
        budget=budget,
        visible_models=frozenset({visible_model}),
        provider_selection_resolver=runtime,
        dynamic_completer=runtime.complete,
    )


def main() -> int:
    ledger = LEDGER
    configured_ledger = os.environ.get("SAHAYAK_BRIDGE_LEDGER", "").strip()
    if configured_ledger:
        candidate = Path(configured_ledger).expanduser()
        if not candidate.is_absolute() or candidate.suffix.lower() != ".json":
            print("REFUSED: SAHAYAK_BRIDGE_LEDGER must be an absolute JSON path", flush=True)
            return 2
        ledger = candidate.resolve()
    marker = ledger.with_suffix(".auth.json")
    # These checks deliberately precede RequestBudget construction. Together
    # with expected_auth_id they make activation/recreation impossible even if
    # the ledger disappears during startup.
    if not ledger.is_file() or not marker.is_file():
        print(f"STOP: authorization ledger or marker missing ({ledger}); refusing", flush=True)
        return 2
    try:
        marker_data = json.loads(marker.read_text(encoding="utf-8"))
        expected_auth_id = str(marker_data.get("auth_id") or "")
    except (json.JSONDecodeError, OSError, AttributeError):
        print("STOP: authorization marker is unreadable; refusing", flush=True)
        return 2
    if not expected_auth_id:
        print("STOP: authorization marker has no auth_id; refusing", flush=True)
        return 2

    # The bridge legacy credential is read lazily by the resolver only when
    # there is no persisted active provider; registry providers use vault refs.
    token = os.environ.get("SAHAYAK_BRIDGE_TOKEN", "").strip()
    if not token:
        print("REFUSED: SAHAYAK_BRIDGE_TOKEN absent", flush=True)
        return 2

    try:
        limits = bridge_limits_from_env()
    except ValueError as exc:
        print(f"REFUSED: {exc}", flush=True)
        return 2
    budget = RequestBudget(
        max_requests=limits.max_requests,
        max_input_tokens=limits.max_input_tokens,
        max_output_tokens=limits.max_output_tokens,
        max_cost_usd=limits.max_cost_usd,
        deadline_seconds=DAILY_WINDOW_SECONDS,
        rolling_window_seconds=DAILY_WINDOW_SECONDS,
        prices={"qwen3.7-flash": Price(0.03, 0.13)},
        state_path=ledger,
        expected_auth_id=expected_auth_id,
    )
    if budget.exhausted or budget.remaining_requests <= 0:
        print(f"STOP: rolling authorization currently exhausted ({ledger})", flush=True)
        return 1
    print(f"bridge up: rolling requests={budget.used_requests}/{limits.max_requests}", flush=True)

    # Thinking models burn output tokens on reasoning, and native document
    # skills can emit sizeable tool arguments. A 2048-token response cap was
    # observed cutting a PDF action off mid-JSON; keep the rolling daily output
    # cap unchanged while allowing one complete native-skill action.
    max_out = int(os.environ.get("SAHAYAK_BRIDGE_MAX_OUTPUT", "16384"))
    print(f"bridge inference: per-response output cap={max_out}", flush=True)
    try:
        host = bridge_host_from_env()
        visible_model = bridge_visible_model_from_env()
    except ValueError as exc:
        print(f"REFUSED: {exc}", flush=True)
        return 2
    print(f"bridge inference: single Hermes-visible model={visible_model}", flush=True)
    try:
        from core.config import Settings
        from core.db.session import build_session_factory

        settings = Settings(_env_file=None)
        session_factory = build_session_factory(settings.database_url)
    except Exception:
        print("REFUSED: provider database configuration is unavailable", flush=True)
        return 2
    config = _build_production_config(
        token=token,
        host=host,
        port=8791,
        max_output_tokens=max_out,
        budget=budget,
        settings=settings,
        session_factory=session_factory,
        visible_model=visible_model,
    )
    server = BridgeHTTPServer(
        (config.host, config.port),
        BridgeServer(config, expected_auth_id=expected_auth_id).make_handler(),
    )
    threading.Thread(target=server.serve_forever, daemon=True).start()

    try:
        while True:
            # Reservations fail closed at the active-window caps. Do not stop the
            # standing bridge: capacity returns as old usage ages past 24 hours.
            time.sleep(30)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
    print("bridge stopped", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
