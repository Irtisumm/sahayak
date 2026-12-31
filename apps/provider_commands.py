"""Owner-only Telegram ``/provider`` administration commands.

Raw credentials are never accepted through chat; the operator stores them in
the encrypted vault with ``scripts/sahayak_secret.py`` and registration receives
only a ``vault://`` or ``secret://`` reference.
"""

from __future__ import annotations

import re
import uuid
from typing import TYPE_CHECKING

import structlog

from apps.capability_admin import CapabilityApprovalError
from apps.provider_admin import (
    ProviderAdmin,
    ProviderAdminError,
    ProviderMetadata,
    approved_pricing_catalog,
    build_provider_admin,
)
from core.db.settings import set_setting
from core.models.provider_registry import (
    PricingMetadata,
    ProviderNotFound,
    ProviderRegistryError,
)
from core.security.error_sanitizer import redact_chat_credentials

if TYPE_CHECKING:
    from sqlalchemy.ext.asyncio import AsyncSession

    from core.deps import Deps

log = structlog.get_logger("apps.provider_commands")

PROVIDER_USAGE = (
    "Provider কমান্ড:\n"
    "/provider — বর্তমান নির্বাচিত provider ও তালিকা\n"
    "/provider list — সব provider\n"
    "/provider add name=<name> provider_type=custom base_url=https://<host>/v1 "
    "model=<model> secret_ref=vault://<id> — inactive candidate নিবন্ধন\n"
    "/provider validate <id> — synthetic probe দিয়ে যাচাই\n"
    "/provider activate <id> — hash-bound activation অনুমোদনের প্রস্তাব\n"
    "/provider approve <approval_id> | reject <approval_id> — মালিকের সিদ্ধান্ত\n"
    "/provider use <id> — অনুমোদিত সক্রিয় provider নির্বাচন\n"
    "/provider clear — নির্বাচন মুছুন\n"
    "/provider rollback <id> — fallback ফিরিয়ে আনতে নতুন অনুমোদন প্রস্তাব\n"
    "/provider revoke <id> — provider বাতিল করুন\n"
    "/provider disable <id> — নিষ্ক্রিয় করুন\n"
    "Credential কখনো চ্যাটে পাঠাবেন না; operator CLI দিয়ে vault-এ সংরক্ষণ করুন।"
)

_PROVIDER_KEY_RE = re.compile(r"^[a-z_]+$")
_PROVIDER_RAW_CREDENTIAL_KEYS = frozenset(
    {"api_key", "apikey", "token", "access_token", "password", "secret", "key", "credential"}
)
_SECRET_REF_RE = re.compile(r"^(?:secret|vault)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")
_APPROVAL_ID_RE = re.compile(r"^apr_[0-9a-f]{32}$")
_ALLOWED_ADD_KEYS = frozenset(
    {
        "name",
        "provider_type",
        "base_url",
        "model",
        "secret_ref",
        "context_window",
        "max_output_tokens",
        "timeout_seconds",
        "concurrency_limit",
    }
)


def _is_uuid(value: str) -> bool:
    try:
        parsed = uuid.UUID(value)
    except (ValueError, TypeError, AttributeError):
        return False
    return str(parsed) == value


