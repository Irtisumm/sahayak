"""Natural-language owner controls for approvals and running tasks.

The Telegram assistant should not require slash commands. This module resolves
only unambiguous owner intents: one pending approval, or one active task. When
several exist it asks for clarification instead of guessing. Ordinary chat is
left to the model unchanged.
"""

from __future__ import annotations

import re
import time
from datetime import timedelta
from typing import TYPE_CHECKING, Any

import structlog

from apps import agent_tasks, approval_workflow, clarifications, form_workflow
from apps.capability_admin_intents import parse_capability_admin_intent

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.natural_language")

_APPROVE = (
    "approve",
    "approved",
    "go ahead",
    "proceed",
    "yes",
    "ok",
    "okay",
    "do it",
    "confirm",
    "অনুমোদন",
    "সম্মতি",
    "হ্যাঁ",
    "ঠিক আছে",
    "এগিয়ে যাও",
    "অনুমতি দিলাম",
    "করে ফেলো",
    "সম্মতি দিলাম",
    "অনুমতি",
)
_REJECT = (
    "reject",
    "rejected",
    "do not",
    "don't",
    "no",
    "cancel",
    "stop",
    "বাতিল",
    "না",
    "থামাও",
    "করো না",
    "কোরো না",
    "সম্মতি দিচ্ছি না",
)
_STATUS = (
    "status",
    "progress",
    "what are you doing",
    "how is it going",
    "কাজের অবস্থা",
    "কি হচ্ছে",
    "কী হচ্ছে",
    "অগ্রগতি",
    "কতদূর",
)
_PAUSE = ("pause", "hold", "থামাও", "সাময়িকভাবে থামাও", "একটু থামাও")
_RESUME = (
    "resume",
    "continue",
    "carry on",
    "চালাও",
    "চালিয়ে যাও",
    "আবার শুরু",
    "চালু করো",
)
_CANCEL = ("cancel", "stop", "abort", "বাতিল", "বন্ধ করো", "শেষ করো")


def _contains(text: str, phrases: tuple[str, ...]) -> bool:
    # Unicode-aware whole-word matching (Bengali phrases must not match inside
    # unrelated words: 'না' inside 'তুলনা', 'থাক' inside 'থাকবে').
    return clarifications.contains_any(text, phrases)


def _ordinal(text: str) -> int | None:
    first = ("first", "1", "১", "প্রথম", "এক")
    second = ("second", "2", "২", "দ্বিতীয়", "দুই")
    if any(token in text.split() or token in text for token in first):
        return 0
    if any(token in text.split() or token in text for token in second):
        return 1
    return None


_PROVIDER_TERMS = (
    "provider",
    "providers",
    "model",
    "openai-compatible",
    "openai compatible",
    "প্রোভাইডার",
    "প্রভাইডার",
    "মডেল",
)
_PROVIDER_QUERY_MARKERS = (
    "currently using",
    "using",
    "current",
    "active",
    "configured",
    "which ai",
    "what ai",
    "what model",
    "which model",
    "ব্যবহার করছ",
    "ব্যবহার করা হচ্ছে",
    "বর্তমান",
    "সক্রিয়",
    "কোন মডেল",
    "কী মডেল",
    "কি মডেল",
)
_PROVIDER_SETUP_MARKERS = (
    "configure",
    "set up",
    "setup",
    "add",
    "connect",
    "switch",
    "change",
    "different",
    "another",
    "new provider",
    "নতুন প্রোভাইডার",
    "প্রোভাইডার বদল",
    "প্রোভাইডার যোগ",
    "প্রোভাইডার সেট",
    "প্রোভাইডার পরিবর্তন",
)


def _is_provider_query(lowered: str) -> bool:
    return (
        any(term in lowered for term in _PROVIDER_TERMS)
        and any(marker in lowered for marker in _PROVIDER_QUERY_MARKERS)
        and not any(marker in lowered for marker in _PROVIDER_SETUP_MARKERS)
    )


def _is_provider_setup(lowered: str) -> bool:
    return any(term in lowered for term in _PROVIDER_TERMS) and any(
        marker in lowered for marker in _PROVIDER_SETUP_MARKERS
    )


