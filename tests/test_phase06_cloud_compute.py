"""Offline validation for Phase 06 cloud compute evaluation and deployment assets.

No network, provider calls, credentials, or live provider state are used.
Provider-specific provisioning/deployment remains explicitly UNTESTED.
"""

from __future__ import annotations

import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
DOC = ROOT / "docs" / "phase06" / "compute-evaluation.md"
COMPUTE = ROOT / "deploy" / "cloud" / "compute"
BOOTSTRAP = COMPUTE / "vm" / "bootstrap.sh"
CLOUD_INIT = COMPUTE / "vm" / "cloud-init.yaml"
ORACLE_CLOUD_INIT = COMPUTE / "providers" / "oracle" / "cloud-init.yaml"
README = COMPUTE / "README.md"
ACCESS_DATE = "2026-12-15"

OFFICIAL_URLS = (
    # Oracle
    "https://docs.oracle.com/en-us/iaas/Content/FreeTier/freetier_topic-Always_Free_Resources.htm",
    "https://www.oracle.com/cloud/free/faq/",
    # Google Cloud
    "https://docs.cloud.google.com/free/docs/free-cloud-features",
    "https://docs.cloud.google.com/compute/docs/general-purpose-machines",
    # AWS
    "https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier.html",
    "https://docs.aws.amazon.com/awsaccountbilling/latest/aboutv2/free-tier-plans.html",
    "https://aws.amazon.com/free/",
    "https://aws.amazon.com/free/free-tier-faqs/",
    # Azure
    "https://azure.microsoft.com/en-us/free/",
    "https://azure.microsoft.com/en-us/free/students/",
    "https://azure.microsoft.com/en-us/pricing/free-services",
    # Fly.io
    "https://docs.fly.io/about/pricing",
    "https://docs.fly.io/about/free-plan",
    "https://docs.fly.io/launch/autostop-autostart",
    "https://docs.fly.io/blueprints/long-running-tasks",
    "https://docs.fly.io/volumes/overview",
    "https://docs.fly.io/blueprints/working-with-docker",
    "https://docs.fly.io/machines/guides-examples/multi-container-machines",
    # Koyeb
    "https://www.koyeb.com/pricing",
    "https://www.koyeb.com/docs/faqs/pricing",
    "https://www.koyeb.com/docs/run-and-scale/scale-to-zero",
    "https://www.koyeb.com/docs/reference/volumes",
    # Render
    "https://render.com/docs/free",
    "https://render.com/pricing",
    "https://render.com/docs/docker",
    # Beacon
    "https://beacon.host/",
    "https://beacon.host/pricing",
    "https://beacon.host/llms-full.txt",
)

ACCEPTED_UNITS = (
    "deploy/cloud/runtime/sahayak-lite.service",
    "deploy/cloud/runtime/sahayak-bridge.service",
    "deploy/cloud/runtime/sahayak-hermes-proxies.service",
    "deploy/cloud/operations/sahayak-backup.service",
    "deploy/cloud/operations/sahayak-backup.timer",
    "deploy/cloud/operations/sahayak-monitor.service",
    "deploy/cloud/operations/sahayak-monitor.timer",
    "deploy/cloud/operations/sahayak-restore-rehearsal.service",
    "deploy/cloud/operations/sahayak-restore-rehearsal.timer",
)


def _text(path: Path) -> str:
    assert path.is_file(), f"missing expected file: {path}"
    return path.read_text(encoding="utf-8")


def _norm(path: Path) -> str:
    return " ".join(_text(path).lower().split())


def test_evaluation_doc_exists_with_access_date_and_official_urls() -> None:
    doc = _text(DOC)
    assert ACCESS_DATE in doc
    assert "official sources" in doc.lower()
    for url in OFFICIAL_URLS:
        assert url in doc, f"official URL missing from evaluation: {url}"
    assert "no provider api was called" in doc.lower()
    assert "untested" in doc.lower()


