"""Strict validation of externally supplied Phase 6 cloud acceptance evidence.

The local harness never creates or fabricates cloud evidence. Each cloud-only
gate stays explicit ``UNTESTED`` when its evidence file is absent. When a file
is supplied it is parsed safely (no sensitive paths, bounded size, secret scan)
and every required field is validated: schema, source commit, execution
timestamp, provider identity, real-inference/model/token-usage claims, hashes,
and explicit no-local-Ollama fields where applicable.
"""

from __future__ import annotations

import datetime as dt
import math
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from qa_common import SECRET_PATTERNS, is_sensitive_path, make_check

COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
SHA256_RE = re.compile(r"^[0-9a-f]{64}$")
MAX_EVIDENCE_BYTES = 1_048_576

#: Fixed filenames under --evidence-dir for each cloud-dependent gate.
EVIDENCE_FILES: dict[str, str] = {
    "cloud_inference_real": "cloud_inference.json",
    "cloud_compute_deployment": "cloud_compute.json",
    "telegram_lifecycle": "telegram_lifecycle.json",
    "artifact_delivery": "artifact_delivery.json",
    "website_publishing": "website_publishing.json",
    "scheduled_tasks": "scheduled_tasks.json",
    "memory_skills_restart_persistence": "memory_skills_persistence.json",
    "backups_security": "backups_security.json",
    "automatic_recovery": "automatic_recovery.json",
    "migration_cutover": "cutover.json",
}


@dataclass(slots=True)
class EvidenceFile:
    path: Path
    data: dict[str, Any] | None = None
    raw: str = ""
    error: str | None = None


def load_evidence(path: Path) -> EvidenceFile:
    """Read an evidence JSON file without touching sensitive/credential paths."""

    candidate = path.expanduser()
    if is_sensitive_path(candidate.name) or any(part.lower() == ".env" for part in candidate.parts):
        return EvidenceFile(candidate, error="evidence path looks sensitive; refusing to read")
    if not candidate.is_file():
        return EvidenceFile(candidate, error="evidence file not found")
    try:
        size = candidate.stat().st_size
        if size > MAX_EVIDENCE_BYTES:
            return EvidenceFile(candidate, error=f"evidence file too large ({size} bytes)")
        raw = candidate.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return EvidenceFile(candidate, error=f"evidence unreadable: {type(exc).__name__}")
    try:
        import json

        loaded = json.loads(raw)
    except ValueError:
        return EvidenceFile(candidate, raw=raw, error="evidence is not valid JSON")
    if not isinstance(loaded, dict):
        return EvidenceFile(candidate, raw=raw, error="evidence JSON must be an object")
    return EvidenceFile(candidate, data=loaded, raw=raw)


def _parse_iso(value: Any) -> dt.datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    text = value.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        parsed = dt.datetime.fromisoformat(text)
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed


def _iso_tz(value: Any) -> bool:
    return _parse_iso(value) is not None


def _str(value: Any) -> str:
    return value.strip() if isinstance(value, str) else ""


def _nonempty(value: Any) -> bool:
    return bool(_str(value))


def _sha256(value: Any) -> bool:
    return isinstance(value, str) and bool(SHA256_RE.fullmatch(value))


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _nonneg_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _nonneg_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
        and float(value) >= 0
    )


def _reply_safe(value: Any) -> bool:
    if not isinstance(value, str) or len(value.strip()) < 2:
        return False
    lowered = value.casefold()
    forbidden = ("[fake]", "আপনি লিখেছেন", "লোকাল এআই মডেল")
    return not any(marker.casefold() in lowered for marker in forbidden)


