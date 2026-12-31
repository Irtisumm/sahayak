"""Safe lifecycle management for externally configured model providers.

Persistence and probing are deliberately injected. This module has no network
or secret-store defaults and passes probes only a non-sensitive synthetic prompt.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import ipaddress
import json
import math
import re
from collections.abc import Callable, Sequence
from contextlib import AbstractAsyncContextManager
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Literal, Protocol
from urllib.parse import urlsplit

ProviderStatus = Literal[
    "registered",
    "pending_validation",
    "validated",
    "active",
    "fallback",
    "disabled",
    "unhealthy",
    "revoked",
]
AuthMethod = Literal["none", "secret_ref"]
AccountingModel = Literal["token", "fixed_subscription"]

MAX_TIMEOUT_SECONDS = 120.0
MAX_CONTEXT_WINDOW = 2_000_000
MAX_OUTPUT_TOKENS = 64_000
MAX_CONCURRENCY = 128
_MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,199}$")
_SECRET_REF_RE = re.compile(r"^(?:secret|vault)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")


class ProviderRegistryError(ValueError):
    """Base error for rejected provider lifecycle operations."""


class ProviderValidationError(ProviderRegistryError):
    """Provider configuration failed a safety or policy check."""


class ProviderNotFound(ProviderRegistryError):
    """The requested provider does not exist."""


class DuplicateProviderName(ProviderRegistryError):
    """Provider names must be unique without regard to letter case."""


class StaleApproval(ProviderRegistryError):
    """The approval does not match the provider's current immutable config."""


class ConcurrentProviderUpdate(ProviderRegistryError):
    """Optimistic compare-and-set detected a concurrent provider update."""


class InvalidTransition(ProviderRegistryError):
    """The requested lifecycle transition is not permitted."""


@dataclass(frozen=True, slots=True)
class PricingMetadata:
    """Reviewed provider billing terms persisted in the immutable config hash.

    Token pricing is USD per million tokens. Fixed subscription pricing bills the
    full fixed fee per attempted inference and separately bounds included input
    and output tokens; it is never interpreted as free or unlimited.
    """

    input_per_million_usd: float | None
    output_per_million_usd: float | None
    reviewed_by: str
    reviewed_at: datetime
    approved: bool = True
    accounting_model: AccountingModel = "token"
    fixed_cost_usd: float | None = None
    included_input_tokens: int | None = None
    included_output_tokens: int | None = None


class ProviderConfigProtocol(Protocol):
    """Read-only structural shape for provider configs consumed by adapters."""

    @property
    def id(self) -> str: ...

    @property
    def name(self) -> str: ...

    @property
    def provider_type(self) -> str: ...

    @property
    def base_url(self) -> str: ...

    @property
    def model_id(self) -> str: ...

    @property
    def auth_method(self) -> AuthMethod: ...

    @property
    def secret_id(self) -> str | None: ...

    @property
    def capabilities(self) -> tuple[str, ...]: ...

    @property
    def context_window(self) -> int: ...

    @property
    def max_output_tokens(self) -> int: ...

    @property
    def timeout_seconds(self) -> float: ...

    @property
    def concurrency_limit(self) -> int: ...

    @property
    def pricing(self) -> PricingMetadata: ...

    @property
    def status(self) -> ProviderStatus: ...

    @property
    def fallback_priority(self) -> int: ...

    @property
    def config_hash(self) -> str: ...

    @property
    def version(self) -> int: ...

    @property
    def validated_at(self) -> datetime | None: ...


@dataclass(frozen=True, slots=True)
class ProviderConfig:
    """Immutable provider record; credentials are represented only by a reference."""

    id: str
    name: str
    provider_type: str
    base_url: str
    model_id: str
    auth_method: AuthMethod
    secret_id: str | None
    capabilities: tuple[str, ...]
    context_window: int
    max_output_tokens: int
    timeout_seconds: float
    concurrency_limit: int
    pricing: PricingMetadata
    status: ProviderStatus = "registered"
    fallback_priority: int = 100
    config_hash: str = ""
    version: int = 0
    validated_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class ProbeMessage:
    role: Literal["user"]
    content: str