def test_evaluation_covers_all_required_providers_and_matrix() -> None:
    normalized = _norm(DOC)
    for heading in (
        "### 2.1 oracle cloud always free",
        "### 2.2 google cloud free tier",
        "### 2.3 aws free tier",
        "### 2.4 azure free account and azure for students",
        "### 2.5 fly.io",
        "### 2.6 koyeb",
        "### 2.7 render",
        "### 2.8 beacon host",
    ):
        assert heading in normalized, f"provider section missing: {heading}"

    for row in (
        "| oracle always free a1.flex |",
        "| google cloud e2-micro |",
        "| aws free plan |",
        "| azure free account |",
        "| azure for students |",
        "| fly.io |",
        "| koyeb free |",
        "| render free |",
        "| beacon host |",
    ):
        assert row in normalized, f"compatibility matrix row missing: {row}"


@pytest.mark.parametrize(
    "needle",
    [
        # Oracle limits / policies
        "1,500 ocpu hours and 9,000 gb hours",
        "2 oCPUS and 12 GB of memory".lower(),
        "200 GB total Block Volume".lower(),
        "95th-percentile",
        "CPU < 20%".lower(),
        "home region",
        "Credit/debit card".lower(),
        "30 days or more",
        "out of host capacity",
        # Google Cloud limits / policies
        "us-west1 (oregon), us-central1 (iowa), or us-east1 (south carolina)",
        "1 non-preemptible e2-micro vm instance per month",
        "30 GB-months standard persistent disk".lower(),
        "1 GB** outbound data transfer".lower(),
        "0.25 fractional vCPU".lower(),
        "a google cloud billing account is required",
        "$300",
        "90 days",
        # AWS current model / limits
        "$100 in credits",
        "up to 6 months",
        "90 days",
        "october 2026",
        "new customers only",
        "free account plan",
        # Azure free / students
        "$200 credit usable within **30 days**".lower(),
        "750 hours each of b1s, b2pts v2",
        "$100 credit to use within 12 months",
        "no credit card required",
        "full-time university students",
        # Fly.io
        "$1 credit with no credit card",
        "$5 of usage every month once a card is added",
        "5 minutes of continuous runtime",
        "no docker daemon",
        "up to **3 machines**".lower(),
        "up to **5 gb each**".lower(),
        "$2.19/30 days",
        "$3.69",
        "$6.70",
        "autostop",
        "background work",
        "out of host capacity",  # explicitly guarded evidence note
        # Koyeb
        "512 mb ram, 0.1 vcpu, 2 gb ssd",
        "1 hour",
        "cannot be disabled",
        "cannot be attached to eco",
        "$29 pre-authorization hold",
        "incompatible on free tier",
        # Render
        "15 minutes without receiving inbound traffic",
        "750 free instance hours",
        "0.1 cpu / 512 mb ram",
        "cannot attach a persistent disk",
        "lost every redeploy, restart, or spin-down",
        "incompatible on free tier",
        # Beacon
        "request-based",
        "20,000 worker requests/day",
        "long-running process, a container or a tcp database connection",
        "no vms, containers, docker",
    ],
)
def test_evaluation_records_current_official_limits(needle: str) -> None:
    assert needle.lower() in _norm(DOC), f"expected evidence missing: {needle}"


def test_evaluation_compatibility_conclusion_is_explicit() -> None:
    normalized = _norm(DOC)
    assert (
        "no free container paas in this evaluation can run the accepted architecture unchanged"
        in normalized
    )
    assert "only permanent-free vm candidate documented with enough ram" in normalized
    assert "oracle cloud always free a1.flex (2 ocpu / 12 gb" in normalized
    assert "incompatible with the accepted local-inference path" in normalized
    assert "not a permanent free host" in normalized
    assert "untested" in normalized