async def handle_provider_command(
    deps: Deps, session: AsyncSession, chat_id: str, args: list[str]
) -> str:
    """Handle ``/provider ...`` for the configured allowlisted owner only."""
    owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        return "এই কমান্ডটি শুধু মালিকের জন্য।"
    try:
        admin = build_provider_admin(deps)
    except ProviderAdminError:
        return (
            "Provider ব্যবস্থাপনা এখন কনফিগার করা নয়: MASTER_ENCRYPTION_KEY ও "
            "provider runtime প্রয়োজন। কোনো পরিবর্তন করা হয়নি।"
        )

    action = args[0].lower() if args else "status"
    rest = args[1:]
    try:
        if action in {"status", "current"}:
            current = await admin.current_provider(str(chat_id))
            views = await admin.list_metadata(str(chat_id))
            lines: list[str] = []
            if current is not None:
                lines.append(
                    f"সক্রিয় নির্বাচিত provider: {current.name} ({current.id}) — "
                    f"model={current.model_id} — status={current.status}"
                )
            else:
                lines.append("কোনো approved active provider নির্বাচিত নেই।")
            if views:
                lines.append("Providers:")
                for view in views:
                    mark = " [selected]" if view.selected else ""
                    lines.append(
                        f"- {view.name} ({view.id}) — model={view.model_id} — "
                        f"status={view.status}{mark}"
                    )
            else:
                lines.append("এখনো কোনো provider নিবন্ধিত নেই।")
            lines.append("বিস্তারিত: /provider help")
            return "\n".join(lines)
        if action in {"help", "?"}:
            return PROVIDER_USAGE
        if action == "list":
            views = await admin.list_metadata(str(chat_id))
            if not views:
                return "এখনো কোনো provider নিবন্ধিত নেই।"
            lines = ["Providers (কোনো পরিবর্তন করা হয়নি):"]
            for view in views:
                mark = " [selected]" if view.selected else ""
                lines.append(
                    f"- {view.name} ({view.id}) — model={view.model_id} — "
                    f"status={view.status}{mark}"
                )
            return "\n".join(lines)
        if action == "add":
            return await _add_provider(admin, chat_id, rest)
        if action == "validate":
            if not rest or not _is_uuid(rest[0]):
                return "ব্যবহার: /provider validate <provider-id>"
            view = await admin.validate_candidate(str(chat_id), rest[0])
            if view.status == "validated":
                return (
                    f"Provider যাচাই সফল (validated): {view.name} ({view.id}) — "
                    f"model={view.model_id}। সক্রিয় করতে: /provider activate {view.id}"
                )
            return (
                f"Provider যাচাই ব্যর্থ (status={view.status}): {view.name} ({view.id})। "
                "কোনো পরিবর্তন সক্রিয় হয়নি।"
            )
        if action in {"activate", "rollback"}:
            if not rest or not _is_uuid(rest[0]):
                return f"ব্যবহার: /provider {action} <provider-id>"
            approval = (
                await admin.propose_rollback(str(chat_id), rest[0])
                if action == "rollback"
                else await admin.propose_activation(str(chat_id), rest[0])
            )
            payload = approval.payload if isinstance(approval.payload, dict) else {}
            config_hash = str(payload.get("config_hash", ""))
            operation = "Rollback" if action == "rollback" else "Activation"
            return (
                f"{operation} অনুমোদনের অনুরোধ তৈরি হয়েছে: approval_id={approval.id} — "
                f"config_hash={config_hash[:12]}। এখনো সক্রিয় হয়নি। "
                f"অনুমোদন: /provider approve {approval.id} অথবা বাতিল: "
                f"/provider reject {approval.id}"
            )
        if action in {"approve", "reject"}:
            if not rest or not _APPROVAL_ID_RE.fullmatch(rest[0]):
                return f"ব্যবহার: /provider {action} <approval-id>"
            decision = "approve" if action == "approve" else "reject"
            activated = await admin.decide_activation(str(chat_id), rest[0], decision)
            if decision == "reject" or activated is None:
                return "Activation অনুরোধ বাতিল করা হয়েছে। কোনো provider সক্রিয় হয়নি।"
            return (
                f"Provider সক্রিয় হয়েছে: {activated.name} ({activated.id}) — "
                f"model={activated.model_id} — status={activated.status}। সক্রিয় রুট "
                f"হিসেবে ব্যবহার করতে: /provider use {activated.id}"
            )
        if action == "use":
            if not rest or not _is_uuid(rest[0]):
                return "ব্যবহার: /provider use <provider-id>"
            view = await admin.select_active(str(chat_id), rest[0])
            await set_setting(session, "llm.mode", "auto")
            await session.commit()
            return (
                f"Provider নির্বাচিত হয়েছে: {view.name} ({view.id}) — "
                f"model={view.model_id}। llm.mode=auto সেট করা হয়েছে; পরবর্তী উপযুক্ত "
                "inference এই provider ব্যবহার করবে।"
            )
        if action == "clear":
            await admin.clear_selection(str(chat_id))
            await set_setting(session, "llm.mode", "auto")
            await session.commit()
            return "Provider selection মুছে ফেলা হয়েছে; legacy configured auto route ব্যবহৃত হবে।"
        if action in {"disable", "revoke"}:
            if not rest or not _is_uuid(rest[0]):
                return f"ব্যবহার: /provider {action} <provider-id>"
            view = (
                await admin.revoke(str(chat_id), rest[0])
                if action == "revoke"
                else await admin.disable(str(chat_id), rest[0])
            )
            verb = "বাতিল" if action == "revoke" else "নিষ্ক্রিয়"
            return f"Provider {verb} করা হয়েছে: {view.name} ({view.id}) — status={view.status}।"
        return PROVIDER_USAGE
    except PermissionError:
        return "এই কমান্ডটি শুধু মালিকের জন্য; কোনো পরিবর্তন করা হয়নি।"
    except ProviderNotFound:
        return "Provider পাওয়া যায়নি; কোনো পরিবর্তন করা হয়নি।"
    except (ProviderAdminError, CapabilityApprovalError, ProviderRegistryError) as exc:
        safe = redact_chat_credentials(str(exc)) or ""
        return f"Provider অনুরোধ সম্পন্ন হয়নি: {safe}"
    except Exception:
        log.warning("provider.command_failed", action=action, exc_info=True)
        return "Provider অনুরোধ সম্পন্ন হয়নি; কোনো পরিবর্তন করা হয়নি।"