def _secret_labels(raw: str) -> list[str]:
    labels: list[str] = []
    for label, pattern in SECRET_PATTERNS:
        if pattern.search(raw):
            labels.append(label)
    if re.search(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{8,}", raw):
        labels.append("bearer_token")
    return sorted(set(labels))


def _common_checks(
    load: EvidenceFile, *, expected_schema: str, head_commit: str
) -> list[dict[str, Any]]:
    if load.error or load.data is None:
        return [
            make_check(
                "evidence_safe_path_and_parse",
                False,
                load.error or "evidence is not a JSON object",
            )
        ]
    data = load.data
    checks = [
        make_check("evidence_safe_path_and_parse", True, str(load.path)),
    ]
    schema_ok = data.get("schema") == expected_schema
    checks.append(
        make_check(
            "evidence_schema",
            schema_ok,
            f"expected={expected_schema} actual={data.get('schema')!r}",
        )
    )
    commit = data.get("source_commit")
    commit_ok = (
        isinstance(commit, str)
        and bool(COMMIT_RE.fullmatch(commit))
        and bool(head_commit)
        and commit == head_commit
    )
    checks.append(
        make_check(
            "evidence_source_commit_matches_head",
            commit_ok,
            f"evidence={commit!r} head={head_commit[:12] if head_commit else '<unresolved>'}",
        )
    )
    executed = data.get("executed_at")
    checks.append(
        make_check(
            "evidence_executed_at_is_iso8601_with_timezone",
            _iso_tz(executed),
            f"executed_at={executed!r}",
        )
    )
    labels = _secret_labels(load.raw)
    checks.append(
        make_check(
            "evidence_contains_no_secret_material",
            not labels,
            "no secret-shaped material found"
            if not labels
            else f"secret-shaped material found: {', '.join(labels)}",
        )
    )
    return checks


def _environment_is_cloud(data: dict[str, Any]) -> tuple[bool, str]:
    environment = _str(data.get("environment")).lower()
    return environment in {"cloud", "vps", "cloud_vps"}, f"environment={data.get('environment')!r}"


def validate_cloud_inference(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.cloud_inference.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))

    raw_paths = data.get("paths")
    paths: list[str] = []
    if isinstance(raw_paths, list):
        paths = [
            item.strip().lower() for item in raw_paths if isinstance(item, str) and item.strip()
        ]
    elif isinstance(data.get("path"), str) and data["path"].strip():
        paths = [data["path"].strip().lower()]
    accepted_paths = {"normal_chat", "telegram_normal_chat", "hermes_real_inference"}
    paths_ok = bool(paths) and all(item in accepted_paths for item in paths)
    checks.append(
        make_check(
            "evidence_inference_path_is_normal_chat_or_hermes",
            paths_ok,
            f"paths={paths!r} accepted={sorted(accepted_paths)}",
        )
    )

    provider = _str(data.get("provider")).lower()
    checks.append(
        make_check(
            "evidence_provider_is_tokenharbor",
            provider == "tokenharbor",
            f"provider={data.get('provider')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_marks_real_inference",
            data.get("real_inference") is True,
            f"real_inference={data.get('real_inference')!r}",
        )
    )
    fake_used = data.get("fake_llm_used")
    deterministic = data.get("deterministic_fallback_used", False)
    checks.append(
        make_check(
            "evidence_not_fake_or_deterministic_llm",
            fake_used is False and deterministic is False,
            f"fake_llm_used={fake_used!r} deterministic_fallback_used={deterministic!r}",
        )
    )

    model = _str(data.get("model"))
    model_low = model.lower()
    model_ok = (
        bool(model)
        and "fake" not in model_low
        and "ollama" not in model_low
        and model_low
        not in {
            "unknown",
            "none",
        }
    )
    checks.append(
        make_check(
            "evidence_model_is_cloud_provider_model_not_ollama_or_fake",
            model_ok,
            f"model={data.get('model')!r}",
        )
    )
    model_evidence = data.get("model_evidence")
    observed = model_evidence.get("model_observed") if isinstance(model_evidence, dict) else None
    source = model_evidence.get("source") if isinstance(model_evidence, dict) else None
    response_id = model_evidence.get("response_id") if isinstance(model_evidence, dict) else None
    allowed_sources = {
        "response_body",
        "response_json",
        "response_metadata",
        "provider_response",
        "bridge_manifest",
        "hermes_manifest",
        "verified_response",
    }
    model_evidence_ok = (
        isinstance(model_evidence, dict)
        and isinstance(observed, str)
        and observed.strip() == model
        and bool(model)
        and isinstance(source, str)
        and source.strip().lower() in allowed_sources
        and isinstance(response_id, str)
        and bool(response_id.strip())
    )
    checks.append(
        make_check(
            "evidence_model_evidence_matches_provider_response",
            model_evidence_ok,
            f"model_observed={observed!r} source={source!r} response_id_present={bool(_str(response_id))}",
        )
    )
    usage = data.get("usage")
    usage_ok = False
    if isinstance(usage, dict):
        input_tokens = usage.get("input_tokens", usage.get("prompt_tokens"))
        output_tokens = usage.get("output_tokens", usage.get("completion_tokens"))
        usage_ok = _positive_int(input_tokens) and _positive_int(output_tokens)
    checks.append(
        make_check(
            "evidence_has_real_token_usage",
            usage_ok,
            "usage input/output tokens must be positive integers",
        )
    )
    local_used = data.get("local_ollama_used")
    local_required = data.get("local_ollama_required")
    checks.append(
        make_check(
            "evidence_no_local_ollama_dependency",
            local_used is False and local_required is False,
            f"local_ollama_used={local_used!r} local_ollama_required={local_required!r}",
        )
    )
    reply = data.get("reply_text")
    checks.append(
        make_check(
            "evidence_reply_is_non_fake_nonempty",
            _reply_safe(reply),
            f"reply_chars={len(reply) if isinstance(reply, str) else 0}",
        )
    )
    checks.append(
        make_check(
            "evidence_request_id_present",
            _nonempty(data.get("request_id")),
            f"request_id_present={_nonempty(data.get('request_id'))}",
        )
    )
    return checks