def test_compute_directory_contains_only_new_portable_assets() -> None:
    files = sorted(
        path.relative_to(COMPUTE).as_posix() for path in COMPUTE.rglob("*") if path.is_file()
    )
    assert files == [
        "README.md",
        "providers/oracle/cloud-init.yaml",
        "vm/bootstrap.sh",
        "vm/cloud-init.yaml",
    ]
    # Do not duplicate or shadow the accepted systemd units.
    assert not list(COMPUTE.rglob("*.service"))
    assert not list(COMPUTE.rglob("*.timer"))
    assert not list(COMPUTE.rglob(".env"))
    for path in COMPUTE.rglob("*"):
        if path.is_file():
            assert not path.name.endswith((".key", ".pem", ".token"))


def test_bootstrap_references_existing_accepted_assets() -> None:
    text = _text(BOOTSTRAP)
    for rel in ACCEPTED_UNITS:
        assert (ROOT / rel).is_file(), f"existing accepted unit missing: {rel}"
        assert rel in text, f"bootstrap does not reference accepted asset: {rel}"
    assert "deploy/cloud/hermes/compose.yaml" in text
    assert ROOT.joinpath("deploy/cloud/hermes/compose.yaml").is_file()
    assert "/opt/sahayak/current" in text
    assert "/var/lib/sahayak" in text
    assert "/var/lib/sahayak-backups" in text
    assert "/etc/sahayak" in text
    # Must not switch away from the accepted topology.
    for forbidden in ("DATABASE_URL=", "QUEUE_BACKEND=", "REDIS_URL=", "postgresql", "arq"):
        assert forbidden not in text


def test_bootstrap_has_safe_guarded_activation_and_config_preservation() -> None:
    text = _text(BOOTSTRAP)
    assert text.startswith("#!/usr/bin/env bash\n")
    assert "set -euo pipefail" in text
    assert "--dry-run" in text and "--activate" in text
    assert 'if [[ -e "$dest" || -L "$dest" ]]; then' in text
    assert "preserving existing" in text
    assert "still contains placeholder values" in text
    assert "required persistent state missing or empty" in text
    assert "worker token file missing or empty" in text
    assert "systemctl daemon-reload" in text
    assert "systemctl enable --now sahayak-hermes-proxies.service" in text
    assert "systemctl enable --now sahayak-bridge.service" in text
    assert "systemctl enable --now sahayak-lite.service" in text
    # Activation must verify state/secrets before enabling units; preparation
    # alone must not start services.
    assert "if (( ACTIVATE )); then\n  verify_state_and_secrets\n  activate_units" in text
    assert text.index("verify_state_and_secrets") < text.index(
        "systemctl enable --now sahayak-lite.service"
    )
    assert "disabled/enable/start" not in text


def test_bootstrap_never_writes_authorization_or_budget_state() -> None:
    text = _text(BOOTSTRAP)
    assert "auth_id" not in text
    assert "token_hex" not in text
    assert "secrets.token" not in text
    assert "openssl rand" not in text
    assert "daily_budget" in text  # presence checks only
    assert "llm_budget_state.json" in text
    # No redirection/removal/truncation may target budget or authorization files.
    for line in text.splitlines():
        if any(word in line for word in ("daily_budget", "llm_budget_state")):
            assert not re.search(r"(?:^|\s)(?:rm|mv|cp|truncate|tee)\s", line), line
            assert ">" not in line or "2>&1" in line, line
    # No filesystem destruction/formatting.
    for forbidden in ("rm -rf", "mkfs", "wipefs", "parted", "dd if=", "truncate"):
        assert forbidden not in text


def test_bootstrap_makes_no_provider_or_network_calls() -> None:
    text = _text(BOOTSTRAP)
    for forbidden in (
        "curl ",
        "wget ",
        "gcloud ",
        "oci ",
        "flyctl",
        "fly deploy",
        "az login",
        "aws ec2",
        "wrangler",
        "http://",
        "https://",
    ):
        assert forbidden not in text, f"unexpected network/provider call token: {forbidden}"


