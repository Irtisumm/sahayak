"""Static/black-box and orchestrated gates for the Phase 6 local acceptance harness."""

from __future__ import annotations

import ast
import json
import os
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from dynamic_probes import (
    BUDGET_PROBE,
    E2E_PROBE,
    OUTBOX_PROBE,
    PERSISTENCE_PROBE,
    TOPOLOGY_PROBE,
    ProbeContext,
    prepare_e2e_fixtures,
    run_disabled_entrypoints_probe,
    run_disposable_backup_rehearsal,
    run_memory_skills_probe,
    run_optional_disabled_probe,
    run_r2_probe,
)
from evidence import EVIDENCE_FILES, VALIDATORS
from migration_rehearsal import run_migration_rehearsal
from qa_common import (
    FileRef,
    Redactor,
    ReleaseIndex,
    is_forbidden_env_name,
    is_harness_owned,
    is_sensitive_path,
    load_json_safely,
    make_check,
    make_result,
    run_command,
    safe_read_text,
    safe_subprocess_env,
)

BASE_DEPLOY_PREFIXES = (
    "deploy/phase05-acceptance/",
    "deploy/hermes-phase05/",
    "deploy/deploy_candidate.ps1",
    "deploy/start_bridge.ps1",
)
DEV_PREFIXES = ("benchmarks/", "tests/", "docs/", ".git/")
UNIT_SUFFIXES = {".service", ".timer", ".target", ".path", ".mount", ".socket"}
SCRIPT_SUFFIXES = {".sh", ".bash", ".ps1", ".py", ".bat", ".cmd"}
DEFAULT_ACCEPTED_REF = "sahayak-v2-phase05-accepted"
SHA256_RE = re.compile(r"(?:sha256:)?[0-9a-f]{64}", re.IGNORECASE)


@dataclass(slots=True)
class GateContext:
    release_root: Path
    work_dir: Path
    index: ReleaseIndex
    python: Path
    accepted_ref: str | None
    evidence_dir: Path | None
    inference_evidence: Path | None
    head_commit: str
    redactor: Redactor
    probe: ProbeContext
    cache: dict[str, Any] = field(default_factory=dict)

    def text(self, rel: str) -> str:
        mapping = self.index.by_rel()
        if rel not in mapping:
            return ""
        item = mapping[rel]
        if not item.path.is_file() or is_sensitive_path(rel):
            return ""
        try:
            return safe_read_text(item.path, root=self.release_root)
        except (OSError, ValueError):
            return ""

    def cloud_deploy_files(self) -> list[FileRef]:
        result: list[FileRef] = []
        for item in self.index.files:
            rel = item.rel
            if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES):
                continue
            if rel.startswith(BASE_DEPLOY_PREFIXES):
                continue
            if rel.startswith("deploy/"):
                if not is_sensitive_path(rel) and _is_text_candidate(item):
                    result.append(item)
                continue
            if item.suffix in UNIT_SUFFIXES and not is_sensitive_path(rel):
                result.append(item)
        return result

    def cloud_deploy_texts(self) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for item in self.cloud_deploy_files():
            try:
                pairs.append((item.rel, self.index.read_text(item)))
            except (OSError, ValueError):
                continue
        return pairs

    def all_deploy_texts(self, *, include_base: bool = True) -> list[tuple[str, str]]:
        pairs: list[tuple[str, str]] = []
        for item in self.index.files:
            rel = item.rel
            if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES):
                continue
            if not rel.startswith("deploy/"):
                continue
            if not include_base and rel.startswith(BASE_DEPLOY_PREFIXES):
                continue
            if is_sensitive_path(rel) or not _is_text_candidate(item):
                continue
            try:
                pairs.append((rel, self.index.read_text(item)))
            except (OSError, ValueError):
                continue
        return pairs


def _is_text_candidate(item: FileRef) -> bool:
    if item.name.startswith("Dockerfile") or item.name == "Makefile":
        return True
    if item.suffix in {
        ".py",
        ".md",
        ".txt",
        ".json",
        ".yaml",
        ".yml",
        ".toml",
        ".ini",
        ".cfg",
        ".conf",
    }:
        return True
    if item.suffix in {
        ".sh",
        ".bash",
        ".ps1",
        ".bat",
        ".cmd",
        ".env",
        ".example",
        ".service",
        ".timer",
        ".target",
        ".path",
        ".mount",
        ".socket",
    }:
        return True
    return False


def _active_lines(text: str) -> list[tuple[int, str]]:
    lines: list[tuple[int, str]] = []
    for number, raw in enumerate(text.splitlines(), 1):
        stripped = raw.strip()
        if (
            not stripped
            or stripped.startswith("#")
            or stripped.startswith(";")
            or stripped.startswith("//")
        ):
            continue
        lines.append((number, raw))
    return lines


def _rel_list(items: list[str], limit: int = 8) -> str:
    shown = items[:limit]
    suffix = f" (+{len(items) - limit} more)" if len(items) > limit else ""
    return ", ".join(shown) + suffix if shown else "none"


# ---------------------------------------------------------------------------
# 1. accepted source identity
# ---------------------------------------------------------------------------


def gate_source_identity(ctx: GateContext) -> dict[str, Any]:
    root = ctx.release_root
    env = safe_subprocess_env(root)
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    ref = (ctx.accepted_ref or DEFAULT_ACCEPTED_REF).strip()

    def git(*args: str) -> tuple[int, str, str]:
        result = run_command(["git", "-C", str(root), *args], cwd=ctx.work_dir, env=env, timeout=30)
        return result.returncode, result.stdout.strip(), result.stderr.strip()

    rc, top, err = git("rev-parse", "--show-toplevel")
    top_ok = rc == 0 and bool(top) and Path(top).resolve() == root
    checks.append(
        make_check("release_root_is_git_worktree", top_ok, top if top_ok else _short_error(err))
    )

    rc, head, err = git("rev-parse", "HEAD")
    head = head.strip()
    if rc != 0 or not re.fullmatch(r"[0-9a-f]{40}", head):
        checks.append(make_check("head_revision_resolves", False, _short_error(err)))
    else:
        checks.append(make_check("head_revision_resolves", True, head[:12]))

    rc, target, err = git("rev-parse", "--verify", f"{ref}^{{commit}}")
    target = target.strip()
    target_ok = rc == 0 and bool(re.fullmatch(r"[0-9a-f]{40}", target))
    checks.append(
        make_check(
            "accepted_ref_resolves",
            target_ok,
            f"{ref} -> {target[:12]}" if target_ok else _short_error(err),
        )
    )

    if target_ok and head:
        checks.append(
            make_check(
                "head_matches_accepted_ref",
                head == target,
                f"HEAD={head[:12]} accepted={target[:12]} ({ref})",
            )
        )
    else:
        checks.append(
            make_check("head_matches_accepted_ref", False, "could not resolve HEAD or accepted ref")
        )

    # If a tag/tag-like ref was supplied, it must be a real tag (or a raw commit SHA).
    if re.fullmatch(r"[0-9a-f]{7,40}", ref):
        checks.append(make_check("accepted_ref_form", True, "commit SHA"))
    else:
        rc_tag, tag_target, _ = git("rev-parse", "--verify", f"refs/tags/{ref}^{{commit}}")
        tag_ok = rc_tag == 0 and tag_target.strip() == target
        checks.append(
            make_check(
                "accepted_ref_is_tag",
                tag_ok,
                f"tag {ref}" if tag_ok else f"{ref!r} is not an annotated/lightweight tag",
            )
        )

    rc, status, err = git("status", "--porcelain", "--untracked-files=no")
    tracked_clean = rc == 0 and status == ""
    detail = "clean" if tracked_clean else _short_error(status or err)
    checks.append(make_check("tracked_worktree_clean", tracked_clean, detail))

    rc, untracked, err = git("ls-files", "--others", "--exclude-standard")
    if rc == 0:
        leftovers = [
            line.strip()
            for line in untracked.splitlines()
            if line.strip() and not is_harness_owned(line.strip())
        ]
        checks.append(
            make_check(
                "no_unaccepted_untracked_files",
                not leftovers,
                _rel_list(leftovers) if leftovers else "none outside QA paths",
            )
        )
    else:
        checks.append(make_check("no_unaccepted_untracked_files", False, _short_error(err)))

    # Optional release manifest identity consistency (if present).
    manifest_notes: list[str] = []
    for item in ctx.index.files:
        rel = item.rel
        if not rel.startswith("deploy/cloud/") or is_harness_owned(rel) or is_sensitive_path(rel):
            continue
        low = item.name.lower()
        if not (
            low.endswith(".json") and ("manifest" in low or "checkpoint" in low or "release" in low)
        ):
            continue
        data, error = load_json_safely(item.path)
        if error or not isinstance(data, dict):
            continue
        evidence.append(rel)
        for key in ("source_commit", "commit", "revision", "accepted_commit", "source_revision"):
            value = str(data.get(key) or "").strip()
            if re.fullmatch(r"[0-9a-f]{40}", value):
                manifest_notes.append(f"{rel}:{key}={'match' if value == head else 'MISMATCH'}")
                if value != head:
                    checks.append(
                        make_check(
                            "release_manifest_identity_matches",
                            False,
                            f"{rel} {key} differs from HEAD",
                        )
                    )
        for key in ("source_tag", "tag", "accepted_tag"):
            value = str(data.get(key) or "").strip()
            if value:
                tag_rc, tag_sha, _ = git("rev-parse", "--verify", f"refs/tags/{value}^{{commit}}")
                if tag_rc == 0 and tag_sha.strip():
                    manifest_notes.append(
                        f"{rel}:{key}={'match' if tag_sha.strip() == head else 'MISMATCH'}"
                    )
                    if tag_sha.strip() != head:
                        checks.append(
                            make_check(
                                "release_manifest_identity_matches",
                                False,
                                f"{rel} tag {value} differs from HEAD",
                            )
                        )
    if manifest_notes:
        checks.append(
            make_check(
                "release_manifest_identity_consistent",
                all(not n.endswith("MISMATCH") for n in manifest_notes),
                "; ".join(manifest_notes[:5]),
            )
        )

    if not any(c["name"] == "release_manifest_identity_matches" for c in checks):
        checks.append(
            make_check(
                "release_manifest_identity_matches",
                True,
                "no release manifest conflict"
                if manifest_notes
                else "no release identity manifest present; HEAD verified via git directly",
            )
        )

    return make_result(
        "source_identity",
        "Accepted source identity (tag/commit and clean tracked tree)",
        "static",
        checks,
        evidence=evidence,
        detail=f"accepted_ref={ref} head={head[:12] if head else '<unresolved>'}",
    )


def _short_error(value: str) -> str:
    text = " ".join(str(value).split())
    return text[:300] if text else "empty output"


# ---------------------------------------------------------------------------
# 2. release hygiene (no secrets/env files)
# ---------------------------------------------------------------------------


def gate_release_hygiene(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    forbidden_env: list[str] = []
    forbidden_material: list[str] = []
    runtime_state: list[str] = []
    escaping_links: list[str] = []
    findings: list[tuple[str, int, str]] = []

    for rel, target in ctx.index.symlinks:
        if is_harness_owned(rel):
            continue
        link_path = ctx.release_root / rel
        resolved = (
            (link_path.parent / target).resolve()
            if not Path(target).is_absolute()
            else Path(target).resolve()
        )
        if not resolved.is_relative_to(ctx.release_root):
            escaping_links.append(rel)

    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel):
            continue
        name = item.name.lower()
        if is_forbidden_env_name(name):
            forbidden_env.append(rel)
            continue
        if item.suffix.lower() in {".pem", ".key", ".p12", ".pfx", ".kdbx", ".jks"} or name in {
            "id_rsa",
            "id_ed25519",
            "id_ecdsa",
            ".netrc",
            ".pypirc",
        }:
            forbidden_material.append(rel)
            continue
        if re.search(
            r"(?:^|[._-])(?:token|secret|credential|credentials|password|passwd)(?:[._-]|$)", name
        ):
            if item.suffix.lower() not in {".py", ".md", ".rst"} or name.endswith(".token"):
                forbidden_material.append(rel)
                continue
        if item.suffix.lower() in {".db", ".sqlite", ".sqlite3", ".db-wal", ".db-shm"}:
            if not rel.startswith(DEV_PREFIXES) and not rel.startswith("benchmarks/"):
                forbidden_material.append(rel)
                continue
        top = rel.split("/", 1)[0]
        if top in {"data", "var", "backups", "logs", "workspace"} and name != ".gitkeep":
            runtime_state.append(rel)
            continue
        if rel.startswith(DEV_PREFIXES) or rel.startswith("benchmarks/") or is_sensitive_path(rel):
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        if not text:
            continue
        # High-confidence credential material in shipping files.
        for number, raw in _active_lines(text):
            for label, pattern in _secret_patterns():
                for match in pattern.finditer(raw):
                    preview = ctx.redactor.redact(match.group(0))
                    findings.append((rel, number, f"{label}: {preview}"))
            # Placeholder env/config templates: secret-named assignments must be empty/placeholders.
            if _is_env_or_config_template(item):
                env_match = re.match(
                    r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY))\s*[:=]\s*(.*)$",
                    raw,
                )
                if env_match:
                    key = env_match.group(1)
                    value = env_match.group(2).strip()
                    if (
                        value.startswith(("'", '"'))
                        and value.endswith(("'", '"'))
                        and len(value) >= 2
                    ):
                        value = value[1:-1]
                    value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
                    if value and not _placeholder_ok(value, key):
                        findings.append(
                            (
                                rel,
                                number,
                                f"non-placeholder-secret-assignment({key})=<REDACTED:assignment>",
                            )
                        )

    checks.append(
        make_check(
            "no_env_files_except_examples",
            not forbidden_env,
            f"forbidden env files: {_rel_list(forbidden_env)}"
            if forbidden_env
            else "only *.env.example placeholders present",
        )
    )
    checks.append(
        make_check(
            "no_key_credential_or_state_material",
            not forbidden_material and not runtime_state,
            (
                f"forbidden material: {_rel_list(forbidden_material)}; runtime state: {_rel_list(runtime_state)}"
                if forbidden_material or runtime_state
                else "no key/credential/DB/runtime-state files in release paths"
            ),
        )
    )
    checks.append(
        make_check(
            "no_escaping_symlinks",
            not escaping_links,
            f"escaping symlinks: {_rel_list(escaping_links)}" if escaping_links else "none",
        )
    )
    unique_findings = sorted(set(findings))
    detail_findings = "; ".join(f"{rel}:{line} {label}" for rel, line, label in unique_findings[:8])
    if len(unique_findings) > 8:
        detail_findings += f" (+{len(unique_findings) - 8} more)"
    checks.append(
        make_check(
            "no_hardcoded_secrets_in_shipping_files",
            not unique_findings,
            detail_findings
            if unique_findings
            else "no secret patterns in shipping files or placeholder templates",
        )
    )

    env_example_present = any(
        (not is_harness_owned(item.rel)) and item.name.lower().endswith(".env.example")
        for item in ctx.index.files
    )
    checks.append(
        make_check(
            "placeholder_env_example_present",
            env_example_present,
            "env example template present"
            if env_example_present
            else "no *.env.example template found",
        )
    )

    return make_result(
        "release_hygiene",
        "No secrets, env files, key material, or runtime state shipped in the release",
        "static",
        checks,
        evidence=evidence,
    )


def _secret_patterns() -> tuple[tuple[str, re.Pattern[str]], ...]:
    from qa_common import SECRET_PATTERNS

    return SECRET_PATTERNS


def _is_env_or_config_template(item: FileRef) -> bool:
    low = item.name.lower()
    if ".env" in low or low.endswith(".example") or low.endswith(".sample"):
        return True
    if item.rel.startswith("deploy/"):
        return item.suffix.lower() in {
            ".yml",
            ".yaml",
            ".service",
            ".conf",
            ".env",
            ".example",
            ".sh",
            ".ps1",
            ".toml",
            ".ini",
            ".cfg",
            ".json",
        }
    return False


def _placeholder_ok(value: str, key: str = "") -> bool:
    from qa_common import _is_placeholder_secret

    return _is_placeholder_secret(value, key=key)


# ---------------------------------------------------------------------------
# 3. runtime topology (SQLite + InlineQueue + polling)
# ---------------------------------------------------------------------------


RAILWAY_CONFIG_NAMES = {"railway.json", "railway.toml", "railway.yaml", "railway.yml"}


def _railway_deploy_texts(ctx: GateContext) -> list[tuple[str, str]]:
    """Discover optional Railway deployment assets (deploy/railway/** or root config)."""

    pairs: list[tuple[str, str]] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES) or is_sensitive_path(rel):
            continue
        if not (rel.startswith("deploy/railway/") or item.name in RAILWAY_CONFIG_NAMES):
            continue
        if not _is_text_candidate(item):
            continue
        try:
            pairs.append((rel, ctx.index.read_text(item)))
        except (OSError, ValueError):
            continue
    return pairs