async def _provider_status_reply(deps: Deps, chat_id: str) -> str:
    """Trusted description of the selected provider and effective route."""
    from apps.provider_admin import ProviderAdminError
    from core.db.settings import get_setting

    try:
        admin = await _provider_admin_for(deps)
        view = await admin.current_provider(chat_id)
    except ProviderAdminError:
        # Registry runtime is not configured (e.g. no vault key): no registry
        # provider can be active, so a truthful legacy answer is possible.
        view = None
    except Exception:
        return (
            "প্রোভাইডার স্ট্যাটাস এখন যাচাই করা যায়নি; কোনো নির্বাচিত বা legacy রুট "
            "নিয়ে দাবি করা হচ্ছে না। একটু পরে আবার চেষ্টা করুন।"
        )
    async with deps.session_factory() as session:
        override = await get_setting(session, "llm.mode")
    mode = override if isinstance(override, str) and override else deps.settings.llm_mode
    if view is not None:
        lines = [
            f"সক্রিয় AI প্রোভাইডার: {view.name} ({view.id})",
            f"প্রদানকারী ধরন: {view.provider_type}",
            f"মডেল: {view.model_id}",
            f"অবস্থা: {view.status}",
        ]
        if mode not in {"auto", None}:
            lines.append(
                f"সতর্কতা: llm.mode={mode} সেট আছে; এই ওভাররাইড সক্রিয় থাকলে নির্বাচিত "
                "প্রোভাইডার ব্যবহার হবে না। /model auto দিয়ে নির্বাচিত প্রোভাইডার চালু করুন।"
            )
        else:
            lines.append("কার্যকর রুট: অনুমোদিত সক্রিয় প্রোভাইডার (registry route)।")
        return "\n".join(lines)
    resolved = mode or deps.settings.llm_mode
    if resolved == "cloud":
        model = deps.settings.llm_model_cloud or "cloud"
        label = "legacy cloud route"
    elif resolved == "local":
        model = deps.settings.llm_model_smart
        label = "local route"
    elif resolved == "fake":
        model = "fake"
        label = "deterministic test mode"
    else:
        model = str(resolved)
        label = "configured legacy route"
    return (
        "কোনো অনুমোদিত সক্রিয় প্রোভাইডার নির্বাচিত নেই।\n"
        f"সক্রিয় legacy রুট: {resolved}\n"
        f"কার্যকর মডেল: {model} ({label})\n"
        "নতুন OpenAI-compatible প্রোভাইডার যোগ করতে চাইলে বলুন অথবা /provider help দেখুন।"
    )


def _provider_setup_reply() -> str:
    return (
        "একটি নতুন OpenAI-compatible AI প্রোভাইডার নিরাপদে যোগ করতে এই ধাপগুলো লাগবে:\n"
        "১) Protected operator terminal থেকে credential vault-এ key সংরক্ষণ করুন "
        "(key Telegram বা চ্যাটে পাঠাবেন না): "
        "`python scripts/sahayak_secret.py store --owner <owner-uuid> --label <label>`\n"
        "২) এরপর শুধু non-secret metadata ও vault reference দিয়ে দিন: "
        "`/provider add name=<name> provider_type=custom base_url=https://<host>/v1 "
        "model=<model-id> secret_ref=vault://<secret-id>`\n"
        "৩) যাচাই ও অনুমোদন: `/provider validate <id>` → `/provider activate <id>` → "
        "`/provider approve <apr_...>` → `/provider use <id>`\n"
        "দরকারি তথ্য: provider name, OpenAI-compatible base URL (/v1), model id, এবং "
        "vault secret reference। এখনো কোনো প্রোভাইডার তৈরি, যাচাই বা সক্রিয় করা হয়নি।"
    )


_PROVIDER_FLOW_TTL_SECONDS = 24 * 60 * 60
_PROVIDER_FLOW_FIELDS = frozenset(
    {"name", "base_url", "model", "provider_type", "auth_method", "secret_ref"}
)
_PROVIDER_FIELD_MARKERS = {
    "name": ("name", "নাম", "naam"),
    "base_url": ("base_url", "base url", "endpoint", "url", "এন্ডপয়েন্ট"),
    "model": ("model", "মডেল"),
    "provider_type": ("provider_type", "provider type", "ধরন", "type"),
    "auth_method": ("auth_method", "auth method", "authentication", "auth", "অথেনটিকেশন"),
    "secret_ref": ("secret_ref", "secret ref", "vault ref", "সিক্রেট রেফ"),
}
_PROVIDER_RAW_CREDENTIAL = re.compile(
    r"(?i)(?:\b(?:api[\s_-]?key|access[\s_-]?token|password|credential|token)\b\s*[:=]"
    r"|\bbearer\s+[A-Za-z0-9._~+/-]+=*|\b(?:sk-|pk-|key-|token-|ghp_|gho_|xox[baprs]-)"
    r"[A-Za-z0-9._~+/-]{16,})"
)
_PROVIDER_SECRET_REF = re.compile(r"^(?:secret|vault)://[A-Za-z0-9][A-Za-z0-9._:/-]{0,251}$")
_PROVIDER_APPROVAL_ID = re.compile(r"^apr_[0-9a-f]{32}$")
# Scopes the grants service may authorize for intermediate provider steps.
_PROVIDER_SCOPES = ("register_metadata", "validate_synthetic", "propose_activation_approval")


def _provider_flow_key(chat_id: str) -> str:
    return f"pending_provider_admin:{str(chat_id).strip()[:64]}"