@dataclass(frozen=True, slots=True)
class ActivationProposal:
    """Frozen, versioned configuration fingerprint presented for approval."""

    provider_id: str
    config_hash: str
    version: int


@dataclass(frozen=True, slots=True)
class EndpointResolution:
    """Resolver evidence required to approve DNS-backed public endpoints."""

    dnssec_validated: bool
    addresses: tuple[str, ...]


class ProviderRepository(Protocol):
    """Persistence with serialized transactions and optimistic compare-and-set."""

    async def add(self, provider: ProviderConfig) -> ProviderConfig: ...

    async def get(self, provider_id: str) -> ProviderConfig | None: ...

    async def list(self) -> Sequence[ProviderConfig]: ...

    async def update(
        self, provider: ProviderConfig, *, expected_version: int
    ) -> ProviderConfig: ...

    def transaction(self) -> AbstractAsyncContextManager[None]: ...

    def activation_transaction(self) -> AbstractAsyncContextManager[None]: ...


class ProviderProbe(Protocol):
    """Injected bounded callback; messages contain only synthetic test content."""

    async def __call__(
        self, provider: ProviderConfigProtocol, messages: tuple[ProbeMessage, ...]
    ) -> bool: ...


EndpointValidator = Callable[[str], EndpointResolution]
_SYNTHETIC_MESSAGES = (ProbeMessage(role="user", content="Reply with exactly: provider-check-ok."),)