def _railway_entrypoint_assessment(pairs: list[tuple[str, str]]) -> tuple[bool, str]:
    """Static safety assessment for the single-process Railway deployment path."""

    if not pairs:
        return False, "no Railway deployment files discovered"
    script_text = "\n".join(
        text
        for rel, text in pairs
        if Path(rel).suffix.lower() in SCRIPT_SUFFIXES
        or Path(rel).name.lower().startswith("dockerfile")
    )
    config_text = "\n".join(text for rel, text in pairs if Path(rel).name in RAILWAY_CONFIG_NAMES)
    marks = {
        "single_process_lite_launch": bool(
            re.search(r"(?:exec\s+)?python(?:3)?\s+-m\s+apps\.run_lite", script_text)
        ),
        "live_lock_preflight": "--check-lock" in script_text,
        "persistence_audit_preflight": "apps.persistence_audit" in script_text,
        "symlink_db_refusal": bool(re.search(r'-L\s+"?\$\{?DB_PATH\b', script_text)),
        "absolute_persistent_data_root": bool(
            re.search(r"SAHAYAK_DATA_ROOT[^\n]*/data", script_text)
        ),
        "inline_queue_and_polling": bool(
            re.search(r"QUEUE_BACKEND=inline", script_text)
            and re.search(r"TELEGRAM_MODE=polling", script_text)
        ),
        "backup_and_status_subcommands": bool(
            re.search(r"\bbackup\)", script_text) and re.search(r"\bstatus\)", script_text)
        ),
        "placeholder_env_refusal": bool(
            re.search(r"is_bad_env_value|placeholder", script_text, re.IGNORECASE)
        ),
    }
    config_ok = True
    if config_text:
        config_ok = bool(
            re.search(r"entrypoint\.sh|apps\.run_lite", config_text)
            and re.search(
                r"restartPolicyType\s*[:=]\s*[\"']?(?:ALWAYS|ON_FAILURE|on-failure|always)",
                config_text,
                re.IGNORECASE,
            )
        )
    ok = all(marks.values()) and config_ok
    detail = " ".join(f"{name}={value}" for name, value in marks.items())
    if config_text:
        detail += f" railway_config_restart_policy_ok={config_ok}"
    else:
        detail += " railway_config_absent_optional=true"
    return ok, detail