async def _load_provider_flow(deps: Deps, chat_id: str) -> dict[str, Any] | None:
    from core.db.models import Setting

    async with deps.session_factory() as session:
        row = await session.get(Setting, _provider_flow_key(chat_id))
        if row is None:
            return None
        value = row.value if isinstance(row.value, dict) else {}
        try:
            expires_at = float(value.get("expires_at", 0))
        except (TypeError, ValueError):
            expires_at = 0
        if expires_at <= time.time():
            await session.delete(row)
            await session.commit()
            return None
        fields = value.get("fields")
        if not isinstance(fields, dict):
            fields = {}
        # Reload only the small allowlist; conversation text and credentials are
        # never part of this durable state.
        grants = value.get("grants")
        safe_grants: dict[str, Any] = {}
        if isinstance(grants, dict):
            for scope, entry in grants.items():
                if scope in _PROVIDER_SCOPES and isinstance(entry, dict):
                    safe_grants[str(scope)] = {
                        "grant_id": str(entry.get("grant_id") or ""),
                        "owner_id": str(entry.get("owner_id") or ""),
                    }
        return {
            "stage": str(value.get("stage") or "collecting"),
            "fields": {
                str(key): str(item)[:300]
                for key, item in fields.items()
                if key in _PROVIDER_FLOW_FIELDS and isinstance(item, (str, int, float))
            },
            "provider_id": str(value.get("provider_id") or ""),
            "approval_id": str(value.get("approval_id") or ""),
            "approval_text": str(value.get("approval_text") or "")[:500],
            "grants": safe_grants,
            "grant_pending": str(value.get("grant_pending") or ""),
            "grant_text": str(value.get("grant_text") or "")[:300],
            "expires_at": expires_at,
        }


async def _save_provider_flow(deps: Deps, chat_id: str, flow: dict[str, Any] | None) -> None:
    from core.db.models import Setting

    key = _provider_flow_key(chat_id)
    async with deps.session_factory() as session:
        row = await session.get(Setting, key)
        if flow is None:
            if row is not None:
                await session.delete(row)
        else:
            safe = {
                "stage": str(flow.get("stage") or "collecting"),
                "fields": {
                    key: str(value)[:300]
                    for key, value in dict(flow.get("fields") or {}).items()
                    if key in _PROVIDER_FLOW_FIELDS and isinstance(value, str)
                },
                "provider_id": str(flow.get("provider_id") or ""),
                "approval_id": str(flow.get("approval_id") or ""),
                "approval_text": str(flow.get("approval_text") or "")[:500],
                "grant_pending": str(flow.get("grant_pending") or ""),
                "grant_text": str(flow.get("grant_text") or "")[:300],
                "grants": {
                    scope: {
                        "grant_id": str(entry.get("grant_id") or ""),
                        "owner_id": str(entry.get("owner_id") or ""),
                    }
                    for scope, entry in dict(flow.get("grants") or {}).items()
                    if scope in _PROVIDER_SCOPES and isinstance(entry, dict)
                },
                "expires_at": time.time() + _PROVIDER_FLOW_TTL_SECONDS,
            }
            if row is None:
                session.add(Setting(key=key, value=safe))
            else:
                row.value = safe
        await session.commit()


def _provider_raw_credential(text: str) -> bool:
    if _PROVIDER_RAW_CREDENTIAL.search(text):
        return True
    for match in re.finditer(r"(?i)\bsecret[_ ]ref\s*[:=]\s*([^\s,;]+)", text):
        if not _PROVIDER_SECRET_REF.fullmatch(match.group(1).strip("'\"`")):
            return True
    return re.search(r"\b[A-Za-z0-9_-]{40,}\b", text) is not None