def validate_cloud_compute(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.cloud_compute.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    provider = _str(data.get("provider"))
    provider_low = provider.lower()
    fake_markers = ("local", "localhost", "laptop", "fake", "none", "test")
    provider_ok = (
        bool(provider)
        and not any(marker in provider_low for marker in fake_markers)
        and not any(marker in provider_low for marker in ("127.0.0.1", "0.0.0.0", "::1"))
    )
    checks.append(
        make_check(
            "evidence_cloud_provider_is_not_local_or_fake",
            provider_ok,
            f"provider={data.get('provider')!r}",
        )
    )
    instance_ok = _nonempty(data.get("instance_id")) and _nonempty(data.get("region"))
    checks.append(
        make_check(
            "evidence_instance_id_and_region_present",
            instance_ok,
            f"instance_id_present={_nonempty(data.get('instance_id'))} region={data.get('region')!r}",
        )
    )
    billing = _str(data.get("billing_model")).lower()
    approval = _str(data.get("owner_approval_ref"))
    billing_ok = billing in {"free", "free_tier", "free-first"} or (
        billing == "paid" and bool(approval)
    )
    checks.append(
        make_check(
            "evidence_free_first_or_owner_approved_cost",
            billing_ok,
            f"billing_model={data.get('billing_model')!r} owner_approval_present={bool(approval)}",
        )
    )
    services = data.get("services")
    service_names: list[str] = []
    services_ok = isinstance(services, list) and len(services) >= 2
    if services_ok:
        assert isinstance(services, list)
        for item in services:
            if (
                not isinstance(item, dict)
                or not _nonempty(item.get("name"))
                or item.get("active") is not True
            ):
                services_ok = False
                break
            service_names.append(_str(item.get("name")).lower())
    if services_ok:
        has_runtime = any(
            token in name for name in service_names for token in ("lite", "sahayak", "runtime")
        )
        has_bridge = any(
            token in name for name in service_names for token in ("bridge", "proxy", "hermes")
        )
        services_ok = has_runtime and has_bridge
    checks.append(
        make_check(
            "evidence_cloud_runtime_and_bridge_services_active",
            bool(data.get("runtime_active") is True)
            and services_ok
            and data.get("health_check_ok") is True,
            f"runtime_active={data.get('runtime_active')!r} services={service_names} health_check_ok={data.get('health_check_ok')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_cloud_telegram_mode_polling",
            _str(data.get("telegram_mode")).lower() == "polling",
            f"telegram_mode={data.get('telegram_mode')!r}",
        )
    )
    return checks


def validate_telegram_lifecycle(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.telegram_lifecycle.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    method = _str(data.get("verification_method")).lower()
    checks.append(
        make_check(
            "evidence_verification_method_present",
            method
            in {"live_telegram_polling", "live_bot_command", "live_bot_probe", "operator_probe"},
            f"verification_method={data.get('verification_method')!r}",
        )
    )
    for name, field in (
        ("evidence_get_me_ok", "get_me_ok"),
        ("evidence_polling_started", "polling_started"),
        ("evidence_webhook_absent", "webhook_absent"),
        ("evidence_single_instance_lock_held", "single_instance_lock_held"),
        ("evidence_outbox_claim_based", "outbox_claim_based"),
        ("evidence_owner_allowlist_enforced", "owner_allowlist_enforced"),
    ):
        checks.append(make_check(name, data.get(field) is True, f"{field}={data.get(field)!r}"))
    statuses = data.get("outbox_statuses")
    drained = data.get("outbox_drained") is True or (
        isinstance(statuses, list) and bool(statuses) and all(item == "sent" for item in statuses)
    )
    checks.append(
        make_check(
            "evidence_outbox_drained",
            drained,
            f"outbox_drained={data.get('outbox_drained')!r} statuses={statuses!r}",
        )
    )
    reply = data.get("reply_text")
    reply_ok = (
        data.get("normal_chat_replied") is True
        and _nonempty(data.get("request_id"))
        and _reply_safe(reply)
        and data.get("fake_llm_used") is False
        and data.get("deterministic_fallback_used", False) is False
    )
    checks.append(
        make_check(
            "evidence_real_normal_chat_lifecycle_reply",
            reply_ok,
            f"normal_chat_replied={data.get('normal_chat_replied')!r} request_id_present={_nonempty(data.get('request_id'))} reply_chars={len(reply) if isinstance(reply, str) else 0} fake_llm_used={data.get('fake_llm_used')!r}",
        )
    )
    return checks


def validate_artifact_delivery(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.artifact_delivery.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    checks.append(
        make_check(
            "evidence_delivery_channel_is_telegram",
            _str(data.get("delivery_channel")).lower() == "telegram",
            f"delivery_channel={data.get('delivery_channel')!r}",
        )
    )
    message_id = data.get("telegram_document_message_id")
    checks.append(
        make_check(
            "evidence_telegram_document_delivered",
            data.get("delivered") is True
            and data.get("fake_transport_used") is False
            and _nonempty(message_id),
            f"delivered={data.get('delivered')!r} fake_transport_used={data.get('fake_transport_used')!r} message_id_present={_nonempty(message_id)}",
        )
    )
    artifact_ok = (
        _sha256(data.get("artifact_sha256"))
        and _sha256(data.get("manifest_sha256"))
        and _positive_int(data.get("artifact_size_bytes"))
        and _positive_int(data.get("manifest_artifacts_count"))
        and data.get("local_artifact_matches_manifest") is True
    )
    checks.append(
        make_check(
            "evidence_artifact_and_manifest_hashes_match",
            artifact_ok,
            f"artifact_sha_valid={_sha256(data.get('artifact_sha256'))} manifest_sha_valid={_sha256(data.get('manifest_sha256'))} size_positive={_positive_int(data.get('artifact_size_bytes'))} count_positive={_positive_int(data.get('manifest_artifacts_count'))} local_match={data.get('local_artifact_matches_manifest')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_task_slug_hash_present",
            _sha256(data.get("task_slug_sha256")),
            f"task_slug_sha256_valid={_sha256(data.get('task_slug_sha256'))}",
        )
    )
    checks.append(
        make_check(
            "evidence_delivered_at_is_iso8601_with_timezone",
            _iso_tz(data.get("delivered_at")),
            f"delivered_at={data.get('delivered_at')!r}",
        )
    )
    return checks


def validate_website_publishing(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.website_publishing.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    checks.append(
        make_check(
            "evidence_site_published",
            data.get("published") is True,
            f"published={data.get('published')!r}",
        )
    )
    url = _str(data.get("published_url"))
    url_ok = False
    if url:
        try:
            parts = urlsplit(url)
            host = (parts.hostname or "").lower()
            url_ok = (
                parts.scheme == "https"
                and bool(host)
                and not parts.username
                and not parts.password
                and host not in {"localhost", "127.0.0.1", "0.0.0.0", "::1"}
                and not host.endswith(".local")
            )
        except ValueError:
            url_ok = False
    checks.append(
        make_check(
            "evidence_published_url_is_public_https",
            url_ok,
            f"url={data.get('published_url')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_http_status_200",
            data.get("http_status") == 200
            and isinstance(data.get("http_status"), int)
            and not isinstance(data.get("http_status"), bool),
            f"http_status={data.get('http_status')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_content_sha256_and_verification",
            _sha256(data.get("content_sha256")) and data.get("content_checksum_verified") is True,
            f"content_sha_valid={_sha256(data.get('content_sha256'))} checksum_verified={data.get('content_checksum_verified')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_dns_and_tls_verified",
            data.get("dns_verified") is True and data.get("tls_valid") is True,
            f"dns_verified={data.get('dns_verified')!r} tls_valid={data.get('tls_valid')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_no_secrets_published_and_provider_present",
            data.get("no_secrets_in_published_site") is True
            and _nonempty(data.get("provider"))
            and not any(
                marker in _str(data.get("provider")).lower()
                for marker in ("local", "fake", "localhost")
            ),
            f"no_secrets={data.get('no_secrets_in_published_site')!r} provider={data.get('provider')!r}",
        )
    )
    return checks


def validate_scheduled_tasks(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.scheduled_tasks.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    kind = _str(data.get("trigger_kind")).lower()
    trigger_value = data.get("trigger_value")
    trigger_ok = kind in {"cron", "run_at"} and _nonempty(trigger_value)
    if trigger_ok and kind == "run_at":
        trigger_ok = _iso_tz(trigger_value)
    checks.append(
        make_check(
            "evidence_trigger_is_explicit_cron_or_run_at",
            trigger_ok,
            f"trigger_kind={data.get('trigger_kind')!r} trigger_value={trigger_value!r}",
        )
    )
    scheduled = _parse_iso(data.get("scheduled_for"))
    fired = _parse_iso(data.get("fired_at"))
    timing_ok = scheduled is not None and fired is not None and fired >= scheduled
    checks.append(
        make_check(
            "evidence_schedule_created_and_fired_in_order",
            data.get("scheduled_task_created") is True
            and _nonempty(data.get("schedule_id"))
            and timing_ok,
            f"scheduled_task_created={data.get('scheduled_task_created')!r} schedule_id_present={_nonempty(data.get('schedule_id'))} timing_order_ok={timing_ok}",
        )
    )
    checks.append(
        make_check(
            "evidence_occurrence_durable_and_idempotent",
            _nonempty(data.get("occurrence_task_id"))
            and _nonempty(data.get("inbox_event_id"))
            and data.get("durable_across_restart") is True
            and data.get("duplicate_occurrence_suppressed") is True,
            f"occurrence_task_id_present={_nonempty(data.get('occurrence_task_id'))} inbox_event_id_present={_nonempty(data.get('inbox_event_id'))} durable_across_restart={data.get('durable_across_restart')!r} duplicate_occurrence_suppressed={data.get('duplicate_occurrence_suppressed')!r}",
        )
    )
    reply = data.get("reply_text")
    checks.append(
        make_check(
            "evidence_telegram_delivery_and_non_fake_reply",
            _nonempty(data.get("delivered_telegram_message_id"))
            and data.get("owner_matched") is True
            and data.get("fake_llm_used") is False
            and data.get("reply_non_fake") is True
            and _reply_safe(reply),
            f"message_id_present={_nonempty(data.get('delivered_telegram_message_id'))} owner_matched={data.get('owner_matched')!r} fake_llm_used={data.get('fake_llm_used')!r} reply_non_fake={data.get('reply_non_fake')!r} reply_chars={len(reply) if isinstance(reply, str) else 0}",
        )
    )
    return checks


def validate_memory_skills_persistence(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.memory_skills_persistence.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    restart_at = _parse_iso(data.get("service_restart_at"))
    verified_at = _parse_iso(data.get("verified_at"))
    restart_ok = (
        data.get("restart_performed") is True
        and restart_at is not None
        and verified_at is not None
        and verified_at >= restart_at
        and _positive_int(data.get("restart_count"))
    )
    checks.append(
        make_check(
            "evidence_service_restart_performed",
            restart_ok,
            f"restart_performed={data.get('restart_performed')!r} restart_count={data.get('restart_count')!r} timing_order_ok={restart_at is not None and verified_at is not None and verified_at >= restart_at}",
        )
    )
    before = data.get("memory_fact_count_before")
    after = data.get("memory_fact_count_after")
    memory_ok = (
        data.get("memory_fact_survived") is True
        and data.get("memory_episode_survived") is True
        and data.get("memory_chunk_survived") is True
        and data.get("procedural_skill_survived") is True
        and _positive_int(before)
        and _positive_int(after)
        and isinstance(before, int)
        and isinstance(after, int)
        and after >= before
        and data.get("db_integrity_ok") is True
    )
    checks.append(
        make_check(
            "evidence_memory_rows_survived_restart",
            memory_ok,
            f"facts={data.get('memory_fact_survived')!r} episodes={data.get('memory_episode_survived')!r} chunks={data.get('memory_chunk_survived')!r} procedural_skills={data.get('procedural_skill_survived')!r} counts={before!r}->{after!r} db_integrity_ok={data.get('db_integrity_ok')!r}",
        )
    )
    skill_before = data.get("skill_sha256_before")
    skill_after = data.get("skill_sha256_after")
    skill_ok = (
        data.get("skill_file_survived") is True
        and _sha256(skill_before)
        and _sha256(skill_after)
        and skill_before == skill_after
        and _nonempty(data.get("skill_name_sha256"))
    )
    checks.append(
        make_check(
            "evidence_skill_file_survived_restart",
            skill_ok,
            f"skill_file_survived={data.get('skill_file_survived')!r} hashes_valid={_sha256(skill_before) and _sha256(skill_after)} hashes_match={skill_before == skill_after} skill_name_hash_valid={_sha256(data.get('skill_name_sha256'))}",
        )
    )
    return checks


def validate_backups_security(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.backups_security.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    checks.append(
        make_check(
            "evidence_backup_created_integrity_and_location",
            data.get("backup_created") is True
            and data.get("backup_integrity_ok") is True
            and _iso_tz(data.get("backup_created_at"))
            and _sha256(data.get("backup_sha256"))
            and data.get("backup_outside_data_root") is True,
            f"backup_created={data.get('backup_created')!r} integrity={data.get('backup_integrity_ok')!r} backup_sha_valid={_sha256(data.get('backup_sha256'))} outside_data_root={data.get('backup_outside_data_root')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_restore_rehearsal_verified",
            data.get("restore_rehearsal_ok") is True
            and data.get("restored_integrity_ok") is True
            and _iso_tz(data.get("restore_verified_at")),
            f"restore_rehearsal_ok={data.get('restore_rehearsal_ok')!r} restored_integrity_ok={data.get('restored_integrity_ok')!r} restore_verified_at={data.get('restore_verified_at')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_ledger_marker_pair_preserved_without_renewal",
            data.get("ledger_marker_exact_bytes") is True
            and data.get("ledger_auth_id_match") is True
            and data.get("ledger_not_renewed") is True
            and _sha256(data.get("ledger_sha256"))
            and _sha256(data.get("marker_sha256")),
            f"exact_bytes={data.get('ledger_marker_exact_bytes')!r} auth_id_match={data.get('ledger_auth_id_match')!r} not_renewed={data.get('ledger_not_renewed')!r} hashes_valid={_sha256(data.get('ledger_sha256')) and _sha256(data.get('marker_sha256'))}",
        )
    )
    checks.append(
        make_check(
            "evidence_backup_security_no_credentials_private_permissions",
            data.get("no_credentials_in_backup") is True
            and data.get("private_permissions") is True
            and data.get("secret_scan_clean") is True,
            f"no_credentials={data.get('no_credentials_in_backup')!r} private_permissions={data.get('private_permissions')!r} secret_scan_clean={data.get('secret_scan_clean')!r}",
        )
    )
    return checks


def validate_automatic_recovery(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.automatic_recovery.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    restart_at = _parse_iso(data.get("restart_performed_at"))
    recovered_at = _parse_iso(data.get("recovered_at"))
    restart_ok = (
        data.get("service_restart_verified") is True
        and data.get("service_active_after_restart") is True
        and data.get("manual_intervention_required") is False
        and restart_at is not None
        and recovered_at is not None
        and recovered_at >= restart_at
    )
    checks.append(
        make_check(
            "evidence_service_restart_recovered_automatically",
            restart_ok,
            f"service_restart_verified={data.get('service_restart_verified')!r} active_after_restart={data.get('service_active_after_restart')!r} manual_intervention={data.get('manual_intervention_required')!r} timing_order_ok={restart_at is not None and recovered_at is not None and recovered_at >= restart_at}",
        )
    )
    checks.append(
        make_check(
            "evidence_outbox_drained_after_restart",
            data.get("outbox_recovered") is True
            and _positive_int(data.get("pending_outbox_count_before"))
            and _nonneg_int(data.get("pending_outbox_count_after"))
            and data.get("pending_outbox_count_after") == 0,
            f"outbox_recovered={data.get('outbox_recovered')!r} before={data.get('pending_outbox_count_before')!r} after={data.get('pending_outbox_count_after')!r}",
        )
    )
    checks.append(
        make_check(
            "evidence_single_instance_and_boot_recovery",
            data.get("single_instance_lock_held") is True
            and data.get("boot_recovery_verified") is True
            and _nonempty(data.get("boot_id_before"))
            and _nonempty(data.get("boot_id_after"))
            and data.get("boot_id_before") != data.get("boot_id_after"),
            f"single_instance_lock_held={data.get('single_instance_lock_held')!r} boot_recovery_verified={data.get('boot_recovery_verified')!r} boot_id_changed={_nonempty(data.get('boot_id_before')) and _nonempty(data.get('boot_id_after')) and data.get('boot_id_before') != data.get('boot_id_after')}",
        )
    )
    checks.append(
        make_check(
            "evidence_downtime_recorded",
            _nonneg_number(data.get("downtime_seconds")),
            f"downtime_seconds={data.get('downtime_seconds')!r}",
        )
    )
    return checks


def validate_cutover(path: Path, *, head_commit: str) -> list[dict[str, Any]]:
    load = load_evidence(path)
    checks = _common_checks(
        load,
        expected_schema="sahayak.phase06.cutover_evidence.v1",
        head_commit=head_commit,
    )
    if load.data is None:
        return checks
    data = load.data
    env_ok, env_detail = _environment_is_cloud(data)
    checks.append(make_check("evidence_environment_is_cloud", env_ok, env_detail))
    laptop_off_at = _parse_iso(data.get("laptop_off_at"))
    completed_at = _parse_iso(data.get("cutover_completed_at"))
    cutover_ok = (
        data.get("laptop_off") is True
        and laptop_off_at is not None
        and completed_at is not None
        and completed_at >= laptop_off_at
        and _nonempty(data.get("verification_method"))
    )
    checks.append(
        make_check(
            "evidence_laptop_powered_off_during_cutover",
            cutover_ok,
            f"laptop_off={data.get('laptop_off')!r} laptop_off_at={data.get('laptop_off_at')!r} completed_at={data.get('cutover_completed_at')!r} verification_method_present={_nonempty(data.get('verification_method'))}",
        )
    )
    checks.append(
        make_check(
            "evidence_fresh_copy_and_rollback_checkpoint_verified",
            data.get("fresh_db_state_copy_verified") is True
            and data.get("db_integrity_ok") is True
            and data.get("rollback_checkpoint_created") is True
            and data.get("rollback_restore_verified") is True
            and _sha256(data.get("rollback_checkpoint_sha256")),
            f"fresh_copy={data.get('fresh_db_state_copy_verified')!r} db_integrity_ok={data.get('db_integrity_ok')!r} rollback_created={data.get('rollback_checkpoint_created')!r} rollback_restore={data.get('rollback_restore_verified')!r} checkpoint_sha_valid={_sha256(data.get('rollback_checkpoint_sha256'))}",
        )
    )
    checks.append(
        make_check(
            "evidence_ledger_marker_pair_and_no_renewal",
            data.get("ledger_marker_exact_byte_pair") is True
            and data.get("ledger_auth_id_match") is True
            and data.get("ledger_not_renewed") is True
            and _sha256(data.get("ledger_sha256"))
            and _sha256(data.get("marker_sha256")),
            f"exact_byte_pair={data.get('ledger_marker_exact_byte_pair')!r} auth_id_match={data.get('ledger_auth_id_match')!r} not_renewed={data.get('ledger_not_renewed')!r} hashes_valid={_sha256(data.get('ledger_sha256')) and _sha256(data.get('marker_sha256'))}",
        )
    )
    provider = _str(data.get("cloud_provider"))
    checks.append(
        make_check(
            "evidence_cloud_runtime_active_after_laptop_off",
            data.get("cloud_runtime_active") is True
            and data.get("telegram_polling_active") is True
            and data.get("single_instance_lock_held") is True
            and bool(provider)
            and not any(
                marker in provider.lower() for marker in ("local", "laptop", "fake", "localhost")
            ),
            f"cloud_runtime_active={data.get('cloud_runtime_active')!r} telegram_polling_active={data.get('telegram_polling_active')!r} single_instance_lock_held={data.get('single_instance_lock_held')!r} cloud_provider={data.get('cloud_provider')!r}",
        )
    )
    reply = data.get("post_cutover_reply_text")
    checks.append(
        make_check(
            "evidence_post_cutover_real_token_harbor_reply",
            data.get("post_cutover_reply_verified") is True
            and _nonempty(data.get("post_cutover_request_id"))
            and _str(data.get("provider")).lower() == "tokenharbor"
            and data.get("fake_llm_used") is False
            and data.get("local_ollama_required") is False
            and _reply_safe(reply),
            f"reply_verified={data.get('post_cutover_reply_verified')!r} request_id_present={_nonempty(data.get('post_cutover_request_id'))} provider={data.get('provider')!r} fake_llm_used={data.get('fake_llm_used')!r} local_ollama_required={data.get('local_ollama_required')!r} reply_chars={len(reply) if isinstance(reply, str) else 0}",
        )
    )
    return checks


VALIDATORS = {
    "cloud_inference_real": validate_cloud_inference,
    "cloud_compute_deployment": validate_cloud_compute,
    "telegram_lifecycle": validate_telegram_lifecycle,
    "artifact_delivery": validate_artifact_delivery,
    "website_publishing": validate_website_publishing,
    "scheduled_tasks": validate_scheduled_tasks,
    "memory_skills_restart_persistence": validate_memory_skills_persistence,
    "backups_security": validate_backups_security,
    "automatic_recovery": validate_automatic_recovery,
    "migration_cutover": validate_cutover,
}