def gate_runtime_topology(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    probe = ctx.probe.probe("topology_probe", TOPOLOGY_PROBE, timeout=90.0)
    checks.append(
        make_check(
            "lite_runtime_resolves_sqlite_inline_polling",
            bool(probe.get("ok")),
            (
                f"queue={probe.get('queue_class')}/{probe.get('queue_backend')} "
                f"db_scheme={probe.get('database_url_scheme')} telegram={probe.get('telegram_mode')} "
                f"default_telegram={probe.get('default_telegram_mode')}"
                if probe.get("ok")
                else str(probe.get("error") or probe.get("stderr") or "probe failed")
            ),
        )
    )
    evidence.append("apps/run_lite.py")
    evidence.append("core/config.py")

    deploy_pairs = ctx.cloud_deploy_texts()
    if deploy_pairs:
        violations: list[str] = []
        legacy_services: list[str] = []
        lite_launch: list[str] = []
        for rel, text in deploy_pairs:
            suffix = Path(rel).suffix.lower()
            for number, raw in _active_lines(text):
                low = raw.lower()
                if re.search(r"\bqueue_backend\b\s*[:=]\s*[\"']?arq\b", low):
                    violations.append(f"{rel}:{number} QUEUE_BACKEND=arq")
                if re.search(r"\bdatabase_url\b\s*[:=].*postgres", low):
                    violations.append(f"{rel}:{number} DATABASE_URL=postgres")
                if re.search(r"\bredis_url\b\s*[:=].*redis://", low):
                    violations.append(f"{rel}:{number} REDIS_URL=redis")
                if re.search(r"\btelegram_mode\b\s*[:=]\s*[\"']?webhook\b", low):
                    violations.append(f"{rel}:{number} TELEGRAM_MODE=webhook")
                if suffix in {".yml", ".yaml"} and re.match(r"^\s*(postgres|redis)\s*:\s*$", low):
                    violations.append(f"{rel}:{number} active postgres/redis service")
                if suffix in {".yml", ".yaml"} and re.search(
                    r"image\s*:\s*[\"']?(postgres|pgvector|redis)[:\"']", low
                ):
                    violations.append(f"{rel}:{number} postgres/redis image")
                if re.search(
                    r"\b(?:apps\.worker\.main|apps\.api\.main|apps\.telegram_poller)\b", raw
                ):
                    legacy_services.append(f"{rel}:{number}")
                if re.search(r"apps\.run_lite|run_lite|sahayak-lite", raw, re.IGNORECASE):
                    lite_launch.append(f"{rel}:{number}")
        checks.append(
            make_check(
                "no_silent_postgres_redis_arq_webhook_switch_in_deploy_config",
                not violations,
                _rel_list(violations)
                if violations
                else "no non-accepted topology overrides in cloud deployment files",
            )
        )
        checks.append(
            make_check(
                "no_legacy_worker_api_poller_services_in_accepted_runtime",
                not legacy_services,
                _rel_list(legacy_services) if legacy_services else "none",
            )
        )
        checks.append(
            make_check(
                "cloud_deployment_launches_lite_runtime",
                bool(lite_launch),
                _rel_list(lite_launch)
                if lite_launch
                else "cloud deployment files do not reference apps.run_lite",
            )
        )
    else:
        checks.append(
            make_check(
                "no_silent_postgres_redis_arq_webhook_switch_in_deploy_config",
                True,
                "no Phase 6 deployment files found; base runtime verified dynamically",
            )
        )

    outbox_text = ctx.text("core/gateway/outbox.py")
    run_lite_text = ctx.text("apps/run_lite.py")
    checks.append(
        make_check(
            "run_lite_hardcodes_sqlite_inline",
            bool(
                re.search(r"sqlite\+aiosqlite:///\./data/sahayak\.db", run_lite_text)
                and re.search(r'queue_backend\s*=\s*["\']inline["\']', run_lite_text)
            ),
            "apps/run_lite.py lite_settings sets SQLite + inline",
        )
    )
    checks.append(
        make_check(
            "settings_default_telegram_mode_polling",
            'telegram_mode: Literal["polling", "webhook"] = "polling"' in ctx.text("core/config.py")
            or bool(re.search(r'telegram_mode.*=\s*["\']polling["\']', ctx.text("core/config.py"))),
            "core/config.py defaults TELEGRAM_MODE to polling",
        )
    )
    _ = outbox_text
    return make_result(
        "runtime_topology",
        "Accepted SQLite + InlineQueue + polling topology (no silent Postgres/Redis/arq switch)",
        "static+dynamic",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 4. persistent paths
# ---------------------------------------------------------------------------


def gate_persistent_paths(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    probe = ctx.probe.probe("persistence_probe", PERSISTENCE_PROBE, timeout=120.0)
    data = probe if isinstance(probe, dict) else {}
    runtime_ok = bool(data.get("ok"))
    checks.append(
        make_check(
            "runtime_stores_are_file_backed_and_persist_across_reopen",
            runtime_ok,
            (
                f"db={data.get('database_default_path')} budget={data.get('budget_default_path')} "
                f"artifacts={data.get('artifacts_default_dir')} tables_roundtrip="
                f"{data.get('roundtrip', {}).get('found_after_reopen')}"
                if runtime_ok
                else str(data.get("error") or "probe failed")
            ),
        )
    )

    deploy_pairs = ctx.cloud_deploy_texts()
    active_entries: list[tuple[str, int, str]] = []
    for rel, text in deploy_pairs:
        for number, raw in _active_lines(text):
            active_entries.append((rel, number, raw))
    combined = "\n".join(raw for _rel, _num, raw in active_entries)

    checks.append(
        make_check(
            "phase6_deployment_storage_config_present",
            bool(deploy_pairs),
            (
                f"{len(deploy_pairs)} cloud deployment config file(s) inspected"
                if deploy_pairs
                else "no Phase 6 deployment/persistence configs found (expected under deploy/cloud or systemd units)"
            ),
        )
    )

    persistent_decl = bool(
        re.search(
            r"(?i)(StateDirectory\s*=.*\S|ReadWritePaths\s*=.*\S|WorkingDirectory\s*=\s*/(?!tmp)|^\s*volumes\s*:\s*$|^\s*-\s+\S+\s*:\s*/\S+|/var/lib/[\w.-]+|/data/[\w.-]+|/srv/[\w.-]+|/opt/[\w./-]+/(?:data|var|state))",
            combined,
            re.MULTILINE,
        )
    )
    checks.append(
        make_check(
            "persistent_storage_declaration_present",
            persistent_decl,
            "StateDirectory/ReadWritePaths/volume or /var/lib path declaration"
            if persistent_decl
            else "no persistent storage declaration found",
        )
    )

    ephemeral_lines: list[str] = []
    data_keywords = re.compile(
        r"(?i)(sahayak\.db|DATABASE_URL|agent-tasks|SAHAYAK_TASK_RESULTS_DIR|skills_repo|SKILLS_DIR|budget|ledger)"
    )
    for rel, number, raw in active_entries:
        if re.search(r"(/tmp/|/run/|/dev/shm|\btmpfs\b)", raw) and data_keywords.search(raw):
            ephemeral_lines.append(f"{rel}:{number}")
    checks.append(
        make_check(
            "no_ephemeral_tmp_tmpfs_for_persistent_stores",
            not ephemeral_lines,
            _rel_list(ephemeral_lines)
            if ephemeral_lines
            else "no /tmp, /run, /dev/shm or tmpfs declared for persistent stores",
        )
    )

    db_declared = bool(
        re.search(r"(?i)(sahayak\.db|DATABASE_URL\s*[:=].*sqlite|sqlite\+aiosqlite)", combined)
    )
    runtime_missing = set(data.get("missing_tables") or [])

    def _db_backed_ok(table_names: list[str]) -> bool:
        return bool(db_declared and not any(table in runtime_missing for table in table_names))

    category_checks = [
        ("db", db_declared, "SQLite DB path declared in deployment config"),
        (
            "memory",
            _db_backed_ok(["memory_facts", "memory_episodes"]),
            "memory tables persist in the declared SQLite DB",
        ),
        (
            "rag",
            _db_backed_ok(["memory_chunks", "memory_embeddings"]),
            "RAG tables persist in the declared SQLite DB",
        ),
        (
            "outbox",
            _db_backed_ok(["outbox"])
            or bool(re.search(r"(?i)(outbox).*(path|volume|/var/|/srv/|StateDirectory)", combined)),
            "outbox persists in the declared SQLite DB",
        ),
        (
            "skills",
            bool(re.search(r"(?i)(skills_repo|SKILLS_DIR|/skills\b|skills/)", combined)),
            "skills persistent path declared",
        ),
        (
            "artifacts",
            bool(re.search(r"(?i)(agent-tasks|SAHAYAK_TASK_RESULTS_DIR|artifacts)", combined)),
            "artifact persistent path declared",
        ),
        (
            "budget",
            bool(
                re.search(
                    r"(?i)(llm_budget_state|daily_budget|bridge_ledger|SAHAYAK_BRIDGE_LEDGER|budget.*(?:json|path|ledger|/var|/srv))",
                    combined,
                )
            ),
            "budget ledger persistent path declared",
        ),
    ]
    for name, ok, detail in category_checks:
        checks.append(
            make_check(
                f"persistent_path_{name}",
                bool(ok),
                detail if ok else f"{name} persistent path not demonstrated",
            )
        )

    railway_pairs = _railway_deploy_texts(ctx)
    if railway_pairs:
        railway_ok, railway_detail = _railway_entrypoint_assessment(railway_pairs)
        checks.append(
            make_check(
                "railway_entrypoint_persistent_volume_and_preflight",
                railway_ok,
                f"files={_rel_list([rel for rel, _t in railway_pairs])}; {railway_detail}",
            )
        )

    return make_result(
        "persistent_paths",
        "Persistent paths for DB, memory, RAG, skills, artifacts, outbox, and budget",
        "static+dynamic",
        checks,
        evidence=["apps/run_lite.py", "core/config.py", "apps/agent_tasks.py"],
    )


# ---------------------------------------------------------------------------
# 5. automatic restart/recovery units
# ---------------------------------------------------------------------------


def _parse_systemd(text: str) -> dict[str, Any]:
    values: dict[str, list[str]] = {}
    section = ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip()
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        values.setdefault(f"{section}.{key.strip()}", []).append(value.strip())
    return values


def _first(values: dict[str, list[str]], key: str) -> str:
    items = values.get(key) or []
    return items[-1] if items else ""


def _unit_launches_lite(
    exec_starts: list[str], ctx: GateContext, deploy_texts: list[tuple[str, str]]
) -> bool:
    for exec_start in exec_starts:
        # A monitor's ``--services sahayak-lite.service`` argument checks the
        # runtime; it does not launch a second runtime instance.
        if re.search(r"apps\.run_lite|\brun_lite\b", exec_start, re.IGNORECASE):
            return True
        # Resolve a wrapper script path referenced by ExecStart.
        for token in re.split(r"\s+", exec_start):
            token = token.strip("\"'")
            if not token or token.startswith(("-", "/", "@", "+", "!")):
                continue
            rel_path = token.lstrip("./")
            for rel, text in deploy_texts:
                if rel == rel_path or rel.endswith("/" + rel_path):
                    if re.search(r"apps\.run_lite|run_lite", text, re.IGNORECASE):
                        return True
    return False


def gate_restart_units(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    deploy_pairs = ctx.cloud_deploy_texts()
    deploy_texts = [(rel, text) for rel, text in deploy_pairs]
    railway_pairs = _railway_deploy_texts(ctx)
    railway_ok, railway_detail = _railway_entrypoint_assessment(railway_pairs)

    service_units: list[tuple[str, dict[str, Any], str]] = []
    timer_units: list[tuple[str, dict[str, Any], str]] = []
    for item in ctx.index.files:
        if is_harness_owned(item.rel) or item.rel.startswith(DEV_PREFIXES):
            continue
        if item.suffix not in {".service", ".timer"}:
            continue
        if is_sensitive_path(item.rel):
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        parsed = _parse_systemd(text)
        if item.suffix == ".service":
            service_units.append((item.rel, parsed, text))
        else:
            timer_units.append((item.rel, parsed, text))

    runtime_units: list[tuple[str, dict[str, Any], str]] = []
    long_runner_units: list[tuple[str, dict[str, Any], str]] = []
    for rel, parsed, text in service_units:
        exec_starts = parsed.get("Service.ExecStart") or []
        if _unit_launches_lite(exec_starts, ctx, deploy_texts):
            runtime_units.append((rel, parsed, text))
        joined = " ".join(exec_starts).lower()
        if any(token in joined for token in ("hermes", "model_bridge", "bridge_serve")):
            if _first(parsed, "Service.Type").lower() != "oneshot":
                long_runner_units.append((rel, parsed, text))

    evidence.extend(rel for rel, _p, _t in runtime_units)
    checks.append(
        make_check(
            "accepted_runtime_restart_unit_present",
            bool(runtime_units) or railway_ok,
            (
                f"systemd={_rel_list([rel for rel, _p, _t in runtime_units])} "
                f"railway_entrypoint={railway_ok}"
                if runtime_units or railway_ok
                else "no systemd .service unit launching apps.run_lite and no safe Railway entrypoint found"
            ),
        )
    )

    if runtime_units:
        missing_restart = []
        bad_restart = []
        for rel, parsed, _text in runtime_units:
            value = _first(parsed, "Service.Restart").lower()
            if not value:
                missing_restart.append(rel)
            elif value not in {"always", "on-failure"}:
                bad_restart.append(f"{rel} Restart={value}")
        checks.append(
            make_check(
                "runtime_units_auto_restart_on_failure_or_always",
                not missing_restart and not bad_restart,
                (
                    f"missing: {_rel_list(missing_restart)}; invalid: {_rel_list(bad_restart)}"
                    if missing_restart or bad_restart
                    else "all runtime units Restart=always/on-failure"
                ),
            )
        )
        missing_install = [
            rel for rel, parsed, _text in runtime_units if not _first(parsed, "Install.WantedBy")
        ]
        enable_refs: list[str] = []
        for rel, text in deploy_texts:
            for number, raw in _active_lines(text):
                if re.search(r"systemctl\s+enable", raw, re.IGNORECASE):
                    enable_refs.append(f"{rel}:{number}")
        checks.append(
            make_check(
                "runtime_units_enabled_for_boot_recovery",
                not missing_install or bool(enable_refs),
                (
                    f"WantedBy present for {len(runtime_units)} unit(s)"
                    if not missing_install
                    else f"missing WantedBy: {_rel_list(missing_install)}; enable refs: {_rel_list(enable_refs)}"
                ),
            )
        )
    elif railway_ok:
        checks.append(
            make_check(
                "runtime_units_auto_restart_on_failure_or_always",
                True,
                f"no systemd unit; Railway platform-managed restart with safe entrypoint preflight ({railway_detail})",
            )
        )
        checks.append(
            make_check(
                "runtime_units_enabled_for_boot_recovery",
                True,
                "no systemd unit; Railway platform starts the single entrypoint service automatically",
            )
        )
    else:
        checks.append(
            make_check(
                "runtime_units_auto_restart_on_failure_or_always",
                False,
                "no runtime unit or safe Railway entrypoint to inspect",
            )
        )
        checks.append(
            make_check(
                "runtime_units_enabled_for_boot_recovery",
                False,
                "no runtime unit or safe Railway entrypoint to inspect",
            )
        )

    # Recovery of a stale single-instance lock after a crash.
    run_lite_text = ctx.text("apps/run_lite.py")
    lock_recovery_files: list[str] = []
    lock_source = "none"
    if re.search(r"(?i)(flock|fcntl)", run_lite_text) and re.search(
        r"(?i)(lock|stale|reclaim)", run_lite_text
    ):
        lock_recovery_files.append("apps/run_lite.py")
        lock_source = "flock/fcntl in release runtime"
    else:
        for rel, text in deploy_texts:
            if re.search(r"sahayak\.lock", text) and re.search(
                r"(?i)(stale|flock|fcntl|kill\s+-0|os\.kill|pid\s+alive|recover)", text
            ):
                lock_recovery_files.append(rel)
        if lock_recovery_files:
            lock_source = "deployment lock-recovery helper"
    checks.append(
        make_check(
            "stale_single_instance_lock_cannot_block_restart",
            bool(lock_recovery_files),
            (
                f"{lock_source}: {_rel_list(lock_recovery_files)}"
                if lock_recovery_files
                else "no stale-lock recovery found in release runtime or deployment units (run_lite O_EXCL lock would block restart)"
            ),
        )
    )

    if long_runner_units:
        bad_other = [
            rel
            for rel, parsed, _t in long_runner_units
            if _first(parsed, "Service.Restart").lower() not in {"always", "on-failure"}
        ]
        checks.append(
            make_check(
                "auxiliary_services_have_restart_policy",
                not bad_other,
                _rel_list(bad_other)
                if bad_other
                else f"{len(long_runner_units)} auxiliary service(s) covered",
            )
        )
    else:
        checks.append(
            make_check(
                "auxiliary_services_have_restart_policy",
                True,
                "no auxiliary long-running service units found",
            )
        )

    if timer_units:
        checks.append(
            make_check(
                "timer_units_present_for_scheduled_recovery",
                True,
                f"timers: {_rel_list([rel for rel, _p, _t in timer_units])}",
            )
        )
    else:
        checks.append(
            make_check(
                "timer_units_present_for_scheduled_recovery",
                True,
                "no separate recovery timer required",
            )
        )

    if railway_pairs:
        checks.append(
            make_check(
                "railway_entrypoint_single_process_and_preflight_safe",
                railway_ok,
                f"files={_rel_list([rel for rel, _t in railway_pairs])}; {railway_detail}",
            )
        )

    return make_result(
        "restart_recovery_units",
        "Automatic restart and crash-recovery units for the accepted runtime",
        "static",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 6. backup and disposable rollback rehearsal
# ---------------------------------------------------------------------------


def gate_backup_rollback(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    deploy_pairs = ctx.cloud_deploy_texts()

    backup_assets: list[tuple[str, str]] = []
    rollback_assets: list[tuple[str, str]] = []
    for rel, text in deploy_pairs:
        if Path(rel).suffix.lower() not in SCRIPT_SUFFIXES:
            continue
        low = (rel + "\n" + text).lower()
        if "backup" in low and (
            "sqlite" in low
            or "sahayak.db" in low
            or "integrity_check" in low
            or "state" in low
            or "data_dir" in low
            or "data_root" in low
        ):
            backup_assets.append((rel, text))
        if any(token in low for token in ("rollback", "restore", "rehearsal")) and (
            "sqlite" in low or "backup" in low or "integrity_check" in low or "restore" in low
        ):
            rollback_assets.append((rel, text))

    evidence.extend(rel for rel, _t in backup_assets)
    evidence.extend(rel for rel, _t in rollback_assets)
    checks.append(
        make_check(
            "backup_asset_present",
            bool(backup_assets),
            _rel_list([rel for rel, _t in backup_assets])
            if backup_assets
            else "no deploy/cloud backup script found",
        )
    )
    checks.append(
        make_check(
            "disposable_rollback_rehearsal_asset_present",
            bool(rollback_assets),
            _rel_list([rel for rel, _t in rollback_assets])
            if rollback_assets
            else "no deploy/cloud rollback/rehearsal script found",
        )
    )

    backup_text = "\n".join(text for _rel, text in backup_assets)
    backup_method_ok = bool(
        re.search(
            r"(?i)(\.backup\s*\(|sqlite3\s+.{0,120}\.backup|VACUUM\s+INTO|online[-\s]backup|backup API)",
            backup_text,
        )
    )
    checks.append(
        make_check(
            "backup_uses_online_sqlite_backup_and_integrity_check",
            backup_method_ok and bool(re.search(r"(?i)integrity_check", backup_text)),
            "SQLite online backup + PRAGMA integrity_check found"
            if backup_method_ok and re.search(r"(?i)integrity_check", backup_text)
            else "backup script must use SQLite online backup API/.backup and verify integrity_check",
        )
    )
    backup_configurable = bool(
        re.search(
            r"(?i)(SAHAYAK_DATA|DATA_ROOT|DATA_DIR|DB_PATH|BACKUP_DIR|getenv|os\.environ|argparse|sys\.argv|--db|--out|--backup)",
            backup_text,
        )
    )
    checks.append(
        make_check(
            "backup_paths_are_configurable_not_hardcoded_production",
            backup_configurable,
            "backup input/output paths configurable via args/env"
            if backup_configurable
            else "backup paths appear hardcoded",
        )
    )
    backup_covers_state = bool(
        re.search(
            r"(?i)(data_root|data_dir|state_dir|stateDirectory|tar\s|rsync|zip\s)", backup_text
        )
        or (
            re.search(r"(?i)(sahayak\.db|sqlite)", backup_text)
            and all(
                re.search(token, backup_text, re.IGNORECASE)
                for token in ("skills", "artifact|agent-tasks", "budget|ledger")
            )
        )
    )
    checks.append(
        make_check(
            "backup_covers_persistent_stores",
            backup_covers_state,
            "backup covers the persistent data root/stores"
            if backup_covers_state
            else "backup does not demonstrate coverage of DB + skills/artifacts/budget",
        )
    )

    rollback_text = "\n".join(text for _rel, text in rollback_assets)
    rollback_active = "\n".join(raw for _n, raw in _active_lines(rollback_text))
    disposable_ok = bool(
        re.search(
            r"(?i)(mktemp|tempfile|TemporaryDirectory|TempDir|disposable|rehearsal|--to\b|--target\b|--restore-to)",
            rollback_text,
        )
    )
    destructive_patterns = [
        r"rm\s+-rf\s+/(?:\s|$)",
        r"rm\s+-rf\s+\$?\{?(?:DATA|STATE|DB)_?[A-Z_]*\}?",
        r"Remove-Item\s+-Recurse\s+-Force\s+/(?:\s|$)",
        r"pg_restore\s+--clean",
        r">\s*/?(?:var/lib/sahayak|data)/sahayak\.db",
        r"(?:cp|mv)\s+\S+\s+/?(?:var/lib/sahayak|data)/sahayak\.db",
        r"shutil\.copy(?:file|2)?\s*\([^\n]*/?(?:var/lib/sahayak|data)/sahayak\.db",
    ]
    destructive = [
        pat
        for pat in destructive_patterns
        if re.search(pat, rollback_active, re.IGNORECASE | re.MULTILINE)
    ]
    fixed_live_restore = bool(
        re.search(
            r"(?i)(sqlite3|cp|mv|shutil\.copy(?:file|2)?).{0,200}(?:data|/var/lib/sahayak)/sahayak\.db",
            rollback_active,
        )
        and not disposable_ok
    )
    checks.append(
        make_check(
            "rollback_targets_disposable_copy_and_never_auto_destroys_live_state",
            disposable_ok and not destructive and not fixed_live_restore,
            (
                f"destructive patterns={destructive}; disposable={disposable_ok}"
                if destructive or not disposable_ok or fixed_live_restore
                else "rehearsal uses a disposable target; no destructive live-restore pattern"
            ),
        )
    )
    checks.append(
        make_check(
            "rollback_rehearsal_verifies_integrity",
            bool(re.search(r"(?i)integrity_check", rollback_text)),
            "integrity_check found in rollback/rehearsal script"
            if re.search(r"(?i)integrity_check", rollback_text)
            else "rollback/rehearsal script does not verify integrity_check",
        )
    )

    rehearsal = run_disposable_backup_rehearsal(ctx.probe)
    checks.append(
        make_check(
            "disposable_backup_integrity_and_restore_rehearsal",
            bool(rehearsal.get("ok")),
            (
                f"backup_integrity={rehearsal.get('backup_integrity')} restored_integrity={rehearsal.get('restored_integrity')} "
                f"canary={rehearsal.get('restored_canary')}"
                if rehearsal.get("ok")
                else str(rehearsal.get("error") or "rehearsal failed")
            ),
        )
    )

    return make_result(
        "backup_rollback_rehearsal",
        "Backup and disposable rollback rehearsal (SQLite online backup + integrity + restore)",
        "static+dynamic",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 7. rootless Hermes worker / internal network / no key / no fallback
# ---------------------------------------------------------------------------


def _extract_yaml_service_blocks(text: str) -> dict[str, str]:
    """Very small indentation-based compose service extractor (no YAML dep)."""
    blocks: dict[str, list[str]] = {}
    in_services = False
    current: str | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_services = stripped == "services:"
            current = None
            continue
        if not in_services:
            continue
        if indent == 2 and stripped.endswith(":"):
            current = stripped[:-1].strip().strip("\"'")
            blocks[current] = []
            continue
        if current is not None and indent >= 4:
            blocks[current].append(raw)
    return {name: "\n".join(lines) for name, lines in blocks.items()}


def _yaml_networks_info(text: str) -> tuple[set[str], set[str]]:
    internal: set[str] = set()
    names: set[str] = set()
    in_networks = False
    current: str | None = None
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if indent == 0:
            in_networks = stripped == "networks:"
            current = None
            continue
        if not in_networks:
            continue
        if indent == 2 and stripped.endswith(":"):
            current = stripped[:-1].strip().strip("\"'")
            names.add(current)
            continue
        if current and re.match(r"internal\s*:\s*true\b", stripped, re.IGNORECASE):
            internal.add(current)
    return names, internal


def _worker_network_checks(text: str) -> dict[str, Any]:
    blocks = _extract_yaml_service_blocks(text)
    worker_blocks = {
        name: block for name, block in blocks.items() if re.search(r"(?i)(worker|hermes)", name)
    }
    all_networks, internal_networks = _yaml_networks_info(text)
    has_internal_decl = bool(internal_networks) or bool(
        re.search(r"(?i)(--internal\b|network_mode\s*:\s*[\"']?none|NetworkMode.*none)", text)
    )
    published_ports = False
    host_or_default = False
    privileged = False
    worker_net_names: set[str] = set()
    for _name, block in worker_blocks.items():
        if re.search(r"(?m)^\s*network_mode\s*:\s*[\"']?(host|bridge|default)[\"']?", block):
            host_or_default = True
        if re.search(r"(?m)^\s*ports\s*:\s*$", block):
            published_ports = True
        if re.search(r"(?i)privileged\s*:\s*true", block):
            privileged = True
        if re.search(r"docker\.sock", block):
            privileged = True
        networks_match = re.search(r"(?ms)^\s*networks\s*:\s*\n((?:\s+-[^\n]*\n?)+)", block)
        if networks_match:
            for item in networks_match.group(1).splitlines():
                value = item.strip().lstrip("-").strip().strip("\"'")
                if value and "=" not in value:
                    worker_net_names.add(value)
        else:
            # A worker service with no explicit networks uses the default network.
            if re.search(r"(?m)^\s*image\s*:", block):
                host_or_default = True
    if worker_blocks and not worker_net_names:
        host_or_default = True
    if any(name in {"default", "host", "bridge"} for name in worker_net_names):
        host_or_default = True
    if worker_net_names and internal_networks and not (worker_net_names & internal_networks):
        host_or_default = True
    if re.search(r"(?i)--network[= ](host|default|bridge)\b", text):
        host_or_default = True
    if re.search(r"(?i)docker\s+run[^\n]*--privileged", text):
        privileged = True
    return {
        "worker_blocks": list(worker_blocks),
        "internal_decl": has_internal_decl,
        "internal_networks": sorted(internal_networks),
        "worker_networks": sorted(worker_net_names),
        "published_ports": published_ports,
        "host_or_default": host_or_default,
        "privileged": privileged,
        "all_networks": sorted(all_networks),
    }


def _provider_fallback_findings(plugin_texts: list[tuple[str, str]]) -> list[str]:
    findings: list[str] = []
    for rel, text in plugin_texts:
        for pattern in (
            r"fallback_models\s*=\s*\(([^)]*)\)",
            r"fallback_models\s*[:=]\s*\[([^\]]*)\]",
        ):
            for match in re.finditer(pattern, text, re.DOTALL):
                body = match.group(1).strip()
                if body and re.search(r"[\"'][^\"']+[\"']", body):
                    findings.append(f"{rel}: non-empty fallback_models")
        if re.search(
            r"(?i)\bfallback_providers?\s*[:=]\s*(?!\(\)|\[\]|\"\"|''|none\b|null\b)", text
        ):
            findings.append(f"{rel}: fallback provider configured")
        for number, raw in _active_lines(text):
            if re.search(r"(?i)fallback_(?:models|provider)", raw):
                if not re.search(
                    r"(?i)fallback_(?:models|provider)\s*[:=]\s*[\(\[\{\"']?\s*[\)\]\}\"']?",
                    raw.strip(),
                ):
                    findings.append(f"{rel}:{number} active fallback directive")
    return sorted(set(findings))


def gate_hermes_worker(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    all_deploy = ctx.all_deploy_texts(include_base=True)
    cloud_pairs = ctx.cloud_deploy_texts()

    dockerfiles: list[tuple[str, str]] = []
    for item in ctx.index.files:
        if (
            is_harness_owned(item.rel)
            or item.rel.startswith(DEV_PREFIXES)
            or is_sensitive_path(item.rel)
        ):
            continue
        if item.name.startswith("Dockerfile") or item.suffix.lower() == ".dockerfile":
            try:
                text = ctx.index.read_text(item)
            except (OSError, ValueError):
                continue
            if re.search(r"(?i)(hermes-worker|USER\s+10001|hermes)", text):
                dockerfiles.append((item.rel, text))

    # JSON identity manifests (checkpoint files).
    manifests: list[tuple[str, dict[str, Any]]] = []
    for item in ctx.index.files:
        if is_harness_owned(item.rel) or is_sensitive_path(item.rel):
            continue
        if not item.rel.startswith("deploy/") or item.suffix.lower() != ".json":
            continue
        data, error = load_json_safely(item.path)
        if error or not isinstance(data, dict):
            continue
        if any(key in data for key in ("worker_image", "worker_image_id", "hermes")) or any(
            "worker_image" in str(key) for key in data
        ):
            manifests.append((item.rel, data))
    for rel, _data in manifests:
        evidence.append(rel)

    worker_image_refs: list[str] = []
    for _rel, text in all_deploy:
        for match in re.finditer(
            r"(?i)(hermes-worker[:\w.-]*@?sha256:[0-9a-f]{64}|hermes-worker[:\w.-]*)", text
        ):
            worker_image_refs.append(match.group(1))
    image_defined = bool(dockerfiles or worker_image_refs)
    checks.append(
        make_check(
            "worker_image_definition_present",
            image_defined,
            _rel_list([rel for rel, _t in dockerfiles] + sorted(set(worker_image_refs))[:4])
            if image_defined
            else "no Hermes worker Dockerfile or image reference found",
        )
    )

    identity_sha_ok = False
    identity_matches_from = False
    nonroot_manifest_ok = True
    identity_notes: list[str] = []
    for rel, data in manifests:
        raw = json.dumps(data, ensure_ascii=False)
        raw_hermes = data.get("hermes")
        hermes: dict[str, Any] = raw_hermes if isinstance(raw_hermes, dict) else {}
        worker_image_id = str(
            data.get("worker_image_id")
            or data.get("worker_image_digest")
            or hermes.get("worker_image_id")
            or hermes.get("worker_image_digest")
            or ""
        )
        base_image = str(
            data.get("base_image") or hermes.get("base_image") or data.get("base_image_ref") or ""
        )
        base_image_id = str(
            data.get("base_image_id")
            or hermes.get("base_image_id")
            or data.get("base_image_digest")
            or ""
        )
        container_user = str(
            data.get("container_user") or hermes.get("container_user") or data.get("user") or ""
        )
        has_worker_image = bool(hermes.get("worker_image") or data.get("worker_image"))
        if has_worker_image and SHA256_RE.search(worker_image_id):
            identity_sha_ok = True
            identity_notes.append(f"{rel}: worker_image_id pinned")
        if SHA256_RE.search(base_image):
            identity_sha_ok = True
        if base_image and base_image_id and SHA256_RE.search(base_image_id):
            identity_sha_ok = True
        if base_image:
            for _frel, ftext in dockerfiles:
                for from_match in re.finditer(r"(?im)^\s*FROM\s+(\S+)", ftext):
                    source = from_match.group(1).strip()
                    if (
                        source == base_image
                        or source.split("@")[0] == base_image
                        or ("@sha256:" in source and SHA256_RE.search(source))
                    ):
                        identity_matches_from = True
                        identity_notes.append(
                            f"{rel}: base_image={base_image} matches Dockerfile FROM"
                        )
        if container_user:
            if container_user.strip().lower() in {"root", "0", "0:0"} or container_user.startswith(
                "0:"
            ):
                nonroot_manifest_ok = False
                identity_notes.append(f"{rel}: container_user={container_user} is root")
            else:
                identity_notes.append(f"{rel}: container_user={container_user}")
        _ = raw

    if not manifests:
        for _frel, ftext in dockerfiles:
            if re.search(r"(?im)^\s*FROM\s+\S+@sha256:[0-9a-f]{64}", ftext):
                identity_sha_ok = True
                identity_matches_from = True
                identity_notes.append("Dockerfile FROM pinned by digest")
    checks.append(
        make_check(
            "worker_image_identity_pinned",
            identity_sha_ok,
            "; ".join(identity_notes[:5])
            if identity_sha_ok
            else "no sha256 worker/base image identity recorded in release metadata or Dockerfile",
        )
    )
    checks.append(
        make_check(
            "worker_image_identity_matches_dockerfile_from",
            identity_matches_from or (not dockerfiles and identity_sha_ok),
            "declared base image matches worker Dockerfile FROM"
            if identity_matches_from or not dockerfiles
            else "worker image metadata does not match Dockerfile FROM reference",
        )
    )

    final_user = ""
    for rel, text in dockerfiles:
        users = [m.group(1).strip() for m in re.finditer(r"(?im)^\s*USER\s+(\S+)", text)]
        if users:
            final_user = users[-1]
            evidence.append(rel)
    nonroot_image = (
        bool(final_user)
        and final_user.lower() not in {"root", "0", "0:0"}
        and not final_user.startswith("0:")
    )
    checks.append(
        make_check(
            "worker_image_ends_non_root",
            nonroot_image and nonroot_manifest_ok,
            f"Dockerfile final USER={final_user or '<missing>'}"
            if nonroot_image and nonroot_manifest_ok
            else f"final USER={final_user or '<missing>'} or manifest user is root",
        )
    )

    # No privileged / docker socket in worker deployment blocks.
    privileged_findings: list[str] = []
    for rel, text in cloud_pairs:
        if Path(rel).suffix.lower() not in {".yml", ".yaml"}:
            continue
        for name, block in _extract_yaml_service_blocks(text).items():
            if re.search(r"(?i)(worker|hermes)", name):
                if re.search(r"(?i)privileged\s*:\s*true", block):
                    privileged_findings.append(f"{rel}:{name} privileged")
                if "docker.sock" in block:
                    privileged_findings.append(f"{rel}:{name} mounts docker.sock")
    checks.append(
        make_check(
            "worker_has_no_privileged_or_docker_socket",
            not privileged_findings,
            _rel_list(privileged_findings)
            if privileged_findings
            else "no privileged/docker.sock worker config",
        )
    )

    # Internal-only network config.
    network_notes: list[str] = []
    network_ok = False
    network_failures: list[str] = []
    network_sources: list[str] = []
    for rel, text in cloud_pairs:
        suffix = Path(rel).suffix.lower()
        if suffix in {".yml", ".yaml"} and re.search(r"(?i)(worker|hermes)", text):
            info = _worker_network_checks(text)
            if info["worker_blocks"] or "networks:" in text:
                if (
                    info["internal_decl"]
                    and not info["host_or_default"]
                    and not info["published_ports"]
                    and not info["privileged"]
                ):
                    network_ok = True
                    network_sources.append(rel)
                    network_notes.append(
                        f"{rel}: worker={info['worker_blocks']} networks={info['worker_networks']} internal={info['internal_networks']}"
                    )
                else:
                    network_failures.append(rel)
                    network_notes.append(
                        f"{rel}: internal_decl={info['internal_decl']} worker_net={info['worker_networks']} host/default={info['host_or_default']} ports={info['published_ports']} privileged={info['privileged']}"
                    )
        elif suffix in {".sh", ".ps1", ".py"}:
            if re.search(r"(?i)hermes.*worker|worker.*hermes", text) and re.search(
                r"(?i)docker\s+(?:run|create)|compose", text
            ):
                if (
                    re.search(r"--internal\b", text)
                    and re.search(r"(?i)--network\s+\S+", text)
                    and not re.search(
                        r"(?i)--network[= ](?:host|bridge|default)\b|--publish\b|(?:^|\s)-p\s+\d+",
                        text,
                    )
                ):
                    network_ok = True
                    network_sources.append(rel)
                    network_notes.append(f"{rel}: docker --internal network")
    checks.append(
        make_check(
            "worker_network_internal_only_no_published_ports",
            network_ok and not network_failures,
            (
                f"unsafe worker definitions: {_rel_list(network_failures)}; "
                + "; ".join(network_notes[:4])
                if network_failures
                else "; ".join(network_notes[:4])
            )
            if network_notes
            else "no internal-only worker network configuration found in Phase 6 deployment files",
        )
    )
    evidence.extend(network_sources)

    # No upstream provider key in worker image/config.
    worker_scoped: list[tuple[str, str]] = list([(rel, text) for rel, text in dockerfiles])
    for rel, text in all_deploy:
        if Path(rel).suffix.lower() in {".yml", ".yaml"}:
            for name, block in _extract_yaml_service_blocks(text).items():
                if re.search(r"(?i)(worker|hermes)", name):
                    worker_scoped.append((f"{rel}#{name}", block))
        if Path(rel).suffix.lower() in UNIT_SUFFIXES and re.search(r"(?i)(hermes|worker)", text):
            worker_scoped.append((rel, text))
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or is_sensitive_path(rel) or item.rel.startswith(DEV_PREFIXES):
            continue
        if (
            (
                rel.startswith("deploy/hermes")
                or "plugin" in rel.lower()
                or "model-provider" in rel.lower()
            )
            and item.suffix.lower() in {".py", ".yaml", ".yml"}
            and "compose" not in rel.lower()
        ) and item.rel.startswith("deploy/"):
            try:
                worker_scoped.append((rel, ctx.index.read_text(item)))
            except (OSError, ValueError):
                pass
    for rel, text in all_deploy:
        if "run_acceptance.py" in rel and "phase05-acceptance" in rel:
            worker_scoped.append((rel, text))
    provider_key_re = re.compile(
        r"(?i)\b(TOKEN_HARBOR_API_KEY|OPENAI_API_KEY|GEMINI_API_KEY|OPENROUTER_API_KEY|ANTHROPIC_API_KEY|LLM_CLOUD_API_KEY|GOOGLE_API_KEY|AWS_ACCESS_KEY_ID|R2_ACCESS_KEY_ID|R2_SECRET_ACCESS_KEY)\b"
    )
    key_findings: list[str] = []
    for rel, text in worker_scoped:
        for number, raw in _active_lines(text):
            if provider_key_re.search(raw):
                key_findings.append(f"{rel}:{number} provider-key token")
    checks.append(
        make_check(
            "no_upstream_provider_key_in_worker_scope",
            not key_findings,
            _rel_list(sorted(set(key_findings)))
            if key_findings
            else "worker image/config/runner contains no upstream provider key",
        )
    )

    # Requires scoped bridge token only.
    plugin_texts = [
        (rel, text)
        for rel, text in all_deploy
        if "plugin" in rel.lower() or "model-providers" in rel.lower()
    ]
    bridge_token_ok = True
    plugin_combined = "\n".join(text for _rel, text in plugin_texts)
    if plugin_texts:
        bridge_token_ok = bool(
            re.search(r"SAHAYAK_BRIDGE_TOKEN", plugin_combined)
        ) and not re.search(
            r"env_vars\s*=\s*\([^)]*(?:OPENAI|GEMINI|TOKEN_HARBOR|OPENROUTER|AWS|R2)",
            plugin_combined,
        )
    checks.append(
        make_check(
            "worker_uses_scoped_bridge_token_only",
            bridge_token_ok,
            "plugin env_vars scoped to SAHAYAK_BRIDGE_TOKEN"
            if bridge_token_ok
            else "Hermes plugin does not declare only SAHAYAK_BRIDGE_TOKEN",
        )
    )

    # No provider fallback.
    fallback_findings = _provider_fallback_findings(plugin_texts)
    for rel, text in cloud_pairs:
        for number, raw in _active_lines(text):
            if re.search(r"(?i)fallback_(models|providers?)", raw):
                fallback_findings.append(f"{rel}:{number} fallback directive")
            if re.search(r"--provider\s+(\S+)", raw):
                provider = re.search(r"--provider\s+(\S+)", raw)
                if provider and "sahayak-bridge" not in provider.group(1):
                    fallback_findings.append(f"{rel}:{number} non-sahayak provider")
            if re.search(r"(?i)\bHERMES_PROVIDER\s*[:=]\s*[\"']?(?!sahayak-bridge)", raw):
                fallback_findings.append(f"{rel}:{number} HERMES_PROVIDER override")
    for rel, text in worker_scoped:
        for match in re.finditer(r"--provider\s+(\S+)", text):
            if "sahayak-bridge" not in match.group(1):
                fallback_findings.append(f"{rel}: non-sahayak --provider {match.group(1)}")
    checks.append(
        make_check(
            "no_provider_or_model_fallback_in_hermes_worker",
            not fallback_findings,
            _rel_list(sorted(set(fallback_findings)))
            if fallback_findings
            else "only sahayak-bridge provider; no fallback chain",
        )
    )

    # Upstream URL references in worker scope.
    upstream_urls = re.compile(
        r"(?i)(api\.openai\.com|generativelanguage\.googleapis\.com|openrouter\.ai|tokenharbor\.ai|api\.anthropic\.com)"
    )
    upstream_findings: list[str] = []
    for rel, text in worker_scoped:
        for number, raw in _active_lines(text):
            if upstream_urls.search(raw):
                upstream_findings.append(f"{rel}:{number}")
    checks.append(
        make_check(
            "worker_bridge_endpoint_is_not_upstream_provider",
            not upstream_findings,
            _rel_list(sorted(set(upstream_findings)))
            if upstream_findings
            else "no upstream provider URLs in worker scope",
        )
    )

    return make_result(
        "hermes_worker_isolation",
        "Rootless Hermes worker image identity, non-root, internal-only network, no upstream key/provider fallback",
        "static",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 8. optional R2 disabled by default
# ---------------------------------------------------------------------------


def _r2_candidates(ctx: GateContext) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES) or is_sensitive_path(rel):
            continue
        if not _is_text_candidate(item):
            continue
        low_rel = rel.lower()
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        low_text = text.lower()
        if (
            "r2" in low_rel
            or "r2_enabled" in low_text
            or "cloudflare r2" in low_text
            or "r2_" in low_text
            or "cloudflare_r2" in low_text
            or "r2artifact" in low_text
            or "r2configuration" in low_text
            or re.search(r"(?i)\br2\b", text)
        ):
            # Ignore evaluation prose/docs and our own harness.
            if rel.startswith("docs/"):
                continue
            if item.suffix.lower() in {".md", ".rst"} and not rel.startswith("deploy/"):
                continue
            pairs.append((rel, text))
    return pairs


def _python_module_name(rel: str) -> str | None:
    path = Path(rel)
    if path.suffix != ".py":
        return None
    parts = list(path.with_suffix("").parts)
    if not parts or any(not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", part) for part in parts):
        return None
    if parts[-1] == "__init__":
        parts = parts[:-1]
    return ".".join(parts) if parts else None


def gate_r2_optional(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    candidates = _r2_candidates(ctx)
    config_candidates = [
        (rel, text)
        for rel, text in candidates
        if rel.endswith((".py", ".example", ".env", ".yml", ".yaml", ".toml", ".conf", ".ini"))
        or ".env" in rel.lower()
    ]
    impl_py = [
        (rel, text)
        for rel, text in candidates
        if rel.endswith(".py")
        and re.search(
            r"(?i)(R2ArtifactStore|TaskArtifactArchive|create_boto3_transport|"
            r"boto3\.client\s*\(|session\.client\s*\(|httpx\.(?:Client|AsyncClient)|"
            r"requests\.(?:get|post|put)|urllib\.request\.urlopen|"
            r"\.(?:put|get|head)_object\s*\(|upload_file\s*\()",
            text,
        )
    ]
    evidence.extend(rel for rel, _t in candidates)
    checks.append(
        make_check(
            "r2_optional_integration_asset_present",
            bool(impl_py),
            (
                f"implementation/integration: {_rel_list([rel for rel, _t in impl_py])}"
                if impl_py
                else "no optional R2 implementation found (configuration/docs alone are insufficient)"
            ),
        )
    )
    checks.append(
        make_check(
            "r2_implementation_module_present",
            bool(impl_py),
            _rel_list([rel for rel, _t in impl_py])
            if impl_py
            else "no Python R2 client/backup implementation found",
        )
    )

    explicit_disabled: list[str] = []
    explicit_enabled: list[str] = []
    for rel, text in config_candidates:
        for number, raw in _active_lines(text):
            match = re.search(r"(?i)\b(?:SAHAYAK_)?R2_ENABLED\b\s*[:=]\s*[\"']?([A-Za-z0-9]+)", raw)
            if match:
                value = match.group(1).lower()
                loc = f"{rel}:{number}"
                if value in {"false", "0", "no", "off", "disabled"}:
                    explicit_disabled.append(loc)
                elif value in {"true", "1", "yes", "on", "enabled"}:
                    explicit_enabled.append(loc)
            # Python Settings default: r2_enabled: bool = False / Field(default=False, ...)
            if rel.endswith(".py"):
                py_match = re.search(
                    r"r2_enabled\s*:\s*bool\s*=\s*(?:Field\(\s*)?(?:default\s*=\s*)?(True|False)",
                    raw,
                    re.IGNORECASE,
                )
                if py_match:
                    loc = f"{rel}:{number}"
                    if py_match.group(1).lower() == "false":
                        explicit_disabled.append(loc)
                    else:
                        explicit_enabled.append(loc)
                field_true = re.search(
                    r"r2_enabled\s*:\s*bool\s*=\s*Field\([^\n]*default\s*=\s*True",
                    raw,
                    re.IGNORECASE,
                )
                if field_true:
                    explicit_enabled.append(f"{rel}:{number}")
            if re.search(r"(?i)r2", rel) and re.search(
                r"(?i)^\s*enabled\s*[:=]\s*(true|false)\b", raw
            ):
                loc = f"{rel}:{number}"
                if re.search(r"(?i)enabled\s*[:=]\s*false", raw):
                    explicit_disabled.append(loc)
                elif re.search(r"(?i)enabled\s*[:=]\s*true", raw):
                    explicit_enabled.append(loc)
    # Deployment config must not turn R2 on.
    for rel, text in ctx.cloud_deploy_texts():
        for number, raw in _active_lines(text):
            if re.search(r"(?i)\b(?:SAHAYAK_)?R2_ENABLED\b\s*[:=]\s*[\"']?(true|1|yes|on)\b", raw):
                explicit_enabled.append(f"{rel}:{number}")
    checks.append(
        make_check(
            "r2_disabled_by_default_and_not_enabled_by_deployment",
            bool(explicit_disabled) and not explicit_enabled,
            (
                f"disabled declarations: {_rel_list(sorted(set(explicit_disabled)))}; "
                f"enabled declarations: {_rel_list(sorted(set(explicit_enabled)))}"
                if explicit_enabled or not explicit_disabled
                else f"disabled by default ({_rel_list(sorted(set(explicit_disabled)))})"
            ),
        )
    )

    guard_ok = False
    guard_findings: list[str] = []
    for rel, text in impl_py:
        # Config parsing, internal store wrappers, and documentation are not
        # network clients. Check guards where an actual SDK/socket is created.
        if not re.search(
            r"(?i)(boto3\.(?:client|session\.Session)|\bsession\.client\s*\(|"
            r"httpx\.(?:Client|AsyncClient)|requests\.(?:get|post|put)|"
            r"urllib\.request\.urlopen|socket\.socket\s*\()",
            text,
        ):
            continue
        has_guard = bool(
            re.search(
                r"(?i)(if\s+not\s+(?:(?:self|settings|config)\.)?(?:r2_)?enabled|"
                r"if\s+(?:(?:self|settings|config)\.)?(?:r2_)?enabled|"
                r"if\s+.*r2_enabled|if\s+not\s+.*r2_enabled)",
                text,
            )
        )
        top_level_network: list[str] = []
        try:
            tree = ast.parse(text)
        except SyntaxError:
            tree = None
        if tree is not None:
            for node in tree.body:
                if isinstance(
                    node,
                    (
                        ast.Import,
                        ast.ImportFrom,
                        ast.FunctionDef,
                        ast.AsyncFunctionDef,
                        ast.ClassDef,
                        ast.Assign,
                        ast.AnnAssign,
                        ast.Expr,
                    ),
                ):
                    segment = ast.get_source_segment(text, node) or ""
                    if isinstance(node, ast.Expr) and isinstance(
                        getattr(node, "value", None), ast.Constant
                    ):
                        continue
                    if re.search(
                        r"^\s*(?:.*=\s*)?(?:boto3\.client|httpx\.(?:Client|AsyncClient)|requests\.(?:get|post|put)|urllib\.request|socket\.socket)\b",
                        segment,
                        re.MULTILINE,
                    ) and not isinstance(
                        node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)
                    ):
                        top_level_network.append(f"{rel}: top-level network call")
        if has_guard and not top_level_network:
            guard_ok = True
        else:
            guard_findings.append(
                f"{rel}: guard={has_guard} top_level_network={bool(top_level_network)}"
            )
    checks.append(
        make_check(
            "r2_network_operations_guarded_when_disabled",
            guard_ok and not guard_findings,
            "network operations behind an enabled/R2_ENABLED guard"
            if guard_ok and not guard_findings
            else (
                _rel_list(guard_findings)
                if guard_findings
                else "no guarded R2 network implementation"
            ),
        )
    )

    modules = sorted({name for rel, _t in impl_py if (name := _python_module_name(rel))})
    files = [rel for rel, _t in impl_py]
    r2_probe = (
        run_r2_probe(ctx.probe, modules, files)
        if impl_py
        else {"ok": False, "error": "no R2 module to probe"}
    )
    checks.append(
        make_check(
            "r2_disabled_import_and_settings_make_no_network_call",
            bool(r2_probe.get("ok")),
            (
                f"settings={r2_probe.get('r2_settings')} imported={r2_probe.get('imported')} network_attempts={r2_probe.get('network_attempts')}"
                if r2_probe.get("ok")
                else str(r2_probe.get("error") or r2_probe.get("stderr") or "probe failed")
            ),
        )
    )

    return make_result(
        "r2_optional",
        "Optional Cloudflare R2 disabled by default with no network when disabled",
        "static+dynamic",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 9. scheduler durability
# ---------------------------------------------------------------------------


def gate_scheduler_durability(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    scheduler_files: list[tuple[str, str]] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES) or is_sensitive_path(rel):
            continue
        if not rel.endswith(".py"):
            continue
        if rel.startswith("core/scheduler/") or "scheduler" in Path(rel).name.lower():
            try:
                scheduler_files.append((rel, ctx.index.read_text(item)))
            except (OSError, ValueError):
                continue
    evidence.extend(rel for rel, _t in scheduler_files)
    # The durable engine under core/scheduler/ is the implementation of record;
    # apps/scheduler_lite.py is wiring/CLI and must not mask a stub engine.
    core_scheduler_files = [
        (rel, text)
        for rel, text in scheduler_files
        if rel.startswith("core/scheduler/") and Path(rel).name != "__init__.py"
    ]
    implementation_files = core_scheduler_files or scheduler_files
    combined = "\n".join(text for _rel, text in implementation_files)

    non_stub = False
    code_nodes = 0
    for _rel, text in implementation_files:
        try:
            tree = ast.parse(text)
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                code_nodes += 1
    if code_nodes > 0:
        non_stub = True
    checks.append(
        make_check(
            "scheduler_implementation_exists_not_stub",
            non_stub,
            f"{code_nodes} callable/class definition(s) in {_rel_list([rel for rel, _t in implementation_files])}"
            if non_stub
            else f"scheduler module(s) only contain docstrings/imports: {_rel_list([rel for rel, _t in implementation_files]) or 'none found'}",
        )
    )

    db_tokens = re.search(
        r"(?i)(Session|session_factory|session\.|select\(|insert\(|update\(|delete\(|\.commit\(|\.add\(|\.execute\(|sqlite|sqlite3|CREATE TABLE)",
        combined,
    )
    table_tokens = re.search(
        r"(?i)(Schedule\b|schedules\b|scheduled_jobs\b|scheduler_jobs\b|CREATE TABLE)",
        combined,
    )
    in_memory_only = (
        bool(re.search(r"(?i)(self\.\w+\s*=\s*(\{\}|\[\]|dict\(\)|list\(\)|deque\())", combined))
        and not db_tokens
    )
    checks.append(
        make_check(
            "scheduled_state_uses_durable_database_not_memory_only",
            bool(db_tokens and table_tokens) and not in_memory_only,
            "SQLAlchemy/DB persistence against a schedules table/model found"
            if db_tokens and table_tokens and not in_memory_only
            else "scheduler has no durable DB persistence (in-memory/dict-only or missing table usage)",
        )
    )

    recovery_tokens = [
        token
        for token in (
            "next_run_at",
            "next_run",
            "run_at",
            "due_at",
            "last_run_at",
            "last_run",
            "claimed_at",
            "locked_until",
            "lease",
            "cooldown",
            "dedupe",
        )
        if re.search(token, combined, re.IGNORECASE)
    ]
    checks.append(
        make_check(
            "scheduler_has_persistent_due_time_and_recovery_fields",
            len(recovery_tokens) >= 2,
            f"fields: {', '.join(recovery_tokens)}"
            if len(recovery_tokens) >= 2
            else "missing durable next-run/last-run/claim fields in scheduler implementation",
        )
    )

    wiring_sources: list[str] = []
    for rel in ("apps/run_lite.py", "apps/worker/handlers.py", "apps/worker/main.py"):
        text = ctx.text(rel)
        if text and re.search(
            r"(?i)(core\.scheduler|scheduler_loop|SchedulerEngine|scheduler_tick|run_due|scheduler\.main)",
            text,
        ):
            wiring_sources.append(rel)
    for rel, text in ctx.cloud_deploy_texts():
        combined_active = "\n".join(raw for _n, raw in _active_lines(text))
        if re.search(
            r"(?i)(core\.scheduler|scheduler\.(?:py|main)|sahayak-scheduler|scheduler_loop|run_due)",
            combined_active,
        ):
            wiring_sources.append(rel)
    checks.append(
        make_check(
            "scheduler_wired_into_runtime_or_deployment_timer",
            bool(wiring_sources),
            f"wiring: {_rel_list(wiring_sources)}"
            if wiring_sources
            else "no runtime or deployment unit invokes the scheduler implementation",
        )
    )

    probe = ctx.probe.probe("persistence_probe", PERSISTENCE_PROBE, timeout=120.0)
    roundtrip = probe.get("roundtrip") if isinstance(probe, dict) else None
    schedule_rt = bool(
        isinstance(roundtrip, dict)
        and roundtrip.get("found_after_reopen")
        and roundtrip.get("integrity") == "ok"
    )
    checks.append(
        make_check(
            "schedules_table_survives_db_reopen",
            schedule_rt,
            "schedules row persisted across engine close/reopen"
            if schedule_rt
            else str(probe.get("error") if isinstance(probe, dict) else "persistence probe failed"),
        )
    )

    return make_result(
        "scheduler_durability",
        "Scheduler implementation is durable across restarts (DB-backed, wired, recoverable)",
        "static+dynamic",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 10. claim-based Telegram outbox
# ---------------------------------------------------------------------------


def gate_outbox_claim(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    text = ctx.text("core/gateway/outbox.py")
    claim_static = bool(
        re.search(r'Outbox\.status\s*==\s*["\']pending["\']', text)
        and re.search(r'["\']sending["\']', text)
        and re.search(r"rowcount\s*==\s*1", text)
        and "locked_until" in text
    )
    checks.append(
        make_check(
            "claim_based_pending_to_sending_update_with_rowcount_guard",
            claim_static,
            "conditional pending->sending UPDATE with rowcount==1 and locked_until lease"
            if claim_static
            else "core/gateway/outbox.py lacks conditional pending->sending claim/rowcount guard",
        )
    )
    checks.append(
        make_check(
            "expired_sending_claim_recovery_present",
            bool(re.search(r'status\s*==\s*["\']sending["\']', text) and "locked_until" in text),
            "expired sending rows return to pending via locked_until",
        )
    )
    probe = ctx.probe.probe("outbox_probe", OUTBOX_PROBE, timeout=120.0)
    checks.append(
        make_check(
            "concurrent_dispatch_sends_exactly_once_and_recovers_expired_claim",
            bool(probe.get("ok")),
            (
                f"concurrent sends={probe.get('total_sent_under_concurrency')} adapter={probe.get('adapter_send_count')} "
                f"recovered={probe.get('recovered_sent')}/{probe.get('recovered_status')}"
                if probe.get("ok")
                else str(probe.get("error") or probe.get("stderr") or "probe failed")
            ),
        )
    )
    return make_result(
        "claim_based_outbox",
        "Claim-based Telegram outbox semantics (one sender wins; expired send lease recovers)",
        "static+dynamic",
        checks,
        evidence=["core/gateway/outbox.py"],
    )


# ---------------------------------------------------------------------------
# 11. rolling daily budget retained without renewal
# ---------------------------------------------------------------------------


def gate_rolling_budget(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []
    api_text = ctx.text("core/api_budget.py")
    rolling_static = bool(
        "rolling_window_seconds" in api_text
        and re.search(r"cutoff\s*=\s*now\s*-\s*self\.rolling_window_seconds|events", api_text)
    )
    checks.append(
        make_check(
            "rolling_window_budget_implementation_present",
            rolling_static,
            "RequestBudget rolling_window_seconds + event ageing present"
            if rolling_static
            else "core/api_budget.py lacks rolling-window ledger implementation",
        )
    )

    daily_config_files: list[str] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(("tests/", "docs/")) or is_sensitive_path(rel):
            continue
        if not _is_text_candidate(item):
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        if re.search(r"(?i)DAILY_WINDOW_SECONDS\s*=\s*86_?400", text) or re.search(
            r"(?i)rolling_window_seconds\s*=\s*(?:DAILY_WINDOW_SECONDS|86_?400)", text
        ):
            daily_config_files.append(rel)
    evidence.extend(daily_config_files[:5])
    checks.append(
        make_check(
            "daily_rolling_window_configured",
            bool(daily_config_files),
            f"24h rolling window config: {_rel_list(daily_config_files)}"
            if daily_config_files
            else "no 24h rolling daily budget configuration found in release",
        )
    )

    renewal_findings: list[str] = []
    scan_pairs = list(ctx.cloud_deploy_texts())
    start_bridge = ctx.text("deploy/start_bridge.ps1")
    if start_bridge:
        scan_pairs.append(("deploy/start_bridge.ps1", start_bridge))
    renewal_re = re.compile(
        r"(?i)(Remove-Item|rm\s|del\s|unlink|Set-Content|Out-File|truncate).*(daily_budget|llm_budget_state|sprint_budget|budget.*\.json)"
    )
    for rel, text in scan_pairs:
        if rel == "deploy/start_bridge.ps1":
            # Script comments document read-only behaviour; inspect active code lines only.
            active = "\n".join(raw for _n, raw in _active_lines(text))
        else:
            active = "\n".join(raw for _n, raw in _active_lines(text))
        for number, raw in enumerate(active.splitlines(), 1):
            if renewal_re.search(raw):
                renewal_findings.append(f"{rel}:{number}")
    checks.append(
        make_check(
            "no_automatic_ledger_renewal_or_deletion_in_deployment",
            not renewal_findings,
            _rel_list(renewal_findings)
            if renewal_findings
            else "deployment/launcher never deletes, truncates, mints, or renews the daily ledger",
        )
    )

    probe = ctx.probe.probe("budget_probe", BUDGET_PROBE, timeout=90.0)
    checks.append(
        make_check(
            "rolling_daily_budget_retained_across_instance_and_no_cap_renewal",
            bool(probe.get("ok")),
            (
                f"retained={probe.get('retained_used_requests')} blocked={probe.get('retained_blocks_second_request')} "
                f"cap_renewal_rejected={probe.get('cap_renewal_rejected')} window_roll={probe.get('requests_after_window_roll')}"
                if probe.get("ok")
                else str(probe.get("error") or probe.get("stderr") or "probe failed")
            ),
        )
    )
    return make_result(
        "rolling_daily_budget",
        "Rolling daily budget retained across restarts without renewal",
        "static+dynamic",
        checks,
        evidence=evidence,
    )


# ---------------------------------------------------------------------------
# 12. end-to-end temporary DB Telegram -> response/task-artifact
# ---------------------------------------------------------------------------


def gate_e2e(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    try:
        extra = prepare_e2e_fixtures(ctx.probe, python=ctx.python)
    except OSError as exc:
        return make_result(
            "e2e_telegram_fake_transports",
            "End-to-end temporary-DB Telegram response/task-artifact with fake transports only",
            "dynamic",
            [make_check("prepare_synthetic_fixtures", False, f"{type(exc).__name__}: {exc}")],
        )
    probe = ctx.probe.probe("e2e_probe", E2E_PROBE, env_extra=extra, timeout=180.0)
    checks.append(
        make_check(
            "e2e_probe_completed",
            bool(probe.get("ok")),
            "probe passed"
            if probe.get("ok")
            else str(probe.get("error") or probe.get("stderr") or "probe failed"),
        )
    )
    if isinstance(probe, dict) and probe.get("ok"):
        checks.extend(
            [
                make_check(
                    "temporary_db_under_work_dir",
                    bool(probe.get("db_under_workdir")),
                    str(probe.get("db_path")),
                ),
                make_check(
                    "normal_telegram_chat_reply_via_fake_transport",
                    bool(probe.get("normal_reply_has_42")),
                    "deterministic calculator reply delivered through fake Telegram transport",
                ),
                make_check(
                    "task_ack_and_summary_delivered_via_fake_transport",
                    bool(probe.get("ack_present") and probe.get("summary_present")),
                    f"text_requests={probe.get('text_requests')} ack={probe.get('ack_present')} summary={probe.get('summary_present')}",
                ),
                make_check(
                    "task_artifact_manifest_hash_and_document_delivered",
                    bool(
                        probe.get("artifact_present")
                        and probe.get("artifact_sha_ok")
                        and probe.get("artifact_delivered_via_fake_transport")
                    ),
                    f"documents={probe.get('document_requests')} sha_ok={probe.get('artifact_sha_ok')} delivered={probe.get('artifact_delivered_via_fake_transport')}",
                ),
                make_check(
                    "outbox_rows_all_sent",
                    bool(
                        probe.get("outbox_statuses")
                        and all(s == "sent" for s in probe.get("outbox_statuses", []))
                    ),
                    f"statuses={probe.get('outbox_statuses')}",
                ),
                make_check(
                    "only_fake_llm_and_fake_transports_no_real_network",
                    bool(
                        probe.get("fake_llm_mode") == "fake"
                        and probe.get("bridge_token_env_absent")
                        and not probe.get("network_attempts")
                    ),
                    f"llm_mode={probe.get('fake_llm_mode')} bridge_token_absent={probe.get('bridge_token_env_absent')} network_attempts={probe.get('network_attempts')}",
                ),
            ]
        )
    else:
        for name in (
            "temporary_db_under_work_dir",
            "normal_telegram_chat_reply_via_fake_transport",
            "task_ack_and_summary_delivered_via_fake_transport",
            "task_artifact_manifest_hash_and_document_delivered",
            "outbox_rows_all_sent",
            "only_fake_llm_and_fake_transports_no_real_network",
        ):
            checks.append(make_check(name, False, "not evaluated because probe failed"))
    return make_result(
        "e2e_telegram_fake_transports",
        "End-to-end temporary-DB Telegram response/task-artifact with fake transports only",
        "dynamic",
        checks,
        evidence=["apps/integration_demo.py", "apps/agent_tasks.py", "core/gateway/outbox.py"],
    )


# ---------------------------------------------------------------------------
# 13. cloud-native multi-provider acceptance helpers and gates
# ---------------------------------------------------------------------------


def _evidence_path_for(ctx: GateContext, gate_id: str) -> Path | None:
    if gate_id == "cloud_inference_real" and ctx.inference_evidence is not None:
        return ctx.inference_evidence
    if ctx.evidence_dir is not None:
        candidate = ctx.evidence_dir / EVIDENCE_FILES[gate_id]
        if candidate.exists():
            return candidate
    return None


def _finalize_evidence_gate(
    ctx: GateContext,
    *,
    gate_id: str,
    title: str,
    layer: str,
    local_checks: list[dict[str, Any]],
    untested_detail: str,
    evidence_refs: list[str] | None = None,
    evidence_check_name: str = "real_execution_evidence",
) -> dict[str, Any]:
    evidence_path = _evidence_path_for(ctx, gate_id)
    checks = list(local_checks)
    refs = list(evidence_refs or [])
    local_failed = any(check["status"] == "FAIL" for check in checks)
    if evidence_path is None:
        checks.append(
            {"name": evidence_check_name, "status": "UNTESTED", "detail": untested_detail}
        )
        if local_failed:
            return make_result(
                gate_id,
                title,
                layer,
                checks,
                evidence=refs,
                detail="local checks failed; cloud evidence not supplied",
            )
        return make_result(
            gate_id,
            title,
            layer,
            checks,
            evidence=refs,
            status_override="UNTESTED",
            detail=untested_detail,
        )
    validator = VALIDATORS[gate_id]
    evidence_checks = validator(evidence_path, head_commit=ctx.head_commit)
    checks.extend(evidence_checks)
    refs.append(str(evidence_path))
    evidence_failed = any(check["status"] == "FAIL" for check in evidence_checks)
    detail = (
        "cloud evidence failed validation"
        if evidence_failed
        else ("local checks failed" if local_failed else "validated external cloud evidence")
    )
    return make_result(gate_id, title, layer, checks, evidence=refs, detail=detail)


def _provider_independence_checks(ctx: GateContext) -> list[dict[str, Any]]:
    checks: list[dict[str, Any]] = []
    config_text = ctx.text("core/config.py")
    env_text = ctx.text(".env.example")
    router_text = ctx.text("core/models/llm_router.py")
    generic_fields = (
        "llm_cloud_base_url",
        "llm_cloud_api_key",
        "llm_model_cloud",
        "llm_allow_cloud",
    )
    config_ok = all(re.search(rf"\b{field}\b", config_text) for field in generic_fields) and bool(
        re.search(r"llm_allow_cloud\s*:\s*bool\s*=\s*False", config_text)
    )
    env_ok = all(
        token in env_text
        for token in (
            "LLM_CLOUD_BASE_URL=",
            "LLM_CLOUD_API_KEY=",
            "LLM_MODEL_CLOUD=",
            "LLM_ALLOW_CLOUD=false",
        )
    )
    router_ok = all(
        token in router_text
        for token in (
            "self.settings.llm_cloud_base_url",
            "self.settings.llm_cloud_api_key",
            "def _cloud_configured",
        )
    )
    checks.append(
        make_check(
            "provider_independent_cloud_settings_present",
            config_ok and env_ok and router_ok,
            f"config={config_ok} env_example={env_ok} router={router_ok}",
        )
    )

    model_bridge = ctx.text("core/model_bridge.py")
    hermes = ctx.text("apps/hermes_integration.py")
    cloud_deploy = ctx.cloud_deploy_texts()
    placeholder_lines: list[tuple[str, str]] = []
    for rel, text in cloud_deploy:
        for raw in text.splitlines():
            if raw.strip().startswith("#"):
                continue
            match = re.match(r"^\s*TOKEN_HARBOR_API_KEY\s*[:=]\s*(.*)$", raw)
            if match:
                placeholder_lines.append((rel, match.group(1).split("#", 1)[0].strip()))
    placeholders_ok = bool(placeholder_lines) and all(
        _placeholder_ok(value, "TOKEN_HARBOR_API_KEY") for _rel, value in placeholder_lines
    )
    token_harbor_ok = (
        "tokenharbor.ai" in model_bridge
        and "TOKEN_HARBOR_API_KEY" in model_bridge
        and "qwen3.7-flash" in model_bridge
        and "sahayak-qwen37-flash" in hermes
        and placeholders_ok
    )
    checks.append(
        make_check(
            "token_harbor_preferred_inference_route_configured",
            token_harbor_ok,
            f"bridge_route={'tokenharbor.ai' in model_bridge and 'TOKEN_HARBOR_API_KEY' in model_bridge} hermes_default={'sahayak-qwen37-flash' in hermes} key_templates_placeholder_only={placeholders_ok}",
        )
    )

    cloud_branch = re.search(
        r'if mode == "cloud":(.{0,400}?return "cloud")', router_text, re.DOTALL
    )
    cloud_branch_ok = bool(
        cloud_branch
        and "_cloud_configured" in cloud_branch.group(1)
        and "_local_available" not in cloud_branch.group(1)
    )
    auto_branch = re.search(r'if mode == "auto":(.{0,500}?return "cloud")', router_text, re.DOTALL)
    auto_branch_ok = bool(auto_branch and "_cloud_configured" in auto_branch.group(1))
    cloud_func_match = re.search(
        r"def _cloud_configured\(self\).*?(?=\n    (?:async )?def |\n    @|\Z)",
        router_text,
        re.DOTALL,
    )
    cloud_func = cloud_func_match.group(0) if cloud_func_match else ""
    cloud_func_ok = bool(
        cloud_func
        and "ollama" not in cloud_func.lower()
        and "llm_allow_cloud" in cloud_func
        and "llm_model_cloud" in cloud_func
    )
    checks.append(
        make_check(
            "cloud_inference_route_available_without_local_ollama",
            cloud_branch_ok and auto_branch_ok and cloud_func_ok,
            f"explicit_cloud_branch={cloud_branch_ok} auto_falls_back_to_cloud={auto_branch_ok} cloud_config_has_no_ollama_dependency={cloud_func_ok}",
        )
    )
    return checks


def _persistence_probe_result(ctx: GateContext) -> dict[str, Any]:
    cached = ctx.cache.get("persistence_probe")
    if isinstance(cached, dict):
        return cached
    result = ctx.probe.probe("persistence_probe", PERSISTENCE_PROBE, timeout=120.0)
    ctx.cache["persistence_probe"] = result
    return result


def _migration_rehearsal_result(ctx: GateContext) -> dict[str, Any]:
    cached = ctx.cache.get("migration_rehearsal")
    if isinstance(cached, dict):
        return cached
    result = run_migration_rehearsal(ctx)
    ctx.cache["migration_rehearsal"] = result
    return result


def _beacon_candidates(ctx: GateContext) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    for item in ctx.index.files:
        rel = item.rel
        if (
            is_harness_owned(rel)
            or rel.startswith(DEV_PREFIXES)
            or is_sensitive_path(rel)
            or not _is_text_candidate(item)
        ):
            continue
        if rel.startswith(("benchmarks/", "docs/")):
            continue
        name_low = item.name.lower()
        rel_low = rel.lower()
        if "beacon" not in name_low and "beacon" not in rel_low:
            try:
                text = ctx.index.read_text(item)
            except (OSError, ValueError):
                continue
            if not (
                re.search(
                    r"(?i)\bbeacon_(?:enabled|client|url|endpoint|api_key|token|config|settings?)\b",
                    text,
                )
                or re.search(
                    r"(?i)\b(?:BEACON_ENABLED|BEACON_API_KEY|BEACON_URL|BEACON_TOKEN)\b", text
                )
                or re.search(r"(?i)\bclass\s+\w*Beacon\w*\b", text)
                or re.search(r"(?im)^\s*(?:from|import)\s+beacon\b", text)
            ):
                continue
        else:
            try:
                text = ctx.index.read_text(item)
            except (OSError, ValueError):
                continue
        pairs.append((rel, text))
    return pairs


def _cloudflare_publish_candidates(ctx: GateContext) -> list[tuple[str, str]]:
    pairs: list[tuple[str, str]] = []
    text_suffixes = {
        ".py",
        ".md",
        ".yml",
        ".yaml",
        ".toml",
        ".json",
        ".mjs",
        ".js",
        ".sh",
        ".example",
    }
    for item in ctx.index.files:
        rel = item.rel
        if (
            is_harness_owned(rel)
            or rel.startswith(DEV_PREFIXES)
            or is_sensitive_path(rel)
            or rel.startswith(("benchmarks/", "docs/"))
        ):
            continue
        relevant_path = rel.startswith(("core/cloudflare/", "deploy/cloud/cloudflare/"))
        if not relevant_path and not (
            item.suffix.lower() in text_suffixes or ".env" in rel.lower()
        ):
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        if relevant_path or re.search(
            r"(?i)(SAHAYAK_CF_PUBLISH_|CloudflarePublishConfig|publish_public_site|cf_publish)",
            text,
        ):
            pairs.append((rel, text))
    return pairs


def _integration_disabled_default_state(
    ctx: GateContext,
    pairs: list[tuple[str, str]],
    *,
    env_var_regex: str,
    config_marker: str,
) -> tuple[list[str], list[str]]:
    disabled: list[str] = []
    enabled: list[str] = []
    template_suffixes = (
        ".example",
        ".sample",
        ".yml",
        ".yaml",
        ".toml",
        ".ini",
        ".conf",
        ".cfg",
        ".service",
        ".timer",
    )
    for rel, text in pairs:
        low_rel = rel.lower()
        is_template = ".env" in low_rel or low_rel.endswith(template_suffixes)
        marker = config_marker.lower()
        has_marker_class = bool(
            re.search(rf"(?i)\bclass\s+\w*{re.escape(marker)}\w*Config\b", text)
        )
        for number, raw in _active_lines(text):
            if is_template:
                match = re.search(env_var_regex, raw, re.IGNORECASE)
                if match:
                    value = match.group(1).lower()
                    loc = f"{rel}:{number}"
                    if value in {"false", "0", "no", "off", "disabled"}:
                        disabled.append(loc)
                    elif value in {"true", "1", "yes", "on", "enabled"}:
                        enabled.append(loc)
            if rel.endswith(".py"):
                py_match = re.search(
                    rf"\b\w*{re.escape(marker)}_enabled\s*:\s*bool\s*=\s*(?:Field\(\s*)?(?:default\s*=\s*)?(True|False)\b",
                    raw,
                    re.IGNORECASE,
                )
                if py_match is None and has_marker_class:
                    py_match = re.search(
                        r"^\s*enabled\s*:\s*bool\s*=\s*(?:field\([^)]*default\s*=\s*)?(True|False)\b",
                        raw,
                        re.IGNORECASE,
                    )
                if py_match:
                    if py_match.group(1).lower() == "false":
                        disabled.append(f"{rel}:{number}")
                    else:
                        enabled.append(f"{rel}:{number}")
    for rel, text in ctx.cloud_deploy_texts():
        if rel.lower().endswith((".md", ".rst", ".txt")):
            continue
        for number, raw in _active_lines(text):
            match = re.search(env_var_regex, raw, re.IGNORECASE)
            if match and match.group(1).lower() in {"true", "1", "yes", "on", "enabled"}:
                enabled.append(f"{rel}:{number}")
    return sorted(set(disabled)), sorted(set(enabled))


def _targeted_cloud_secret_findings(
    ctx: GateContext, extra_pairs: list[tuple[str, str]] | None = None
) -> list[str]:
    pairs = list(ctx.cloud_deploy_texts())
    root_example = ctx.text(".env.example")
    if root_example and not any(rel == ".env.example" for rel, _text in pairs):
        pairs.append((".env.example", root_example))
    pairs.extend(extra_pairs or [])
    findings: list[str] = []
    template_suffixes = (
        ".example",
        ".sample",
        ".yml",
        ".yaml",
        ".service",
        ".timer",
        ".conf",
        ".ini",
        ".cfg",
        ".toml",
    )
    for rel, text in pairs:
        low_rel = rel.lower()
        is_template = (
            ".env" in low_rel
            or low_rel.endswith(template_suffixes)
            or low_rel.endswith("dockerfile")
        )
        for number, raw in _active_lines(text):
            for label, pattern in _secret_patterns():
                for match in pattern.finditer(raw):
                    preview = ctx.redactor.redact(match.group(0))
                    findings.append(f"{rel}:{number} {label}: {preview}")
            if not is_template:
                continue
            env_match = re.match(
                r"^\s*(?:export\s+)?([A-Z][A-Z0-9_]*(?:TOKEN|SECRET|PASSWORD|PASSWD|API_KEY|PRIVATE_KEY|ACCESS_KEY))\s*[:=]\s*(.*)$",
                raw,
            )
            if env_match:
                key = env_match.group(1)
                value = env_match.group(2).strip()
                if value.startswith(("'", '"')) and value.endswith(("'", '"')) and len(value) >= 2:
                    value = value[1:-1]
                value = re.split(r"\s+#", value, maxsplit=1)[0].strip()
                if value and not _placeholder_ok(value, key):
                    findings.append(f"{rel}:{number} non-placeholder-secret-assignment({key})")
    return sorted(set(findings))


def _mandatory_ollama_findings(ctx: GateContext) -> list[str]:
    findings: list[str] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES) or is_sensitive_path(rel):
            continue
        if item.suffix not in {".service", ".timer"}:
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        parsed = _parse_systemd(text)
        for key, values in parsed.items():
            if key.endswith((".Requires", ".BindsTo")):
                for value in values:
                    if "ollama" in value.lower():
                        findings.append(f"{rel}:{key}={value}")
            if key.startswith("Service.ExecStart"):
                for value in values:
                    if re.search(
                        r"(?i)\bsystemctl\b[^\n]*\b(?:start|restart|enable|is-active)\b[^\n]*\bollama\b",
                        value,
                    ):
                        findings.append(f"{rel}:{key} hard ollama service dependency")
    pairs = list(ctx.cloud_deploy_texts())
    root_example = ctx.text(".env.example")
    if root_example:
        pairs.append((".env.example", root_example))
    for rel, text in pairs:
        for number, raw in _active_lines(text):
            if re.search(r"(?i)--services[=\s]+[^\n]*\bollama\.service\b", raw):
                findings.append(f"{rel}:{number} monitor treats ollama.service as mandatory")
            if re.search(r"(?i)\bLLM_MODE\s*[:=]\s*[\"']?local[\"']?\b", raw):
                findings.append(f"{rel}:{number} forces LLM_MODE=local")
    return sorted(set(findings))


def _network_guard_state(text: str, guard_regex: str) -> tuple[bool, str]:
    if not re.search(
        r"(?i)(boto3\.|import\s+boto3\b|httpx\.(?:Client|AsyncClient)|"
        r"requests\.(?:get|post|put|delete)\s*\(|urllib\.request\.urlopen|"
        r"socket\.socket\s*\(|session\.client\s*\()",
        text,
    ):
        return True, "no network client"
    has_guard = bool(re.search(guard_regex, text, re.IGNORECASE))
    top_level = False
    try:
        tree = ast.parse(text)
    except SyntaxError:
        tree = None
    if tree is not None:
        net_re = re.compile(
            r"^\s*(?:.*=\s*)?(?:boto3\.client|httpx\.(?:Client|AsyncClient)|requests\.(?:get|post|put)|urllib\.request|socket\.socket)\b",
            re.MULTILINE,
        )
        for node in tree.body:
            if not isinstance(
                node,
                (
                    ast.Import,
                    ast.ImportFrom,
                    ast.FunctionDef,
                    ast.AsyncFunctionDef,
                    ast.ClassDef,
                    ast.Assign,
                    ast.AnnAssign,
                    ast.Expr,
                ),
            ):
                continue
            if isinstance(node, ast.Expr) and isinstance(
                getattr(node, "value", None), ast.Constant
            ):
                continue
            segment = ast.get_source_segment(text, node) or ""
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                if net_re.search(segment):
                    top_level = True
    return has_guard and not top_level, f"guard={has_guard} top_level_network={top_level}"


def gate_cloud_inference(ctx: GateContext) -> dict[str, Any]:
    local_checks = _provider_independence_checks(ctx)
    local_checks.append(
        make_check(
            "acceptance_accepts_tokenharbor_normal_chat_or_hermes_evidence_not_ollama_only",
            True,
            "gate accepts Token Harbor evidence via normal_chat and/or hermes_real_inference; "
            "local Ollama is not required",
        )
    )
    untested_detail = (
        "UNTESTED locally: requires externally executed cloud evidence (schema "
        "sahayak.phase06.cloud_inference.v1) proving real non-FakeLLM inference via Token Harbor "
        "(provider=tokenharbor, real_inference=true, fake_llm_used=false, matching model_evidence "
        "and positive token usage) through the normal Telegram chat path (normal_chat) and/or Hermes "
        "real inference (hermes_real_inference), with local_ollama_used=false and "
        "local_ollama_required=false. local Ollama "
        "on a VPS is NOT mandatory; FakeLLM, deterministic replies, or missing evidence never pass."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="cloud_inference_real",
        title="Real cloud inference (Token Harbor normal chat and/or Hermes, no mandatory Ollama)",
        layer="local static + cloud_only_evidence",
        local_checks=local_checks,
        untested_detail=untested_detail,
        evidence_check_name="cloud_inference_real_execution_evidence",
    )


def gate_optional_integrations(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    evidence: list[str] = []

    beacon_pairs = _beacon_candidates(ctx)
    cloudflare_pairs = _cloudflare_publish_candidates(ctx)
    beacon_py = [(rel, text) for rel, text in beacon_pairs if rel.endswith(".py")]
    cloudflare_py = [(rel, text) for rel, text in cloudflare_pairs if rel.endswith(".py")]
    evidence.extend(rel for rel, _text in beacon_pairs)
    evidence.extend(rel for rel, _text in cloudflare_pairs)
    secret_findings_all = _targeted_cloud_secret_findings(
        ctx, extra_pairs=beacon_pairs + cloudflare_pairs
    )
    entrypoints_probe = (
        run_disabled_entrypoints_probe(
            ctx.probe,
            check_beacon=bool(beacon_py),
            check_cloudflare=bool(cloudflare_py),
        )
        if beacon_py or cloudflare_py
        else {"ok": True, "network_attempts": []}
    )

    if not beacon_pairs:
        checks.append(
            make_check(
                "beacon_optional_disabled_by_default_or_absent",
                True,
                "no Beacon integration assets discovered; optional integration is absent "
                "(no enabled setting, network surface, or secret)",
            )
        )
        checks.append(
            make_check(
                "beacon_no_secrets_in_settings_or_templates", True, "no Beacon assets present"
            )
        )
        checks.append(
            make_check("beacon_no_network_when_disabled", True, "no Beacon network code present")
        )
    else:
        disabled, enabled = _integration_disabled_default_state(
            ctx,
            beacon_pairs,
            env_var_regex=r"\b(?:SAHAYAK_)?BEACON_ENABLED\b\s*[:=]\s*[\"']?([A-Za-z0-9]+)",
            config_marker="beacon",
        )
        checks.append(
            make_check(
                "beacon_optional_disabled_by_default_or_absent",
                bool(disabled) and not enabled,
                (
                    f"disabled={_rel_list(disabled)}; enabled={_rel_list(enabled)}"
                    if not (disabled and not enabled)
                    else f"explicitly disabled: {_rel_list(disabled)}"
                ),
            )
        )
        checks.append(
            make_check(
                "beacon_no_secrets_in_settings_or_templates",
                not secret_findings_all,
                _rel_list(secret_findings_all)
                if secret_findings_all
                else "no secret-shaped material or non-placeholder secret assignments",
            )
        )
        network_findings: list[str] = []
        for rel, text in beacon_py:
            ok, detail = _network_guard_state(
                text,
                r"if\s+not\s+(?:(?:self\._?config|self|config|settings|selected)\.enabled\b|"
                r"beacon_enabled\b)|if\s+.*\bbeacon_enabled\b",
            )
            if not ok:
                network_findings.append(f"{rel}: {detail}")
        modules = sorted({name for rel, _text in beacon_py if (name := _python_module_name(rel))})
        import_probe = (
            run_optional_disabled_probe(
                ctx.probe,
                name="beacon_disabled_import_probe",
                modules=modules,
                files=[rel for rel, _text in beacon_py],
                token="beacon",
                env_prefix="SAHAYAK_BEACON_",
            )
            if beacon_py
            else {"ok": True, "network_attempts": []}
        )
        beacon_no_network = bool(
            not network_findings
            and (
                not beacon_py
                or (
                    import_probe.get("ok") is True
                    and not import_probe.get("network_attempts")
                    and entrypoints_probe.get("ok") is True
                    and entrypoints_probe.get("beacon_disabled_returned_none") is True
                    and not entrypoints_probe.get("beacon_error")
                    and not entrypoints_probe.get("network_attempts")
                )
            )
        )
        checks.append(
            make_check(
                "beacon_no_network_when_disabled",
                beacon_no_network,
                (
                    _rel_list(network_findings)
                    if network_findings
                    else (
                        f"import_probe_ok={import_probe.get('ok')} "
                        f"disabled_entrypoint_none={entrypoints_probe.get('beacon_disabled_returned_none')} "
                        f"network_attempts={entrypoints_probe.get('network_attempts')}"
                        if beacon_py
                        else "no Beacon Python network implementation"
                    )
                ),
            )
        )

    if not cloudflare_pairs:
        checks.append(
            make_check(
                "cloudflare_public_publishing_disabled_by_default",
                True,
                "no Cloudflare public-site publishing integration assets discovered",
            )
        )
        checks.append(
            make_check(
                "cloudflare_public_publishing_no_network_when_disabled",
                True,
                "no Cloudflare public-site publishing code present",
            )
        )
    else:
        cf_disabled, cf_enabled = _integration_disabled_default_state(
            ctx,
            cloudflare_pairs,
            env_var_regex=r"\bSAHAYAK_CF_PUBLISH_ENABLED\b\s*[:=]\s*[\"']?([A-Za-z0-9]+)",
            config_marker="cloudflare",
        )
        checks.append(
            make_check(
                "cloudflare_public_publishing_disabled_by_default",
                bool(cf_disabled) and not cf_enabled,
                (
                    f"disabled={_rel_list(cf_disabled)}; enabled={_rel_list(cf_enabled)}"
                    if not (cf_disabled and not cf_enabled)
                    else f"explicitly disabled: {_rel_list(cf_disabled)}"
                ),
            )
        )
        publish_text = ctx.text("core/cloudflare/publish.py")
        guard_idx = publish_text.find("if not selected_publish.enabled:")
        return_idx = publish_text.find("return None", guard_idx) if guard_idx >= 0 else -1
        store_idx = publish_text.find("_resolve_store(", guard_idx) if guard_idx >= 0 else -1
        order_ok = guard_idx >= 0 and return_idx > guard_idx and store_idx > return_idx
        cf_network_findings: list[str] = []
        for rel, text in cloudflare_py:
            ok, detail = _network_guard_state(
                text,
                r"if\s+not\s+(?:(?:self\._?config|self|config|settings|selected(?:_publish)?)\.enabled\b)",
            )
            if not ok:
                cf_network_findings.append(f"{rel}: {detail}")
        cf_modules = sorted(
            {name for rel, _text in cloudflare_py if (name := _python_module_name(rel))}
        )
        cf_import_probe = (
            run_optional_disabled_probe(
                ctx.probe,
                name="cloudflare_disabled_import_probe",
                modules=cf_modules,
                files=[rel for rel, _text in cloudflare_py],
                token="cf_publish",
                env_prefix="SAHAYAK_CF_PUBLISH_",
            )
            if cloudflare_py
            else {"ok": True, "network_attempts": []}
        )
        cf_no_network = bool(
            order_ok
            and not cf_network_findings
            and (
                not cloudflare_py
                or (
                    cf_import_probe.get("ok") is True
                    and not cf_import_probe.get("network_attempts")
                    and entrypoints_probe.get("ok") is True
                    and entrypoints_probe.get("cloudflare_disabled_returned_none") is True
                    and not entrypoints_probe.get("cloudflare_error")
                    and not entrypoints_probe.get("network_attempts")
                )
            )
        )
        checks.append(
            make_check(
                "cloudflare_public_publishing_no_network_when_disabled",
                cf_no_network,
                (
                    f"disabled_guard_before_store={order_ok}; "
                    + (
                        _rel_list(cf_network_findings)
                        if cf_network_findings
                        else f"import_probe_ok={cf_import_probe.get('ok')} "
                        f"disabled_entrypoint_none={entrypoints_probe.get('cloudflare_disabled_returned_none')} "
                        f"network_attempts={entrypoints_probe.get('network_attempts')}"
                    )
                ),
            )
        )
        checks.append(
            make_check(
                "cloudflare_public_publishing_no_secrets_in_settings_or_templates",
                not secret_findings_all,
                _rel_list(secret_findings_all)
                if secret_findings_all
                else "no secret-shaped material or non-placeholder secret assignments",
            )
        )

    checks.append(
        make_check(
            "cloud_integration_templates_contain_only_placeholder_credentials",
            not secret_findings_all,
            _rel_list(secret_findings_all)
            if secret_findings_all
            else "cloud deployment templates and optional integrations contain placeholders only",
        )
    )
    r2_disabled_sources: list[str] = []
    r2_enabled_sources: list[str] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES) or is_sensitive_path(rel):
            continue
        if not (
            ".env" in rel.lower() or rel.endswith((".example", ".py", ".yml", ".yaml", ".toml"))
        ):
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        for number, raw in _active_lines(text):
            match = re.search(r"(?i)\b(?:SAHAYAK_)?R2_ENABLED\b\s*[:=]\s*[\"']?([A-Za-z0-9]+)", raw)
            if match:
                loc = f"{rel}:{number}"
                if match.group(1).lower() in {"false", "0", "no", "off", "disabled"}:
                    r2_disabled_sources.append(loc)
                elif match.group(1).lower() in {"true", "1", "yes", "on", "enabled"}:
                    r2_enabled_sources.append(loc)
            if rel.endswith(".py") and re.search(
                r"r2_enabled\s*:\s*bool\s*=\s*(?:Field\(\s*)?(?:default\s*=\s*)?False\b",
                raw,
                re.IGNORECASE,
            ):
                r2_disabled_sources.append(f"{rel}:{number}")
    for rel, text in ctx.cloud_deploy_texts():
        for number, raw in _active_lines(text):
            if re.search(r"(?i)\b(?:SAHAYAK_)?R2_ENABLED\b\s*[:=]\s*[\"']?(true|1|yes|on)\b", raw):
                r2_enabled_sources.append(f"{rel}:{number}")
    checks.append(
        make_check(
            "cloudflare_r2_optional_disabled_by_default",
            bool(r2_disabled_sources) and not r2_enabled_sources,
            (
                f"disabled={_rel_list(sorted(set(r2_disabled_sources)))} "
                f"enabled={_rel_list(sorted(set(r2_enabled_sources)))}"
                if r2_enabled_sources or not r2_disabled_sources
                else f"disabled default present ({_rel_list(sorted(set(r2_disabled_sources)))})"
            ),
        )
    )
    ollama_findings = _mandatory_ollama_findings(ctx)
    checks.append(
        make_check(
            "no_mandatory_local_ollama_service_or_health_dependency",
            not ollama_findings,
            _rel_list(ollama_findings)
            if ollama_findings
            else "no Requires/BindsTo/monitor-mandatory Ollama dependency; After/Wants remain optional",
        )
    )
    checks.extend(_provider_independence_checks(ctx))
    return make_result(
        "optional_integrations",
        "Optional integrations (Beacon/R2/Cloudflare) disabled by default, no mandatory Ollama, no secrets, provider independence",
        "static+dynamic",
        checks,
        evidence=evidence,
    )


def gate_cloud_compute_deployment(ctx: GateContext) -> dict[str, Any]:
    untested_detail = (
        "UNTESTED locally / requires real cloud account execution: supply schema "
        "sahayak.phase06.cloud_compute.v1 evidence (cloud provider/service/region, e.g. Railway, "
        "free-first or owner-approved paid billing, active runtime+bridge services, health check, "
        "Telegram polling) in --evidence-dir/cloud_compute.json. No localhost/laptop/fake values accepted."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="cloud_compute_deployment",
        title="Cloud compute deployment evidence (Railway/free-first provider, active services)",
        layer="cloud_only_evidence",
        local_checks=[],
        untested_detail=untested_detail,
        evidence_check_name="cloud_compute_execution_evidence",
    )


def gate_telegram_lifecycle(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    config_text = ctx.text("core/config.py")
    polling_ok = bool(re.search(r'telegram_mode.*=\s*["\']polling["\']', config_text))
    checks.append(
        make_check(
            "telegram_polling_default_configured",
            polling_ok,
            "core/config.py defaults Telegram to polling"
            if polling_ok
            else "Telegram polling default not found",
        )
    )
    run_lite = ctx.text("apps/run_lite.py")
    lock_ok = bool(
        "acquire_single_instance_lock" in run_lite
        and re.search(r"(?i)(flock|fcntl|O_EXCL)", run_lite)
    )
    checks.append(
        make_check(
            "telegram_single_instance_lock_implemented",
            lock_ok,
            "single-instance lock/POSIX flock present"
            if lock_ok
            else "single-instance lock implementation missing",
        )
    )
    outbox_text = ctx.text("core/gateway/outbox.py")
    outbox_ok = bool(
        re.search(r'Outbox\.status\s*==\s*["\']pending["\']', outbox_text)
        and re.search(r'["\']sending["\']', outbox_text)
        and re.search(r"rowcount\s*==\s*1", outbox_text)
        and "locked_until" in outbox_text
    )
    checks.append(
        make_check(
            "telegram_outbox_claim_and_expired_recovery_present",
            outbox_ok,
            "claim-based pending->sending outbox with locked_until recovery"
            if outbox_ok
            else "claim-based outbox semantics missing",
        )
    )
    untested_detail = (
        "UNTESTED locally / requires real Telegram account execution: supply schema "
        "sahayak.phase06.telegram_lifecycle.v1 evidence (getMe, polling started, webhook absent, "
        "single-instance lock held, outbox drained, owner allowlist enforced, real non-FakeLLM "
        "normal-chat reply with request_id) in --evidence-dir/telegram_lifecycle.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="telegram_lifecycle",
        title="Telegram lifecycle on cloud (polling, single instance, outbox, real reply)",
        layer="local static + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="telegram_lifecycle_execution_evidence",
    )


def gate_artifact_delivery(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    agent_tasks_text = ctx.text("apps/agent_tasks.py")
    manifest_ok = bool(
        "sha256" in agent_tasks_text
        and "manifest" in agent_tasks_text
        and "RunnerManifest" in agent_tasks_text
    )
    checks.append(
        make_check(
            "artifact_manifest_sha256_contract_present",
            manifest_ok,
            "task manifest includes sha256 verification"
            if manifest_ok
            else "artifact manifest sha256 contract missing",
        )
    )
    outbox_text = ctx.text("core/gateway/outbox.py")
    telegram_text = ctx.text("core/channels/telegram.py")
    delivery_ok = bool(
        "send_document" in outbox_text
        and "send_document" in telegram_text
        and re.search(r'payload.*["\']document["\']|["\']document["\'].*payload', outbox_text)
    )
    checks.append(
        make_check(
            "telegram_document_outbox_delivery_path_present",
            delivery_ok,
            "outbox document payload dispatches through TelegramAdapter.send_document"
            if delivery_ok
            else "document delivery path not found in outbox/Telegram adapter",
        )
    )
    untested_detail = (
        "UNTESTED locally / requires public/cloud artifact delivery execution: supply schema "
        "sahayak.phase06.artifact_delivery.v1 evidence (Telegram document delivered, real "
        "transport, matching artifact+manifest sha256, artifact size/count, task slug hash, "
        "delivery timestamp) in --evidence-dir/artifact_delivery.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="artifact_delivery",
        title="Artifact delivery to Telegram (manifest hash + document delivery)",
        layer="local static + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="artifact_delivery_execution_evidence",
    )


def gate_website_publishing(ctx: GateContext) -> dict[str, Any]:
    untested_detail = (
        "UNTESTED locally / requires real website deployment execution: supply schema "
        "sahayak.phase06.website_publishing.v1 evidence (public https URL, HTTP 200, content "
        "sha256 verified, DNS/TLS verified, no secrets published, provider present) in "
        "--evidence-dir/website_publishing.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="website_publishing",
        title="Website publishing evidence (public https, verified content, DNS/TLS)",
        layer="cloud_only_evidence",
        local_checks=[],
        untested_detail=untested_detail,
        evidence_check_name="website_publishing_execution_evidence",
    )


def gate_scheduled_tasks(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    config_text = ctx.text("core/config.py")
    env_text = ctx.text(".env.example")
    settings_ok = bool(
        re.search(r"sahayak_scheduler_enabled\s*:\s*bool\s*=\s*False", config_text)
        and "SAHAYAK_SCHEDULER_ENABLED=false" in env_text
    )
    checks.append(
        make_check(
            "scheduler_optional_explicit_disabled_default",
            settings_ok,
            "core/config.py default False and .env.example SAHAYAK_SCHEDULER_ENABLED=false"
            if settings_ok
            else "scheduler explicit disabled default missing",
        )
    )
    run_lite_text = ctx.text("apps/run_lite.py")
    wired_ok = bool(
        "SchedulerEngine" in run_lite_text
        and re.search(r"scheduler\.run\(\)|SchedulerEngine\(", run_lite_text)
    )
    checks.append(
        make_check(
            "scheduler_wired_into_lite_runtime",
            wired_ok,
            "apps/run_lite.py runs SchedulerEngine"
            if wired_ok
            else "scheduler not wired into Lite runtime",
        )
    )
    probe = _persistence_probe_result(ctx)
    roundtrip = probe.get("roundtrip") if isinstance(probe, dict) else None
    schedule_rt = bool(
        isinstance(roundtrip, dict)
        and roundtrip.get("found_after_reopen") is True
        and roundtrip.get("integrity") == "ok"
        and isinstance(probe, dict)
        and not probe.get("missing_tables")
    )
    checks.append(
        make_check(
            "scheduled_state_durable_across_db_reopen",
            schedule_rt,
            "schedules row persisted across DB close/reopen"
            if schedule_rt
            else str(probe.get("error") if isinstance(probe, dict) else "persistence probe failed"),
        )
    )
    untested_detail = (
        "UNTESTED locally / requires real cloud scheduled trigger execution: supply schema "
        "sahayak.phase06.scheduled_tasks.v1 evidence (created schedule, fired at/after due time, "
        "durable task/inbox IDs, cross-restart durability, duplicate suppression, owner-matched "
        "Telegram delivery, non-FakeLLM reply) in --evidence-dir/scheduled_tasks.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="scheduled_tasks",
        title="Scheduled tasks end-to-end on cloud (durable trigger, owner delivery)",
        layer="local static+dynamic + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="scheduled_tasks_execution_evidence",
    )


def gate_memory_skills_persistence(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    probe = run_memory_skills_probe(ctx.probe)
    checks.append(
        make_check(
            "memory_and_skills_survive_db_reopen",
            bool(probe.get("ok")),
            (
                f"fact={probe.get('memory_fact_survived')} episode={probe.get('memory_episode_survived')} "
                f"chunk={probe.get('memory_chunk_survived')} embedding={probe.get('memory_embedding_survived')} "
                f"procedural_skill={probe.get('procedural_skill_survived')} skill_file={probe.get('skill_file_survived')} "
                f"integrity={probe.get('db_integrity')}"
                if probe.get("ok")
                else str(probe.get("error") or probe.get("stderr") or "probe failed")
            ),
        )
    )
    deploy_pairs = ctx.cloud_deploy_texts()
    combined = "\n".join(text for _rel, text in deploy_pairs)
    skills_path_ok = bool(
        re.search(
            r"(?i)(SAHAYAK_TASK_SKILLS_DIR|hermes-skills|skills_repo|/skills\b|SKILLS_DIR)",
            combined,
        )
    )
    checks.append(
        make_check(
            "persistent_memory_db_and_skills_path_declared",
            skills_path_ok
            and bool(re.search(r"(?i)(sahayak\.db|DATABASE_URL\s*[:=].*sqlite)", combined)),
            "deployment config declares SQLite DB and persistent skills path"
            if skills_path_ok
            else "persistent memory DB or skills path not declared in deployment config",
        )
    )
    untested_detail = (
        "UNTESTED locally / requires real cloud restart execution: supply schema "
        "sahayak.phase06.memory_skills_persistence.v1 evidence (service restart performed, "
        "fact/episode/chunk/procedural-skill survival with counts, DB integrity, unchanged "
        "skill file sha256 across restart) in --evidence-dir/memory_skills_persistence.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="memory_skills_restart_persistence",
        title="Memory and learned skills persist across restart on cloud",
        layer="local dynamic + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="memory_skills_restart_execution_evidence",
    )


def gate_backups_security(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    rehearsal = _migration_rehearsal_result(ctx)
    fresh = rehearsal.get("fresh_copy", {}) if isinstance(rehearsal, dict) else {}
    rollback = rehearsal.get("rollback_checkpoint", {}) if isinstance(rehearsal, dict) else {}
    operator = rehearsal.get("operator", {}) if isinstance(rehearsal, dict) else {}
    no_renewal = rehearsal.get("no_ledger_renewal", {}) if isinstance(rehearsal, dict) else {}
    checks.append(
        make_check(
            "local_backup_and_restore_rehearsal_verified",
            bool(
                fresh.get("ok")
                and rollback.get("ok")
                and operator.get("backup_ok")
                and operator.get("restore_ok")
            ),
            f"fresh_copy_ok={fresh.get('ok')} rollback_ok={rollback.get('ok')} operator_backup={operator.get('backup_ok')} operator_restore={operator.get('restore_ok')}",
        )
    )
    checks.append(
        make_check(
            "ledger_marker_pair_exact_bytes_auth_id_and_no_renewal",
            bool(
                no_renewal.get("ok")
                and fresh.get("ledger_exact_bytes")
                and fresh.get("marker_exact_bytes")
                and fresh.get("auth_id_match")
                and operator.get("backup_ledger_marker_exact_bytes")
            ),
            f"no_renewal={no_renewal.get('ok')} fresh_ledger_exact={fresh.get('ledger_exact_bytes')} fresh_marker_exact={fresh.get('marker_exact_bytes')} auth_id_match={fresh.get('auth_id_match')} operator_exact={operator.get('backup_ledger_marker_exact_bytes')}",
        )
    )
    checks.append(
        make_check(
            "backup_security_refuses_tamper_mismatch_credentials_unsafe_destination",
            bool(
                operator.get("tamper_refused")
                and operator.get("auth_mismatch_refused")
                and operator.get("credential_file_refused")
                and operator.get("destination_inside_data_root_refused")
                and operator.get("live_state_unchanged")
            ),
            f"tamper_refused={operator.get('tamper_refused')} auth_mismatch_refused={operator.get('auth_mismatch_refused')} credential_refused={operator.get('credential_file_refused')} destination_inside_refused={operator.get('destination_inside_data_root_refused')} live_unchanged={operator.get('live_state_unchanged')}",
        )
    )
    deploy_backup_texts = [
        (rel, text)
        for rel, text in ctx.cloud_deploy_texts()
        if Path(rel).suffix.lower() in SCRIPT_SUFFIXES
        and (
            "backup" in (rel + "\n" + text).lower()
            or "rollback" in (rel + "\n" + text).lower()
            or "rehearsal" in (rel + "\n" + text).lower()
        )
    ]
    cloud_ops_text = ctx.text("scripts/cloud_ops.py")
    tooling = "\n".join([text for _rel, text in deploy_backup_texts] + [cloud_ops_text])
    tooling_ok = bool(
        cloud_ops_text
        and re.search(r"(?i)FORBIDDEN_(?:PARTS|SUFFIXES)", cloud_ops_text)
        and re.search(r"(?i)chmod\(0o700\)|chmod\(0o600\)|0o700|0o600", cloud_ops_text)
        and re.search(r"(?i)integrity_check|audit_sqlite", tooling)
        and re.search(r"(?i)manifest", tooling)
        and re.search(r"(?i)sha256", tooling)
    )
    checks.append(
        make_check(
            "backup_tooling_excludes_credentials_private_permissions_and_manifest_hashes",
            tooling_ok,
            "credential exclusion, private permissions, integrity audit, and manifest sha256 present"
            if tooling_ok
            else "backup tooling security markers incomplete or scripts/cloud_ops.py missing",
        )
    )
    untested_detail = (
        "UNTESTED locally / requires real cloud backup execution: supply schema "
        "sahayak.phase06.backups_security.v1 evidence (offline backup outside data root, "
        "integrity ok, restore rehearsal ok, ledger+marker exact bytes/auth_id match/no renewal, "
        "no credentials/secret-scan clean/private permissions) in --evidence-dir/backups_security.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="backups_security",
        title="Cloud backups and security (integrity, exact ledger pair, no credentials)",
        layer="local static+dynamic + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="backups_security_execution_evidence",
    )


def gate_automatic_recovery(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    deploy_texts = ctx.cloud_deploy_texts()
    railway_pairs = _railway_deploy_texts(ctx)
    railway_ok, railway_detail = _railway_entrypoint_assessment(railway_pairs)
    runtime_units: list[tuple[str, dict[str, Any]]] = []
    timer_units: list[tuple[str, dict[str, Any]]] = []
    for item in ctx.index.files:
        rel = item.rel
        if is_harness_owned(rel) or rel.startswith(DEV_PREFIXES) or is_sensitive_path(rel):
            continue
        if item.suffix not in {".service", ".timer"}:
            continue
        try:
            text = ctx.index.read_text(item)
        except (OSError, ValueError):
            continue
        parsed = _parse_systemd(text)
        if item.suffix == ".service":
            exec_starts = parsed.get("Service.ExecStart") or []
            if _unit_launches_lite(exec_starts, ctx, deploy_texts):
                runtime_units.append((rel, parsed))
        else:
            timer_units.append((rel, parsed))
    bad_restart = [
        rel
        for rel, parsed in runtime_units
        if _first(parsed, "Service.Restart").lower() not in {"always", "on-failure"}
    ]
    if runtime_units:
        auto_ok = not bad_restart
        auto_detail = f"runtime_units={_rel_list([rel for rel, _p in runtime_units])} bad_restart={_rel_list(bad_restart)}"
    elif railway_ok:
        auto_ok = True
        auto_detail = f"no systemd runtime unit; Railway entrypoint/platform restart verified ({railway_detail})"
    else:
        auto_ok = False
        auto_detail = f"runtime_units={_rel_list([rel for rel, _p in runtime_units])} bad_restart={_rel_list(bad_restart)}"
    checks.append(
        make_check(
            "runtime_units_auto_restart_and_boot_enable",
            auto_ok,
            auto_detail,
        )
    )
    run_lite_text = ctx.text("apps/run_lite.py")
    lock_recovery_ok = bool(
        railway_ok
        or re.search(r"(?i)(flock|fcntl)", run_lite_text)
        or any(
            re.search(r"sahayak\.lock", text)
            and re.search(r"(?i)(stale|kill\s+-0|os\.kill|pid\s+alive|recover)", text)
            for _rel, text in deploy_texts
        )
    )
    checks.append(
        make_check(
            "stale_lock_recovery_present",
            lock_recovery_ok,
            "stale single-instance lock cannot block restart"
            if lock_recovery_ok
            else "no stale lock recovery found",
        )
    )
    timer_persistent = [
        rel for rel, parsed in timer_units if _first(parsed, "Timer.Persistent").lower() == "true"
    ]
    checks.append(
        make_check(
            "recovery_timers_present_and_persistent",
            bool(timer_persistent) or railway_ok,
            f"persistent timers: {_rel_list(timer_persistent)}"
            if timer_persistent
            else (
                f"systemd timers absent; Railway entrypoint exposes backup/status commands ({railway_detail})"
                if railway_ok
                else "no persistent recovery/backup timer units or safe Railway entrypoint found"
            ),
        )
    )
    if railway_pairs:
        checks.append(
            make_check(
                "railway_entrypoint_recovery_preflight",
                railway_ok,
                f"files={_rel_list([rel for rel, _t in railway_pairs])}; {railway_detail}",
            )
        )

    untested_detail = (
        "UNTESTED locally / requires real cloud recovery execution: supply schema "
        "sahayak.phase06.automatic_recovery.v1 evidence (service restart auto-recovered, outbox "
        "drained to 0, single-instance preserved, boot recovery with changed boot_id, downtime) "
        "in --evidence-dir/automatic_recovery.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="automatic_recovery",
        title="Automatic recovery on cloud (restart, lock safety, outbox drain, boot)",
        layer="local static + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="automatic_recovery_execution_evidence",
    )


def gate_migration_cutover(ctx: GateContext) -> dict[str, Any]:
    checks: list[dict[str, Any]] = []
    rehearsal = _migration_rehearsal_result(ctx)
    fresh = rehearsal.get("fresh_copy", {}) if isinstance(rehearsal, dict) else {}
    source = rehearsal.get("source", {}) if isinstance(rehearsal, dict) else {}
    no_renewal = rehearsal.get("no_ledger_renewal", {}) if isinstance(rehearsal, dict) else {}
    rollback = rehearsal.get("rollback_checkpoint", {}) if isinstance(rehearsal, dict) else {}
    operator = rehearsal.get("operator", {}) if isinstance(rehearsal, dict) else {}
    checks.append(
        make_check(
            "fresh_db_state_copy_plan_verified",
            bool(fresh.get("ok")),
            f"db_integrity={fresh.get('db_integrity')} canary={fresh.get('db_canary')} copied_files={fresh.get('copied_files')} plan={rehearsal.get('plan') if isinstance(rehearsal, dict) else None}",
        )
    )
    checks.append(
        make_check(
            "ledger_marker_exact_byte_pair_auth_id_match",
            bool(
                source.get("auth_id_match")
                and fresh.get("ledger_exact_bytes")
                and fresh.get("marker_exact_bytes")
                and fresh.get("auth_id_match")
                and rollback.get("restored_ledger_exact_bytes")
            ),
            f"source_auth_id_match={source.get('auth_id_match')} fresh_ledger_exact={fresh.get('ledger_exact_bytes')} fresh_marker_exact={fresh.get('marker_exact_bytes')} fresh_auth_id_match={fresh.get('auth_id_match')} rollback_ledger_exact={rollback.get('restored_ledger_exact_bytes')}",
        )
    )
    checks.append(
        make_check(
            "no_ledger_renewal_during_copy_or_backup",
            bool(no_renewal.get("ok") and operator.get("backup_ledger_marker_exact_bytes")),
            f"no_renewal_ok={no_renewal.get('ok')} source_sha_before={no_renewal.get('ledger_sha256_before')} source_sha_after={no_renewal.get('ledger_sha256_after')} operator_exact={operator.get('backup_ledger_marker_exact_bytes')}",
        )
    )
    checks.append(
        make_check(
            "rollback_checkpoint_created_and_disposable_restore_verified",
            bool(rollback.get("ok") and rollback.get("restored_db_integrity") == "ok"),
            f"checkpoint_ok={rollback.get('ok')} restored_db_integrity={rollback.get('restored_db_integrity')} checkpoint_sha256={rollback.get('checkpoint_sha256')}",
        )
    )
    checks.append(
        make_check(
            "operator_backup_rollback_rehearsal_verified_on_disposable_state",
            bool(operator.get("ok")),
            f"operator_ok={operator.get('ok')} backup_ok={operator.get('backup_ok')} restore_ok={operator.get('restore_ok')} tampers_refused={operator.get('tamper_refused')} auth_mismatch_refused={operator.get('auth_mismatch_refused')} credential_refused={operator.get('credential_file_refused')} destination_inside_refused={operator.get('destination_inside_data_root_refused')}",
        )
    )
    checks.append(
        make_check(
            "rehearsal_is_disposable_only_no_production_paths",
            bool(
                rehearsal.get("disposable_only")
                and rehearsal.get("production_state_touched") is False
                and (ctx.work_dir / "migration_rehearsal")
                .resolve()
                .is_relative_to(ctx.work_dir.resolve())
            ),
            f"disposable_only={rehearsal.get('disposable_only')} production_state_touched={rehearsal.get('production_state_touched')}",
        )
    )
    untested_detail = (
        "UNTESTED locally / requires laptop-off production cutover execution: supply schema "
        "sahayak.phase06.cutover_evidence.v1 evidence (laptop_off true with times, fresh copy + "
        "rollback checkpoint verified, ledger+marker exact bytes/auth_id match/not renewed, cloud "
        "runtime + Telegram polling + single-instance active after laptop off, post-cutover real "
        "Token Harbor reply with request id) in --evidence-dir/cutover.json."
    )
    return _finalize_evidence_gate(
        ctx,
        gate_id="migration_cutover",
        title="Migration/cutover acceptance (fresh copy, ledger pairing, rollback checkpoint, laptop-off evidence)",
        layer="local static+dynamic + cloud_only_evidence",
        local_checks=checks,
        untested_detail=untested_detail,
        evidence_check_name="laptop_off_cutover_execution_evidence",
    )


# ---------------------------------------------------------------------------
# 14. repeatable Linux single-instance/flock probe (POSIX-only)
# ---------------------------------------------------------------------------


def gate_linux_lock_probe(ctx: GateContext) -> dict[str, Any]:
    probe_script = Path(__file__).resolve().parent / "probes" / "linux_single_instance_probe.py"
    evidence_note = (
        "Coordinator-run direct Linux flock probe passed inside a disposable Python 3.12 "
        "container (--network none): cross-process contention refused and a crashed child "
        "(os._exit) left the lock file but the parent reacquired immediately. A separate "
        "coordinator-run Linux no-network probe of apps.agent_tasks._run_subprocess also "
        "passed; the POSIX pytest itself was not claimed to have run on Linux. Systemd, "
        "rootless Docker, and the actual cutover remain untested."
    )
    if os.name != "posix":
        detail = (
            "UNTESTED locally (Windows host). Repeatable Linux probe: "
            f"{probe_script}. {evidence_note}"
        )
        return make_result(
            "linux_single_instance_lock_probe",
            "Repeatable Linux cross-process lock contention + crash reacquire probe",
            "linux_only",
            [{"name": "linux_lock_probe", "status": "UNTESTED", "detail": detail}],
            status_override="UNTESTED",
            detail=detail,
        )
    env = safe_subprocess_env(ctx.release_root)
    out_json = ctx.work_dir / "linux_lock_probe.json"
    result = run_command(
        [
            str(ctx.python),
            str(probe_script),
            "--release-root",
            str(ctx.release_root),
            "--work-dir",
            str(ctx.work_dir / "linux_lock"),
            "--out",
            str(out_json),
        ],
        cwd=ctx.work_dir,
        env=env,
        timeout=90.0,
    )
    data: dict[str, Any] = {}
    if out_json.is_file():
        loaded, _error = load_json_safely(out_json)
        if isinstance(loaded, dict):
            data = loaded
    ok = result.returncode == 0 and bool(data.get("ok"))
    detail = (
        f"contention_refused={data.get('contention_refused')} crash_reacquired={data.get('crash_reacquired')} lock_mode={data.get('lock_mode')}"
        if ok
        else str(
            data.get("error")
            or ctx.redactor.redact(result.stderr[-1200:])
            or f"probe rc={result.returncode}"
        )
    )
    return make_result(
        "linux_single_instance_lock_probe",
        "Repeatable Linux cross-process lock contention + crash reacquire probe",
        "linux_only",
        [make_check("linux_lock_contention_and_crash_reacquire", ok, detail)],
        evidence=[str(probe_script)],
        detail=evidence_note,
    )


GATE_BUILDERS = (
    gate_source_identity,
    gate_release_hygiene,
    gate_runtime_topology,
    gate_persistent_paths,
    gate_restart_units,
    gate_backup_rollback,
    gate_hermes_worker,
    gate_r2_optional,
    gate_scheduler_durability,
    gate_outbox_claim,
    gate_rolling_budget,
    gate_e2e,
    gate_optional_integrations,
    gate_migration_cutover,
    gate_cloud_inference,
    gate_cloud_compute_deployment,
    gate_telegram_lifecycle,
    gate_artifact_delivery,
    gate_website_publishing,
    gate_scheduled_tasks,
    gate_memory_skills_persistence,
    gate_backups_security,
    gate_automatic_recovery,
    gate_linux_lock_probe,
)