def _provider_metadata_from_text(text: str) -> dict[str, str]:
    values: dict[str, str] = {}
    for field, markers in _PROVIDER_FIELD_MARKERS.items():
        for marker in sorted(markers, key=len, reverse=True):
            match = re.search(
                rf"(?<![\w\u0980-\u09FF]){re.escape(marker)}(?![\w\u0980-\u09FF])\s*(?:is|:|=|হলো|হল)?\s*([^,;\n]+)",
                text,
                flags=re.IGNORECASE | re.UNICODE,
            )
            if match is None:
                continue
            value = match.group(1).strip().strip("'\"` ").rstrip(".?!।")
            value = re.split(
                r"\s+(?=(?:name|provider_type|base_url|model|auth_method|secret_ref)\s*(?:=|:))",
                value,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0]
            value = re.split(
                r"\s+(?:and|with|using|এবং|সাথে|niye)\b",
                value,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip(" ,;:")
            if field == "secret_ref":
                if _PROVIDER_SECRET_REF.fullmatch(value):
                    values[field] = value
                break
            if value and len(value) <= 300:
                values[field] = value
            break
    # The conversational add form may start with a named provider without a
    # `name=` label; the parser stays conservative and trims at common clauses.
    named = re.search(
        r"(?i)\b(?:named|called)\s+([\w][\w .-]{0,79})|(?:নামের|নাম হলো|naam)\s+([\w][\w .-]{0,79})",
        text,
    )
    if named and "name" not in values:
        values["name"] = (named.group(1) or named.group(2) or "").strip()
    return values


def _provider_add_intent(text: str) -> bool:
    lowered = text.casefold()
    provider = any(term in lowered for term in _PROVIDER_TERMS)
    add = any(
        clarifications.contains_phrase(lowered, phrase)
        for phrase in (
            "add",
            "create",
            "register",
            "set up",
            "setup",
            "যোগ করো",
            "যোগ করুন",
            "তৈরি করো",
            "তৈরি করুন",
            "add koro",
            "add korun",
            "যোগ koro",
            "যোগ korun",
        )
    )
    return provider and add


def _provider_auth_method(value: str) -> str | None:
    normalized = value.strip().casefold().replace(" ", "_")
    if normalized in {"none", "no_auth", "নেই", "কোনোটি_নয়", "কোনোটিই_নয়", "no"}:
        return "none"
    if normalized in {"secret_ref", "vault", "vault_ref", "secret", "secretref"}:
        return "secret_ref"
    return None


async def _provider_admin_for(deps: Deps) -> Any:
    injected = getattr(deps, "provider_admin", None)
    if injected is not None:
        return injected
    from apps.provider_admin import build_provider_admin

    return build_provider_admin(deps)


async def _provider_grant_service(deps: Deps) -> Any | None:
    """Return the real grant service when available; otherwise use explicit owner steps."""
    injected = getattr(deps, "provider_grant_service", None)
    if injected is not None:
        return injected
    try:
        from core.security.capability_grants import CapabilityGrantService
    except Exception:
        return None
    return CapabilityGrantService(deps)


async def _authorize_provider_scope(
    deps: Deps, chat_id: str, flow: dict[str, Any], scope: str, text: str
) -> bool:
    """Consume a single-use scope grant only after exact owner confirmation."""
    grants = flow.setdefault("grants", {})
    entry = grants.get(scope)
    service = await _provider_grant_service(deps)
    if service is None:
        # Without the grant implementation, keep each intermediate step blocked
        # rather than silently widening authority.
        return False
    if isinstance(entry, dict) and entry.get("grant_id") and entry.get("owner_id"):
        try:
            await service.authorize_provider_scope(entry["owner_id"], entry["grant_id"], scope)
            grants.pop(scope, None)
            flow["grant_pending"] = ""
            flow["grant_text"] = ""
            return True
        except Exception:
            grants.pop(scope, None)
    expected = str(flow.get("grant_text") or "")
    if (
        flow.get("grant_pending") != scope
        or not expected
        or text.strip().casefold() != expected.casefold()
    ):
        grant_text = (
            f"Authorize one provider operation: {scope} for "
            f"{flow.get('fields', {}).get('name', 'this provider')}"
        )
        flow["grant_pending"] = scope
        flow["grant_text"] = grant_text
        await _save_provider_flow(deps, chat_id, flow)
        return False
    try:
        metadata = await service.grant_provider_scope(
            chat_id, scope, ttl=timedelta(minutes=30), request_limit=1
        )
        await service.authorize_provider_scope(metadata.owner_id, metadata.grant_id, scope)
        flow["grant_pending"] = ""
        flow["grant_text"] = ""
        return True
    except Exception:
        flow["grant_pending"] = ""
        flow["grant_text"] = ""
        await _save_provider_flow(deps, chat_id, flow)
        return False


def _provider_grant_prompt(flow: dict[str, Any]) -> str:
    expected = str(flow.get("grant_text") or "")
    if expected:
        return (
            "No provider metadata or validation operation ran. To grant one bounded, "
            f"single-use permission, reply exactly: {expected}"
        )
    return "Provider administration grants are unavailable; no operation was performed."


async def _provider_flow_reply(deps: Deps, chat_id: str, text: str) -> str | None:
    """Advance the owner-only metadata → validation → approval → selection flow."""
    flow = await _load_provider_flow(deps, chat_id)
    if flow is None and not _provider_add_intent(text):
        return None
    if flow is not None and _is_provider_query(text.casefold()):
        return None
    if flow is None and _is_provider_setup(text.casefold()) and "secret" in text.casefold():
        return None
    if flow is None:
        flow = {
            "stage": "collecting",
            "fields": {"provider_type": "custom"},
            "provider_id": "",
            "approval_id": "",
            "approval_text": "",
            "grants": {},
            "grant_pending": "",
            "grant_text": "",
        }
    if _provider_raw_credential(text):
        return (
            "Credentials are not accepted in chat and were not stored. Remove the value; "
            "store it through the protected operator vault flow, then send only a vault:// or "
            "secret:// reference."
        )

    lowered = text.strip().casefold()
    if any(word in lowered.split() for word in ("cancel", "বাতিল", "বাদ", "cancelled")):
        await _save_provider_flow(deps, chat_id, None)
        return "Provider setup cancelled; no further changes will be made."

    stage = str(flow.get("stage") or "collecting")
    fields = dict(flow.get("fields") or {})
    if stage == "collecting":
        fields.update(_provider_metadata_from_text(text))
        if "provider_type" in fields:
            fields["provider_type"] = fields["provider_type"].casefold()
            if fields["provider_type"] not in {"custom", "llm"}:
                await _save_provider_flow(deps, chat_id, flow)
                return "provider_type must be custom or llm; no provider was created."
        auth = fields.get("auth_method")
        if auth:
            normalized_auth = _provider_auth_method(auth)
            if normalized_auth is None:
                await _save_provider_flow(deps, chat_id, flow)
                return "Choose auth_method=none or auth_method=secret_ref; no provider was created."
            fields["auth_method"] = normalized_auth
        ref = fields.get("secret_ref")
        if ref and not _PROVIDER_SECRET_REF.fullmatch(ref):
            fields.pop("secret_ref", None)
        missing = [key for key in ("name", "base_url", "model") if not fields.get(key)]
        if not fields.get("auth_method"):
            missing.append("auth_method (none or secret_ref)")
        elif fields.get("auth_method") == "secret_ref" and not fields.get("secret_ref"):
            missing.append("secret_ref")
        flow["fields"] = fields
        if missing:
            await _save_provider_flow(deps, chat_id, flow)
            prompt = (
                "To add the provider, please provide only the missing metadata: "
                + ", ".join(missing)
                + "."
            )
            if "secret_ref" in missing:
                prompt += (
                    " Never send a key here. Store it through the protected operator CLI, "
                    "then reply with only secret_ref=vault://<id> (or secret://<id>)."
                )
            return prompt
        if fields.get("provider_type", "custom") not in {"custom", "llm"}:
            await _save_provider_flow(deps, chat_id, flow)
            return "provider_type must be custom or llm; no provider was created."
        if not await _authorize_provider_scope(deps, chat_id, flow, "register_metadata", text):
            return _provider_grant_prompt(flow)
        try:
            from apps.provider_admin import ProviderMetadata, approved_pricing_catalog

            provider_type = fields.get("provider_type", "custom")
            model = fields["model"]
            catalog = approved_pricing_catalog()
            pricing = catalog.get((provider_type, model)) or catalog.get(("custom", model))
            if pricing is None:
                await _save_provider_flow(deps, chat_id, flow)
                return (
                    "No approved pricing metadata exists for that model; no provider was created."
                )
            admin = await _provider_admin_for(deps)
            candidate = await admin.register_candidate(
                chat_id,
                ProviderMetadata(
                    name=fields["name"],
                    provider_type=provider_type,
                    base_url=fields["base_url"],
                    model_id=model,
                    capabilities=("chat",),
                    context_window=8192,
                    max_output_tokens=512,
                    timeout_seconds=10.0,
                    concurrency_limit=2,
                    pricing=pricing,
                ),
                secret_ref=fields.get("secret_ref"),
            )
            flow.update(stage="candidate", provider_id=str(candidate.id))
            flow["fields"] = fields
            await _save_provider_flow(deps, chat_id, flow)
            if not await _authorize_provider_scope(deps, chat_id, flow, "validate_synthetic", text):
                return _provider_grant_prompt(flow)
            validated = await admin.validate_candidate(chat_id, str(candidate.id))
            if str(validated.status) != "validated":
                await _save_provider_flow(deps, chat_id, None)
                return (
                    f"Provider {candidate.name} was registered but validation did not pass "
                    f"(status={validated.status}); it remains inactive."
                )
            flow["stage"] = "validated"
            await _save_provider_flow(deps, chat_id, flow)
            if not await _authorize_provider_scope(
                deps, chat_id, flow, "propose_activation_approval", text
            ):
                return _provider_grant_prompt(flow)
            approval = await admin.propose_activation(chat_id, str(candidate.id))
            approval_id = str(approval.id)
            if not _PROVIDER_APPROVAL_ID.fullmatch(approval_id):
                await _save_provider_flow(deps, chat_id, None)
                return "Provider validation passed, but the service returned an invalid approval reference; no activation occurred."
            approval_text = (
                f"I approve provider activation {approval_id} for {candidate.name} ({candidate.id})"
            )
            flow.update(stage="approval", approval_id=approval_id, approval_text=approval_text)
            await _save_provider_flow(deps, chat_id, flow)
            return (
                f"Provider {candidate.name} ({candidate.id}) passed validation. It is still inactive. "
                f"To authorize this exact activation, reply exactly: {approval_text}"
            )
        except Exception:
            log.warning("natural_language.provider_setup_failed", stage="register_or_validate")
            await _save_provider_flow(deps, chat_id, None)
            return (
                "Provider setup could not be completed safely; no activation or selection was made."
            )

    stage = str(flow.get("stage") or "collecting")
    if stage == "candidate":
        # Candidate creation is committed separately. Only the synthetic probe
        # runs after its own exact, one-use authorization.
        if not await _authorize_provider_scope(deps, chat_id, flow, "validate_synthetic", text):
            return _provider_grant_prompt(flow)
        try:
            admin = await _provider_admin_for(deps)
            validated = await admin.validate_candidate(chat_id, str(flow["provider_id"]))
            if str(validated.status) != "validated":
                await _save_provider_flow(deps, chat_id, None)
                return (
                    f"Provider validation did not pass (status={validated.status}); "
                    "it remains inactive."
                )
            flow["stage"] = "validated"
            await _save_provider_flow(deps, chat_id, flow)
            stage = "validated"
        except Exception:
            log.warning("natural_language.provider_validation_failed")
            await _save_provider_flow(deps, chat_id, None)
            return "Provider validation could not be completed safely; no activation occurred."

    if stage == "validated":
        if not await _authorize_provider_scope(
            deps, chat_id, flow, "propose_activation_approval", text
        ):
            return _provider_grant_prompt(flow)
        try:
            admin = await _provider_admin_for(deps)
            approval = await admin.propose_activation(chat_id, str(flow["provider_id"]))
            approval_id = str(approval.id)
            if not _PROVIDER_APPROVAL_ID.fullmatch(approval_id):
                await _save_provider_flow(deps, chat_id, None)
                return "Provider validation passed, but the service returned an invalid approval reference; no activation occurred."
            approval_text = (
                f"I approve provider activation {approval_id} for "
                f"{flow['fields'].get('name', 'this provider')} ({flow['provider_id']})"
            )
            flow.update(stage="approval", approval_id=approval_id, approval_text=approval_text)
            await _save_provider_flow(deps, chat_id, flow)
            return (
                f"Provider {flow['fields'].get('name', 'this provider')} ({flow['provider_id']}) passed validation. "
                f"It is still inactive. To authorize this exact activation, reply exactly: {approval_text}"
            )
        except Exception:
            log.warning("natural_language.provider_proposal_failed")
            await _save_provider_flow(deps, chat_id, None)
            return (
                "Provider activation proposal could not be created safely; no activation occurred."
            )

    if stage == "approval":
        expected = str(flow.get("approval_text") or "")
        if text.strip().casefold() != expected.casefold():
            return (
                "No activation was authorized. To approve this provider, reply with the exact "
                f"scoped authorization text: {expected}"
            )
        try:
            admin = await _provider_admin_for(deps)
            activated = await admin.decide_activation(chat_id, str(flow["approval_id"]), "approve")
            if activated is None or str(activated.status) != "active":
                await _save_provider_flow(deps, chat_id, None)
                return "Activation did not complete; the provider was not selected."
            flow["stage"] = "select"
            await _save_provider_flow(deps, chat_id, flow)
            return (
                f"Provider {activated.name} ({activated.id}) is active but not selected. "
                f"To route inference to it, reply: select provider {activated.id}"
            )
        except Exception:
            log.warning("natural_language.provider_activation_failed")
            await _save_provider_flow(deps, chat_id, None)
            return "Provider activation failed or its approval is no longer valid; no provider was selected."

    provider_id = str(flow.get("provider_id") or "")
    select_match = re.fullmatch(
        rf"\s*(?:select|use)\s+(?:provider\s+)?{re.escape(provider_id)}\s*|"
        rf"\s*(?:select|use)\s+provider\s+([\w .-]+)\s*",
        text.strip(),
        flags=re.IGNORECASE,
    )
    if stage == "select" and select_match:
        try:
            admin = await _provider_admin_for(deps)
            selected = await admin.select_active(chat_id, provider_id)
            from core.db.settings import set_setting

            async with deps.session_factory() as session:
                await set_setting(session, "llm.mode", "auto")
                await session.commit()
            await _save_provider_flow(deps, chat_id, None)
            return f"Provider {selected.name} ({selected.id}) is selected; llm.mode=auto."
        except Exception:
            log.warning("natural_language.provider_selection_failed")
            return "Provider could not be selected; its active state has not changed."
    if stage == "select":
        return f"Provider remains active but unselected. To select it, reply: select provider {provider_id}"
    return None


def _task_line(task: agent_tasks.task_control.TaskControlSnapshot) -> str:
    goal = (task.goal or "").strip().replace("\n", " ")[:100]
    return f"- {task.slug} — {task.status} — {goal}"


async def _resolve_task(deps: Deps, chat_id: str, text: str, action: str) -> str | None:
    live = agent_tasks.active_agent_tasks(chat_id)
    if not live:
        return None
    if action == "status":
        if len(live) == 1:
            item = live[0]
            return f"কাজ: {item.slug}\nঅবস্থা: {item.status}\nলক্ষ্য: {(item.goal or '')[:200]}"
        return "সক্রিয় কাজ:\n" + "\n".join(_task_line(item) for item in live)
    selected = _ordinal(text)
    if len(live) > 1:
        if selected is None:
            return (
                "একাধিক কাজ চলছে; কোনটি?\n"
                + "\n".join(_task_line(item) for item in live)
                + "\n\n'প্রথম' বা 'দ্বিতীয়' লিখে আবার বলুন।"
            )
        if selected >= len(live):
            return "এই নম্বরে কোনো সক্রিয় কাজ নেই।"
        task = live[selected]
    else:
        task = live[0]
    if action == "pause":
        ok = await agent_tasks.pause_agent_task(deps, chat_id, task.slug)
        return (
            "কাজটি সাময়িকভাবে থামানো হয়েছে; 'চালিয়ে যাও' বললে আবার শুরু হবে।"
            if ok
            else "কাজটি থামানো যায়নি; সম্ভবত এটি ইতিমধ্যে শেষ বা বাতিল হয়েছে।"
        )
    if action == "resume":
        result = await agent_tasks.resume_agent_task(deps, chat_id, task.slug)
        if result.status == "resumed":
            return "কাজটি আবার চালু হয়েছে।"
        if result.status == "scheduled":
            return f"সংরক্ষিত অবস্থা থেকে কাজ আবার শুরু হয়েছে: {result.slug}"
        return "কাজটি আবার চালু করা যায়নি; সম্ভবত এটি বাতিল হয়েছে।"
    if action == "cancel":
        ok = await agent_tasks.cancel_agent_task(deps, chat_id, task.slug)
        return "কাজটি বাতিল করা হয়েছে।" if ok else "কাজটি বাতিল করা যায়নি; সম্ভবত এটি ইতিমধ্যে শেষ হয়েছে।"
    return None


async def handle_owner_text(deps: Deps, chat_id: str, text: str) -> str | None:
    """Resolve an unambiguous owner intent, or return None for normal chat."""
    owner = str(getattr(deps.settings, "owner_telegram_id", "") or "").strip()
    if not owner or str(chat_id) != owner:
        return None
    cleaned = (text or "").strip()
    if not cleaned:
        return None
    lowered = cleaned.casefold()

    # A pending clarification (the assistant asked 3-4 questions before a big
    # task) takes precedence: the owner's next message is classified first, so
    # an unrelated chat line or a brand-new task is not swallowed as an answer.
    pending_clarification = await clarifications.load_pending(deps, chat_id)
    if pending_clarification is not None:
        kind = clarifications.classify_reply(cleaned, pending_clarification)
        if kind == "cancel":
            await clarifications.clear_pending(deps, chat_id)
            return "ঠিক আছে, সেই কাজটি বাতিল করেছি। নতুন কিছু লাগলে বলো।"
        if kind == "new_task":
            # The owner moved on: drop the stale clarification and let normal
            # routing handle the new message.
            await clarifications.clear_pending(deps, chat_id)
            log.info("clarification.abandoned_for_new_task")
            return None
        if kind == "unrelated":
            # Greeting / thanks etc.: keep the pending questions and let the
            # normal chat pipeline answer.
            return None
        prompt = clarifications.compose_resumed_prompt(
            pending_clarification.intent,
            pending_clarification.questions,
            cleaned,
            correction=kind == "correction",
        )
        if agent_tasks.agent_task_enabled(deps):
            await clarifications.clear_pending(deps, chat_id)
            agent_tasks.schedule_agent_task(deps, chat_id, prompt)
            # Single owner of the start acknowledgement (incident 2026-12-22:
            # the resume path returned a plain reply AND the task launcher
            # enqueued its own ack, so the owner saw two "started" messages).
            # The launcher's durable agent-task:<slug>:ack is the only one.
            return agent_tasks.AgentTaskAcknowledgement(agent_tasks.TASK_ACK)
        return None

    approve = _contains(lowered, _APPROVE)
    reject = _contains(lowered, _REJECT)

    provider_flow_reply = await _provider_flow_reply(deps, chat_id, cleaned)
    if provider_flow_reply is not None:
        return provider_flow_reply

    capability_intent = parse_capability_admin_intent(cleaned)
    if capability_intent is not None:
        # This safe preview path never stores config, reads secrets, probes a
        # provider, calls an integration, or changes lifecycle state. Such actions
        # remain unavailable until their durable runtime wiring and approval gates
        # are complete.
        if capability_intent.operation is None or capability_intent.capability_kind is None:
            details = "\n".join(capability_intent.questions)
            return "কোন সক্ষমতা-পরিচালনার কাজটি চান তা স্পষ্ট করুন।\n" + details
        if capability_intent.operation == "list":
            if capability_intent.capability_kind == "provider":
                from apps.provider_admin import build_provider_admin

                try:
                    views = await build_provider_admin(deps).list_metadata(str(chat_id))
                except Exception:
                    views = None
                if views is not None:
                    lines = ["প্রোভাইডার তালিকা (কোনো পরিবর্তন করা হয়নি):"]
                    if not views:
                        lines.append("- কোনো প্রোভাইডার নেই।")
                    for view in views:
                        mark = " [selected]" if view.selected else ""
                        lines.append(
                            f"- {view.name} — {view.model_id} — {view.status} — id={view.id}{mark}"
                        )
                    return "\n".join(lines)
            return (
                "সক্ষমতার তালিকা এখনো নিরাপদভাবে দেখানোর জন্য রেজিস্ট্রি runtime-এ যুক্ত নয়। "
                "কোনো পরিবর্তন করা হয়নি।"
            )
        if capability_intent.operation in {"test", "activate", "disable", "revoke"}:
            if capability_intent.target_name is None:
                details = "\n".join(capability_intent.questions)
                return "নির্দিষ্ট capability target না পাওয়ায় কোনো operation করা হয়নি।\n" + details
            if capability_intent.operation == "activate":
                suffix = (
                    "\nনির্দিষ্ট মালিক-অনুমোদনের পর সক্রিয়করণ হবে; এই preview-তে "
                    "কোনো activation অনুমোদন তৈরি করা হয়নি।"
                )
            else:
                suffix = ""
            return (
                f"অনুরোধটি বুঝেছি: {capability_intent.operation} "
                f"{capability_intent.capability_kind}."
                f"\n{capability_intent.operation_description}"
                f"\nএই operation এখনো runtime-এ চালু নয়; কোনো পরিবর্তন করা হয়নি।"
                f"{suffix}"
            )
        if capability_intent.operation == "add":
            missing = "\n".join(f"- {field}" for field in capability_intent.missing_fields)
            questions = "\n".join(capability_intent.questions)
            if missing:
                return (
                    "নতুন capability তৈরি করা হয়নি। প্রয়োজনীয় তথ্যের উত্তর দিন:"
                    + f"\n{missing}"
                    + (f"\n{questions}" if questions else "")
                )
            return (
                "নতুন capability সংরক্ষণের operation এই runtime-এ যুক্ত নয়; "
                "কোনো configuration তৈরি বা সংরক্ষণ করা হয়নি।"
            )

    if _is_provider_query(cleaned.casefold()):
        return await _provider_status_reply(deps, chat_id)
    if _is_provider_setup(cleaned.casefold()):
        return _provider_setup_reply()

    pending = await approval_workflow.pending_approvals(deps, chat_id)
    if pending and (approve or reject):
        if approve and reject:
            return "অনুমোদন নাকি বাতিল — কোনটি চান? স্পষ্টভাবে বলুন।"
        decision = "approve" if approve else "reject"
        if len(pending) > 1:
            selected = _ordinal(lowered)
            if selected is None:
                lines = [
                    f"{index + 1}. {row.summary.splitlines()[0]} — {row.id}"
                    for index, row in enumerate(pending[:5])
                ]
                return (
                    "একাধিক অনুমোদন অপেক্ষমাণ; কোনটি?\n"
                    + "\n".join(lines)
                    + "\n\n'প্রথম অনুমোদন' বা '১ অনুমোদন' বলুন।"
                )
            if selected >= len(pending):
                return "এই নম্বরে কোনো অপেক্ষমাণ অনুমোদন নেই।"
            target = pending[selected]
        else:
            target = pending[0]
        return await approval_workflow.decide_approval(deps, chat_id, target.id, decision)

    intent = form_workflow.detect_form_request(cleaned)
    if intent is not None:
        url, hints = intent
        try:
            return await form_workflow.start_form_preparation(deps, chat_id, url, hints)
        except ValueError as exc:
            return f"ফর্মের URL বা তথ্য সঠিক নয়: {exc}"

    if _contains(lowered, _STATUS):
        reply = await _resolve_task(deps, chat_id, lowered, "status")
        if reply is not None:
            return reply
    for action, phrases in (
        ("pause", _PAUSE),
        ("resume", _RESUME),
        ("cancel", _CANCEL),
    ):
        if _contains(lowered, phrases):
            reply = await _resolve_task(deps, chat_id, lowered, action)
            if reply is not None:
                return reply
    return None


__all__ = ["handle_owner_text"]