@pytest.mark.skipif(shutil.which("bash") is None, reason="bash is required for shell syntax check")
def test_bootstrap_shell_syntax_and_help_are_valid_offline() -> None:
    bash = shutil.which("bash")
    assert bash is not None
    rel = BOOTSTRAP.relative_to(ROOT).as_posix()
    syntax = subprocess.run(
        [bash, "-n", rel],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert syntax.returncode == 0, syntax.stderr
    help_run = subprocess.run(
        [bash, rel, "--help"],
        cwd=ROOT,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert help_run.returncode == 0, help_run.stderr
    assert "Usage: sudo bootstrap.sh" in help_run.stdout
    assert "--activate" in help_run.stdout
    assert "--dry-run" in help_run.stdout


@pytest.mark.parametrize("path", [CLOUD_INIT, ORACLE_CLOUD_INIT])
def test_cloud_init_templates_parse_and_install_only_prerequisites(path: Path) -> None:
    text = _text(path)
    assert text.startswith("#cloud-config\n")
    data: Any = yaml.safe_load(text)
    assert isinstance(data, dict)
    assert data.get("package_update") is True
    packages = data.get("packages")
    assert isinstance(packages, list)
    for required_pkg in ("docker.io", "docker-compose-v2", "python3.12", "python3.12-venv"):
        assert required_pkg in packages
    runcmd = data.get("runcmd")
    assert isinstance(runcmd, list)
    flattened = " ".join(
        str(part)
        for command in runcmd
        for part in (command if isinstance(command, list) else [command])
    )
    assert "systemctl enable --now docker" in flattened
    assert "install -d -m 0755 /opt/sahayak" in flattened
    for forbidden_key in ("users", "write_files", "ssh_authorized_keys"):
        assert forbidden_key not in data
    # No provider provisioning, agent start, state seeding, or secret material.
    assert "run_lite" not in text
    assert "sahayak.db" not in text
    assert "daily_budget" not in text
    assert not re.search(r"(?i)(?:token|password|secret)\s*[:=]\s*\S+", text)


def test_oracle_template_documents_verified_limits_and_architecture_caveat() -> None:
    text = _text(ORACLE_CLOUD_INIT)
    for needle in (
        "1,500 OCPU hours",
        "9,000 GB hours per month",
        "2 OCPUs and 12 GB memory",
        "200 GB",
        "50 GB",
        "7-day",
        "20%",
        "out of host capacity",
        "ARM64",
        "credit/debit card",
        "30 days",
        "UNTESTED",
    ):
        assert needle in text or needle.lower() in text.lower(), needle


def test_readme_documents_owner_only_sequence_and_untested_status() -> None:
    text = _text(README)
    normalized = " ".join(text.lower().split())
    assert "untested" in normalized
    assert "no provider account" in normalized
    assert "docs/phase06/compute-evaluation.md" in text
    assert "bootstrap.sh --activate" in text
    assert "/opt/sahayak/current" in text
    assert "/var/lib/sahayak/data" in text
    assert "/etc/sahayak/hermes-worker.token" in text
    assert "never creates, renews, deletes, or rewrites" in normalized


def test_compute_assets_contain_no_real_looking_secret_material() -> None:
    patterns = (
        re.compile(r"\b\d{8,10}:[A-Za-z0-9_-]{35}\b"),
        re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
        re.compile(r"\bsk-(?:proj-)?[A-Za-z0-9_-]{20,}\b"),
        re.compile(r"\bAIza[0-9A-Za-z_-]{35}\b"),
        re.compile(r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    )
    for path in COMPUTE.rglob("*"):
        if not path.is_file():
            continue
        text = path.read_text(encoding="utf-8")
        for pattern in patterns:
            assert not pattern.search(text), f"secret-shaped material in {path}"