async def _add_provider(admin: ProviderAdmin, chat_id: str, rest: list[str]) -> str:
    values: dict[str, str] = {}
    for token in rest:
        key, separator, value = token.partition("=")
        if not separator or not value:
            return "ব্যবহার: /provider add name=... base_url=... model=... [secret_ref=vault://...]"
        key = key.lower()
        if key in _PROVIDER_RAW_CREDENTIAL_KEYS:
            return (
                "Credential চ্যাটে গ্রহণ করা হয় না। Operator CLI দিয়ে vault-এ "
                "সংরক্ষণ করে শুধু secret_ref=vault://<id> দিন।"
            )
        if not _PROVIDER_KEY_RE.fullmatch(key):
            return "অবৈধ metadata key; কোনো provider তৈরি হয়নি।"
        if key in values:
            return f"একই field একাধিকবার দেওয়া হয়েছে ({key}); কোনো provider তৈরি হয়নি।"
        values[key] = value
    unknown = sorted(set(values) - _ALLOWED_ADD_KEYS)
    if unknown:
        return f"অসমর্থিত field: {', '.join(unknown)}; কোনো provider তৈরি হয়নি।"
    missing = [field for field in ("name", "base_url", "model") if not values.get(field)]
    if missing:
        return (
            "প্রয়োজনীয় তথ্য অনুপস্থিত: "
            + ", ".join(missing)
            + "। Credential চ্যাটে নয়—operator CLI দিয়ে vault-এ রেখে "
            "secret_ref=vault://<id> দিন। কোনো provider তৈরি হয়নি।"
        )
    provider_type = values.get("provider_type", "custom").lower()
    if provider_type not in {"custom", "llm"}:
        return "OpenAI-compatible provider-এর জন্য provider_type=custom দিন।"
    model = values["model"]
    catalog = approved_pricing_catalog()
    pricing: PricingMetadata | None = catalog.get((provider_type, model)) or catalog.get(
        ("custom", model)
    )
    if pricing is None:
        return (
            f"Model '{model}'-এর জন্য অনুমোদিত pricing catalog entry নেই; "
            "কোনো provider তৈরি হয়নি (fail closed)।"
        )
    secret_ref = values.get("secret_ref")
    if secret_ref is not None and not _SECRET_REF_RE.fullmatch(secret_ref):
        return "secret_ref অবশ্যই vault://<id> বা secret://<id> ফরম্যাটে দিন।"
    try:
        context_window = int(values.get("context_window", "8192"))
        max_output_tokens = int(values.get("max_output_tokens", "512"))
        timeout_seconds = float(values.get("timeout_seconds", "10"))
        concurrency_limit = int(values.get("concurrency_limit", "2"))
    except ValueError:
        return "সংখ্যাগত field অবৈধ; কোনো provider তৈরি হয়নি।"
    metadata = ProviderMetadata(
        name=values["name"],
        provider_type=provider_type,
        base_url=values["base_url"],
        model_id=model,
        capabilities=("chat",),
        context_window=context_window,
        max_output_tokens=max_output_tokens,
        timeout_seconds=timeout_seconds,
        concurrency_limit=concurrency_limit,
        pricing=pricing,
    )
    view = await admin.register_candidate(str(chat_id), metadata, secret_ref=secret_ref)
    return (
        f"Provider candidate নিবন্ধিত (inactive): {view.name} ({view.id}) — "
        f"model={view.model_id} — status={view.status}। "
        f"যাচাই করতে: /provider validate {view.id}"
    )