class ProviderRegistry:
    """Own validation, approval and state transitions for provider records."""

    def __init__(
        self,
        repository: ProviderRepository,
        probe: ProviderProbe,
        *,
        approved_pricing: dict[tuple[str, str], PricingMetadata],
        endpoint_validator: EndpointValidator | None = None,
        allow_loopback_http: bool = False,
    ) -> None:
        self._repository = repository
        self._probe = probe
        self._approved_pricing = dict(approved_pricing)
        self._endpoint_validator = endpoint_validator
        self._allow_loopback_http = allow_loopback_http

    async def register(self, provider: ProviderConfig) -> ProviderConfig:
        self._validate_config(provider)
        if provider.status != "registered" or provider.version not in (0, 1):
            raise ProviderValidationError("new providers must start registered at version 0 or 1")
        digest = canonical_config_hash(provider)
        candidate = replace(
            provider, status="registered", config_hash=digest, version=1, validated_at=None
        )
        async with self._repository.transaction():
            existing = await self._repository.list()
            if any(item.name.casefold() == provider.name.casefold() for item in existing):
                raise DuplicateProviderName("provider name already exists")
            return await self._repository.add(candidate)

    async def validate(self, provider_id: str) -> ProviderConfig:
        async with self._repository.transaction():
            provider = await self._get(provider_id)
            if provider.status not in ("registered", "unhealthy"):
                raise InvalidTransition("only registered or unhealthy providers can be validated")
            pending = replace(provider, status="pending_validation", version=provider.version + 1)
            await self._repository.update(pending, expected_version=provider.version)
        healthy = await self._run_probe(pending)
        async with self._repository.transaction():
            current = await self._get(provider_id)
            if current.version != pending.version or current.status != "pending_validation":
                raise StaleApproval("provider changed while validation was running")
            now = datetime.now(UTC)
            result = replace(
                current,
                status="validated" if healthy else "unhealthy",
                validated_at=now if healthy else None,
                version=current.version + 1,
            )
            return await self._repository.update(result, expected_version=current.version)

    async def propose_activation(self, provider_id: str) -> ActivationProposal:
        provider = await self._get(provider_id)
        if provider.status not in ("validated", "fallback"):
            raise InvalidTransition("only validated or fallback providers can be proposed")
        digest = canonical_config_hash(provider)
        if digest != provider.config_hash:
            raise StaleApproval("stored provider hash does not match its configuration")
        return ActivationProposal(provider_id, digest, provider.version)

    async def activate(self, proposal: ActivationProposal, approved_hash: str) -> ProviderConfig:
        if not hmac.compare_digest(proposal.config_hash, approved_hash):
            raise StaleApproval("approval hash does not match the proposed configuration")
        candidate = await self._get(proposal.provider_id)
        self._verify_proposal(candidate, proposal)
        if candidate.status not in ("validated", "fallback"):
            raise InvalidTransition("provider is not eligible for activation")
        healthy = await self._run_probe(candidate)
        if not healthy:
            async with self._repository.transaction():
                current = await self._get(proposal.provider_id)
                self._verify_proposal(current, proposal)
                failed = replace(current, status="unhealthy", version=current.version + 1)
                return await self._repository.update(failed, expected_version=current.version)
        activation_transaction = getattr(self._repository, "activation_transaction", None)
        if not callable(activation_transaction):
            raise ProviderRegistryError("provider-wide activation serialization is not configured")
        async with activation_transaction():
            target = await self._get(proposal.provider_id)
            self._verify_proposal(target, proposal)
            if target.status not in ("validated", "fallback"):
                raise InvalidTransition("provider is not eligible for activation")
            records = await self._repository.list()
            actives = [item for item in records if item.status == "active" and item.id != target.id]
            if len(actives) > 1:
                raise ProviderRegistryError(
                    "repository violates the single-active-provider invariant"
                )
            previous = actives[0] if actives else None
            if previous is not None:
                await self._repository.update(
                    replace(previous, status="fallback", version=previous.version + 1),
                    expected_version=previous.version,
                )
            switched = replace(target, status="active", version=target.version + 1)
            return await self._repository.update(switched, expected_version=target.version)

    @staticmethod
    def _verify_proposal(target: ProviderConfigProtocol, proposal: ActivationProposal) -> None:
        actual_hash = canonical_config_hash(target)
        if (
            target.version != proposal.version
            or target.config_hash != proposal.config_hash
            or actual_hash != proposal.config_hash
        ):
            raise StaleApproval("provider changed after activation was proposed")

    async def disable(self, provider_id: str) -> ProviderConfig:
        return await self._set_terminal_or_disabled(provider_id, "disabled")

    async def revoke(self, provider_id: str) -> ProviderConfig:
        return await self._set_terminal_or_disabled(provider_id, "revoked")

    async def list_providers(self) -> tuple[ProviderConfig, ...]:
        records = await self._repository.list()
        return tuple(sorted(records, key=lambda p: (p.fallback_priority, p.name.casefold(), p.id)))

    async def _set_terminal_or_disabled(
        self, provider_id: str, status: Literal["disabled", "revoked"]
    ) -> ProviderConfig:
        async with self._repository.transaction():
            provider = await self._get(provider_id)
            if provider.status == "revoked":
                raise InvalidTransition("revoked providers cannot be changed")
            if provider.status == "active":
                raise InvalidTransition(
                    "active provider must be switched or disabled through approval"
                )
            result = replace(provider, status=status, version=provider.version + 1)
            return await self._repository.update(result, expected_version=provider.version)

    async def _run_probe(self, provider: ProviderConfigProtocol) -> bool:
        try:
            return bool(
                await asyncio.wait_for(
                    self._probe(provider, _SYNTHETIC_MESSAGES),
                    timeout=min(provider.timeout_seconds, MAX_TIMEOUT_SECONDS),
                )
            )
        except Exception:
            return False

    async def _get(self, provider_id: str) -> ProviderConfig:
        provider = await self._repository.get(provider_id)
        if provider is None:
            raise ProviderNotFound("provider not found")
        return provider

    def _validate_config(self, provider: ProviderConfigProtocol) -> None:
        if not provider.id or not provider.id.strip():
            raise ProviderValidationError("provider id is required")
        if not provider.name or not provider.name.strip() or len(provider.name) > 120:
            raise ProviderValidationError("provider name must be 1-120 characters")
        if not provider.provider_type or not re.fullmatch(
            r"[a-z][a-z0-9_-]{0,39}", provider.provider_type
        ):
            raise ProviderValidationError("provider type has invalid syntax")
        if not _MODEL_ID_RE.fullmatch(provider.model_id):
            raise ProviderValidationError("model id has invalid syntax")
        if not provider.capabilities or any(
            not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", capability)
            for capability in provider.capabilities
        ):
            raise ProviderValidationError("capabilities must be non-empty identifiers")
        if len(set(provider.capabilities)) != len(provider.capabilities):
            raise ProviderValidationError("provider capabilities must be unique")
        if not 1 <= provider.context_window <= MAX_CONTEXT_WINDOW:
            raise ProviderValidationError("provider context window outside supported bounds")
        if not 1 <= provider.max_output_tokens <= min(MAX_OUTPUT_TOKENS, provider.context_window):
            raise ProviderValidationError("provider max output tokens outside supported bounds")
        if (
            not math.isfinite(provider.timeout_seconds)
            or not 0.1 <= provider.timeout_seconds <= MAX_TIMEOUT_SECONDS
        ):
            raise ProviderValidationError("provider timeout outside supported bounds")
        if not 1 <= provider.concurrency_limit <= MAX_CONCURRENCY:
            raise ProviderValidationError("provider concurrency limit outside supported bounds")
        if provider.fallback_priority < 0:
            raise ProviderValidationError("fallback priority must be non-negative")
        self._validate_url(provider.base_url, provider.provider_type)
        self._validate_auth(provider.auth_method, provider.secret_id)
        self._validate_pricing(provider)

    def _validate_url(self, base_url: str, provider_type: str) -> None:
        try:
            parsed = urlsplit(base_url)
            host = parsed.hostname
            port = parsed.port
        except ValueError as exc:
            raise ProviderValidationError("base URL is malformed") from exc
        if (
            not host
            or parsed.username is not None
            or parsed.password is not None
            or parsed.query
            or parsed.fragment
            or any(ord(char) < 32 for char in base_url)
        ):
            raise ProviderValidationError("base URL contains unsafe components")
        host_is_loopback_name = host.casefold() == "localhost"
        try:
            address = ipaddress.ip_address(host)
        except ValueError:
            address = None
        if address is not None:
            loopback = address.is_loopback
            if not _is_public_address(address) and not (self._allow_loopback_http and loopback):
                raise ProviderValidationError("non-public IP endpoints are not allowed")
        else:
            loopback = host_is_loopback_name
            if host.casefold().endswith((".localhost", ".local", ".internal")) and not (
                self._allow_loopback_http and host_is_loopback_name
            ):
                raise ProviderValidationError("local and internal hostnames are not allowed")
        if parsed.scheme == "http":
            if not (self._allow_loopback_http and loopback):
                raise ProviderValidationError("HTTPS is required except approved loopback tests")
        elif parsed.scheme != "https":
            raise ProviderValidationError("only HTTPS endpoints are allowed")
        if port is not None and not 1 <= port <= 65535:
            raise ProviderValidationError("base URL port is invalid")
        if provider_type == "custom" and parsed.path.rstrip("/") != "/v1":
            raise ProviderValidationError("custom provider requires OpenAI-compatible /v1 path")
        if parsed.path not in ("", "/", "/v1", "/v1/"):
            raise ProviderValidationError("endpoint path is not approved")
        self._reject_unresolvable_endpoint(host, loopback)

    def _reject_unresolvable_endpoint(self, host: str, loopback: bool) -> None:
        if loopback:
            return
        try:
            if ipaddress.ip_address(host).is_global:
                return
        except ValueError:
            pass
        normalized_host = host.casefold().rstrip(".")
        reserved_suffixes = (
            ".example",
            ".invalid",
            ".test",
            ".localhost",
            ".local",
            ".internal",
            ".intranet",
            ".corp",
            ".onion",
            ".home",
            ".lan",
            ".arpa",
        )
        if (
            normalized_host in {suffix[1:] for suffix in reserved_suffixes}
            or normalized_host.endswith(reserved_suffixes)
            or "." not in normalized_host
        ):
            raise ProviderValidationError("reserved or non-public DNS suffix not allowed")
        if self._endpoint_validator is None:
            raise ProviderValidationError(
                "endpoint address validation required; no resolver was injected"
            )
        resolution = self._endpoint_validator(normalized_host)
        if not resolution.dnssec_validated or not resolution.addresses:
            raise ProviderValidationError("DNS resolution must be present and DNSSEC validated")
        for raw in resolution.addresses:
            try:
                address = ipaddress.ip_address(raw)
            except ValueError as exc:
                raise ProviderValidationError("resolver returned invalid IP") from exc
            if not address.is_global:
                raise ProviderValidationError("DNS resolution includes non-public IP")

    @staticmethod
    def _validate_auth(auth_method: AuthMethod, secret_id: str | None) -> None:
        if auth_method == "none":
            if secret_id is not None:
                raise ProviderValidationError("auth_method=none cannot include secret reference")
            return
        if (
            auth_method != "secret_ref"
            or secret_id is None
            or not _SECRET_REF_RE.fullmatch(secret_id)
        ):
            raise ProviderValidationError(
                "credentials must be represented only by secret:// or vault:// reference"
            )

    def _validate_pricing(self, provider: ProviderConfigProtocol) -> None:
        pricing = provider.pricing
        approved = self._approved_pricing.get((provider.provider_type, provider.model_id))
        if (
            not pricing.approved
            or not pricing.reviewed_by.strip()
            or pricing.reviewed_at.tzinfo is None
        ):
            raise ProviderValidationError("pricing metadata is incomplete or invalid")
        if pricing.accounting_model == "token":
            if (
                pricing.input_per_million_usd is None
                or pricing.output_per_million_usd is None
                or isinstance(pricing.input_per_million_usd, bool)
                or not math.isfinite(pricing.input_per_million_usd)
                or isinstance(pricing.output_per_million_usd, bool)
                or not math.isfinite(pricing.output_per_million_usd)
                or pricing.input_per_million_usd < 0
                or pricing.output_per_million_usd < 0
                or pricing.fixed_cost_usd is not None
            ):
                raise ProviderValidationError("token pricing metadata is incomplete or invalid")
            if approved is None:
                raise ProviderValidationError("pricing must match reviewed approved metadata")
            if pricing != approved:
                raise ProviderValidationError("pricing differs from the reviewed central catalog")
            return
        if pricing.accounting_model == "fixed_subscription":
            if (
                pricing.input_per_million_usd is not None
                or pricing.output_per_million_usd is not None
                or pricing.fixed_cost_usd is None
                or not math.isfinite(pricing.fixed_cost_usd)
                or pricing.fixed_cost_usd <= 0
                or pricing.included_input_tokens is None
                or isinstance(pricing.included_input_tokens, bool)
                or not isinstance(pricing.included_input_tokens, int)
                or pricing.included_output_tokens is None
                or isinstance(pricing.included_output_tokens, bool)
                or not isinstance(pricing.included_output_tokens, int)
                or pricing.included_input_tokens < 0
                or pricing.included_output_tokens < 1
            ):
                raise ProviderValidationError(
                    "fixed subscription pricing metadata is incomplete or invalid"
                )
            if approved is None or pricing != approved:
                raise ProviderValidationError("pricing must match reviewed approved metadata")
            return
        raise ProviderValidationError("provider pricing accounting model is unsupported")


def _is_public_address(address: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    return address.is_global


def _json_default(value: object) -> str:
    if isinstance(value, datetime):
        return value.astimezone(UTC).isoformat()
    raise TypeError(f"unsupported value in provider config: {type(value).__name__}")


def canonical_config_hash(provider: ProviderConfigProtocol) -> str:
    payload = {
        "id": provider.id,
        "name": provider.name,
        "provider_type": provider.provider_type,
        "base_url": provider.base_url,
        "model_id": provider.model_id,
        "auth_method": provider.auth_method,
        "secret_id": provider.secret_id,
        "capabilities": sorted(provider.capabilities),
        "context_window": provider.context_window,
        "max_output_tokens": provider.max_output_tokens,
        "timeout_seconds": provider.timeout_seconds,
        "concurrency_limit": provider.concurrency_limit,
        "pricing": {
            "accounting_model": provider.pricing.accounting_model,
            "input_per_million_usd": provider.pricing.input_per_million_usd,
            "output_per_million_usd": provider.pricing.output_per_million_usd,
            "fixed_cost_usd": provider.pricing.fixed_cost_usd,
            "included_input_tokens": provider.pricing.included_input_tokens,
            "included_output_tokens": provider.pricing.included_output_tokens,
        },
        "fallback_priority": provider.fallback_priority,
    }
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=_json_default)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
