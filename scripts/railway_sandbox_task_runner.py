#!/usr/bin/env python3
"""Railway Sandbox implementation of the Telegram agent-task runner contract.

The Lite app invokes this executable with the same arguments as the Phase 5
acceptance runner. It creates one ephemeral Railway Sandbox from the verified
worker checkpoint, sends only scoped worker bootstrap values, gathers bounded
base64 artifact/skills archives, rewrites artifact paths for the host, and
destroys the Sandbox on every exit path.
"""

from __future__ import annotations

import argparse
import base64
import hashlib
import io
import json
import os
import re
import shutil
import signal
import sys
import tarfile
import tempfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from core.hermes_runtime.railway_sandbox import (  # noqa: E402
    RailwaySandboxRunner,
    SandboxError,
    parse_bootstrap_env_file,
    validate_bridge_url,
    validate_research_proxy_url,
)

RESULT_MARKER = "SAHAYAK_SANDBOX_RESULT_JSON="
ARCHIVE_BEGIN = "SAHAYAK_SANDBOX_ARCHIVE_BEGIN"
ARCHIVE_END = "SAHAYAK_SANDBOX_ARCHIVE_END"
DEFAULT_CHECKPOINT = "sahaya-hermes-worker-v8"
SESSIONS_DIRNAME = "_sessions"
_TASK_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def _is_true(raw: str | None) -> bool:
    return (raw or "").strip().lower() in {"1", "true", "yes", "on"}


def _validate_task_slug(slug: str) -> str:
    if (
        not isinstance(slug, str)
        or not _TASK_SLUG_RE.fullmatch(slug)
        or ".." in slug
        or slug.endswith(".")
    ):
        raise ValueError("invalid task slug")
    return slug


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _write_control(path: Path | None, sandbox_id: str | None) -> None:
    """Expose the live Sandbox id so the host can pause/cancel remote work."""
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(
        json.dumps({"sandbox_id": sandbox_id, "pid": os.getpid()}),
        encoding="utf-8",
    )
    os.chmod(temporary, 0o600)
    temporary.replace(path)


def _handle_sigterm(_signum: int, _frame: Any) -> None:
    # Unwind context managers so the Sandbox is destroyed and the temp env file
    # is removed before exit.
    raise KeyboardInterrupt("terminated")


def _bundled_skill_names(root: Path) -> set[str]:
    """Bundled worker image skills must never enter persistent learned-skill state."""
    manifest = root / ".bundled_manifest"
    if not manifest.is_file():
        return set()
    try:
        text = manifest.read_text(encoding="utf-8")
    except OSError:
        return set()
    return {
        line.split(":", 1)[0].strip()
        for line in text.splitlines()
        if ":" in line and line.split(":", 1)[0].strip()
    }


def _is_bundled_skill(relative: Path, bundled_names: set[str]) -> bool:
    if relative.as_posix() == ".bundled_manifest":
        return True
    parts = relative.parts
    if parts and parts[0] == "seed":
        return True
    return any(part in bundled_names for part in parts[:-1])


def _encode_skills_dir(skills_dir: Path | None) -> str:
    if skills_dir is None:
        return ""
    if not skills_dir.is_absolute() or skills_dir.is_symlink() or not skills_dir.is_dir():
        raise ValueError("skills directory must be an existing absolute real directory")
    bundled_names = _bundled_skill_names(skills_dir)
    buffer = io.BytesIO()
    total = 0
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(skills_dir.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(skills_dir)
            if _is_bundled_skill(relative, bundled_names):
                continue
            data = path.read_bytes()
            total += len(data)
            if total > 2 * 1024 * 1024:
                raise ValueError("skills directory exceeds the bounded sync size")
            info = tarfile.TarInfo(relative.as_posix())
            info.size = len(data)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    if len(encoded) > 4_000_000:
        raise ValueError("encoded skills archive exceeds the Sandbox env limit")
    return encoded


def _ship_skills_to_sandbox(sandbox: Any, encoded: str) -> None:
    """Ship the encoded skills tarball into the Sandbox via chunked exec.

    The bootstrap ``--env-file`` cannot carry large payloads: a Railway
    Sandbox refuses to start its shell session once the env file passes a
    platform size limit (observed between ~750 KB and ~792 KB of encoded
    skills). Skills therefore travel as chunked ``exec`` appends and are
    decoded inside the sandbox before the checkpoint task runs. The base64
    alphabet contains no shell metacharacters, so chunks are safe to embed
    in single quotes; Railway sandbox exec rejects argv past ~32 KB
    ("read limited at 32769 bytes"), so chunks stay at 30,000 chars.
    """
    if not encoded:
        return
    sandbox.exec(
        ["sh", "-c", "rm -f /tmp/.sahayak_skills.b64 && mkdir -p /workspace/skills"],
        timeout_seconds=30,
        allow_nonzero=True,
    )
    chunk_size = 30_000
    for start in range(0, len(encoded), chunk_size):
        part = encoded[start : start + chunk_size]
        sandbox.exec(
            ["sh", "-c", f"printf '%s' '{part}' >> /tmp/.sahayak_skills.b64"],
            timeout_seconds=60,
            allow_nonzero=False,
        )
    sandbox.exec(
        [
            "sh",
            "-c",
            "base64 -d /tmp/.sahayak_skills.b64 | tar -xzf - -C /workspace/skills"
            " && rm -f /tmp/.sahayak_skills.b64",
        ],
        timeout_seconds=120,
        allow_nonzero=False,
    )


def _ship_file_to_sandbox(
    sandbox: Any, source: Path, target: str, *, chunk_size: int = 30_000
) -> None:
    """Ship one host file into the Sandbox through chunked base64 exec appends.

    Same constraints as the skills shipping: the Sandbox exec argv cap is
    ~32 KB, so base64 payloads travel in <=30,000-character chunks.
    """

    encoded = base64.b64encode(source.read_bytes()).decode("ascii")
    temp = f"/tmp/.{Path(target).name}.b64"
    sandbox.exec(["sh", "-c", f"rm -f {temp}"], timeout_seconds=30, allow_nonzero=True)
    for start in range(0, len(encoded), chunk_size):
        part = encoded[start : start + chunk_size]
        sandbox.exec(
            ["sh", "-c", f"printf '%s' '{part}' >> {temp}"],
            timeout_seconds=60,
            allow_nonzero=False,
        )
    parent = str(Path(target).parent)
    sandbox.exec(
        [
            "sh",
            "-c",
            f"mkdir -p '{parent}' && base64 -d {temp} > {target}.tmp"
            f" && mv {target}.tmp {target} && rm -f {temp}",
        ],
        timeout_seconds=120,
        allow_nonzero=False,
    )


def _sandbox_script_sources() -> tuple[tuple[Path, str], ...]:
    return (
        (
            ROOT / "deploy" / "railway" / "sandbox_checkpoint_task.py",
            "/opt/sahayak/sandbox_checkpoint_task.py",
        ),
        (
            ROOT / "deploy" / "phase05-acceptance" / "run_acceptance.py",
            "/opt/sahayak/run_acceptance.py",
        ),
        (
            ROOT / "deploy" / "phase05-acceptance" / "sahayak_workbook.py",
            "/opt/sahayak/sahayak_workbook.py",
        ),
        (
            ROOT / "deploy" / "phase05-acceptance" / "sahayak_sheetcalc.py",
            "/opt/sahayak/sahayak_sheetcalc.py",
        ),
    )


def _ship_sandbox_scripts(sandbox: Any) -> None:
    """Refresh /opt/sahayak scripts from the deployed app so checkpoints never go stale.

    Older checkpoints baked these files at creation time; shipping the current
    versions on every run keeps the validator/proxy contract in lock-step with
    the app without requiring a checkpoint rebuild for script-only changes.
    Files absent from the image are skipped (checkpoint copies still apply).
    """

    for source, target in _sandbox_script_sources():
        if source.is_file():
            _ship_file_to_sandbox(sandbox, source, target)


def _copy_session_logs(sandbox_results: Path, results_dir: Path, slug: str) -> None:
    """Copy the redacted session logs (stdout/stderr/command JSON) to the host.

    ``_sessions/<slug>/stderr.txt`` inside the Sandbox holds the hermes stderr
    that explains zero-token/exit-1 first-call failures; without this copy it
    is destroyed together with the Sandbox (production evidence: task
    task-1365d871ed91a2d5). Bounded: skipped when the tree exceeds 8 MB.
    """

    source = Path(sandbox_results) / SESSIONS_DIRNAME / slug
    if not source.is_dir():
        return
    total = sum(p.stat().st_size for p in source.rglob("*") if p.is_file())
    if total > 8 * 1024 * 1024:
        return
    destination = Path(results_dir) / SESSIONS_DIRNAME / slug
    destination.mkdir(parents=True, exist_ok=True)
    for path in source.rglob("*"):
        if path.is_file():
            target = destination / path.relative_to(source)
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)


def _encode_seed_dir(seed_dir: Path | None) -> str:
    """Encode verified checkpoint files for the ephemeral Sandbox bootstrap."""
    if seed_dir is None:
        return ""
    if not seed_dir.is_absolute() or seed_dir.is_symlink() or not seed_dir.is_dir():
        raise ValueError("seed directory must be an existing absolute real directory")
    buffer = io.BytesIO()
    total = 0
    with tarfile.open(fileobj=buffer, mode="w:gz") as archive:
        for path in sorted(seed_dir.rglob("*")):
            if path.is_symlink() or not path.is_file():
                continue
            relative = path.relative_to(seed_dir)
            data = path.read_bytes()
            total += len(data)
            if total > 2 * 1024 * 1024:
                raise ValueError("checkpoint seed exceeds the bounded sync size")
            info = tarfile.TarInfo(relative.as_posix())
            info.size = len(data)
            info.mtime = 0
            archive.addfile(info, io.BytesIO(data))
    encoded = base64.b64encode(buffer.getvalue()).decode("ascii")
    if len(encoded) > 4_000_000:
        raise ValueError("encoded checkpoint seed exceeds the Sandbox env limit")
    return encoded


def _safe_extract(encoded: str, target: Path) -> None:
    raw = base64.b64decode(encoded, validate=True)
    if len(raw) > 48 * 1024 * 1024:
        raise ValueError("Sandbox artifact archive exceeds size bound")
    root = target.resolve()
    total = 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive.getmembers():
            if not (member.isfile() or member.isdir()):
                raise ValueError("Sandbox archive contains a link/special entry")
            name = member.name.lstrip("./")
            if not name or name.startswith("/") or ".." in Path(name).parts:
                raise ValueError("Sandbox archive contains an unsafe path")
            destination = (root / name).resolve()
            if destination != root and root not in destination.parents:
                raise ValueError("Sandbox archive escapes the staging directory")
            total += int(member.size)
            if total > 64 * 1024 * 1024:
                raise ValueError("Sandbox archive exceeds uncompressed bound")
            if member.isdir():
                destination.mkdir(parents=True, exist_ok=True)
                continue
            destination.parent.mkdir(parents=True, exist_ok=True)
            extracted = archive.extractfile(member)
            if extracted is None:
                raise ValueError("Sandbox archive entry is unreadable")
            with destination.open("wb") as handle:
                shutil.copyfileobj(extracted, handle)


def _rewrite_manifest(manifest_path: Path, task_dir: Path, sandbox_root: str, slug: str) -> None:
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    prefix = f"{sandbox_root.rstrip('/')}/"
    artifacts = payload.get("artifacts")
    if isinstance(artifacts, list):
        for entry in artifacts:
            if not isinstance(entry, dict) or not isinstance(entry.get("path"), str):
                raise ValueError("runner manifest artifact is invalid")
            raw_text = entry["path"]
            # Manifest paths are Linux Sandbox paths; do not use host Path
            # semantics (Windows treats /workspace as relative and rewrites /).
            if not isinstance(raw_text, str) or not raw_text.startswith("/"):
                raise ValueError("runner manifest artifact path must be absolute")
            normalized = raw_text
            if not normalized.startswith(prefix):
                raise ValueError("runner manifest artifact escaped Sandbox results")
            rel = normalized[len(prefix) :]
            rel_parts = tuple(part for part in rel.split("/") if part)
            if not rel_parts or any(part in {".", ".."} for part in rel_parts):
                raise ValueError("runner manifest artifact path is unsafe")
            local_path = (task_dir / Path(*rel_parts)).resolve()
            if task_dir.resolve() not in local_path.parents or not local_path.is_file():
                raise ValueError("sandbox artifact was not returned")
            declared_size = entry.get("size")
            declared_sha = entry.get("sha256")
            if (
                not isinstance(declared_size, int)
                or isinstance(declared_size, bool)
                or declared_size < 0
                or not isinstance(declared_sha, str)
                or not _SHA256_RE.fullmatch(declared_sha)
            ):
                raise ValueError("runner manifest artifact size/hash is invalid")
            if local_path.stat().st_size != declared_size:
                raise ValueError("sandbox artifact size does not match manifest")
            if _sha256_file(local_path) != declared_sha:
                raise ValueError("sandbox artifact SHA-256 does not match manifest")
            entry["path"] = str(local_path)
    temporary = manifest_path.with_name(f".{manifest_path.name}.tmp")
    temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
    os.replace(temporary, manifest_path)


def _merge_skills(source: Path, target: Path) -> None:
    if not source.is_dir():
        return
    target.mkdir(parents=True, exist_ok=True)
    bundled_names = _bundled_skill_names(source) | _bundled_skill_names(target)
    for path in sorted(source.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(source)
        if ".." in rel.parts or _is_bundled_skill(rel, bundled_names):
            continue
        destination = (target / rel).resolve()
        if target.resolve() not in destination.parents:
            continue
        destination.parent.mkdir(parents=True, exist_ok=True)
        temporary = destination.with_name(f".{destination.name}.sandbox-tmp")
        shutil.copy2(path, temporary)
        os.replace(temporary, destination)


def _parse_archive(stdout: str) -> tuple[int, str]:
    result_rc = 2
    for raw in stdout.splitlines():
        line = raw.strip()
        if line.startswith(RESULT_MARKER):
            try:
                info = json.loads(line[len(RESULT_MARKER) :])
                result_rc = int(info.get("rc", 2))
            except (ValueError, TypeError):
                result_rc = 2
    begin = stdout.find(ARCHIVE_BEGIN)
    end = stdout.find(ARCHIVE_END)
    if begin == -1 or end == -1 or end <= begin:
        if result_rc != 0:
            return result_rc, ""
        raise ValueError("Sandbox returned no artifact archive")
    encoded = "".join(stdout[begin + len(ARCHIVE_BEGIN) : end].split())
    if not encoded:
        if result_rc != 0:
            return result_rc, ""
        raise ValueError("Sandbox returned an empty artifact archive")
    return result_rc, encoded


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description="Railway Sandbox task runner")
    parser.add_argument("--custom-prompt", required=True)
    parser.add_argument("--task-slug", required=True)
    parser.add_argument("--results-dir", required=True, type=Path)
    parser.add_argument("--token-file", required=True, type=Path)
    parser.add_argument("--model", required=True)
    parser.add_argument("--timeout", type=int, default=900)
    parser.add_argument("--ledger", type=Path, default=None)
    parser.add_argument("--network", default="bridge")
    parser.add_argument("--bridge-url", default="")
    parser.add_argument("--research-proxy", default="")
    parser.add_argument("--skills-dir", type=Path, default=None)
    parser.add_argument("--seed-dir", type=Path, default=None)
    parser.add_argument("--image", default="hermes-worker:zk4417-browser")
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    signal.signal(signal.SIGTERM, _handle_sigterm)
    try:
        slug = _validate_task_slug(args.task_slug)
    except ValueError:
        print("sahayak-sandbox-task: invalid task slug", file=sys.stderr)
        return 2
    if not args.results_dir.is_absolute() or args.results_dir.is_symlink():
        print("sahayak-sandbox-task: results directory must be absolute and real", file=sys.stderr)
        return 2
    if (
        not args.token_file.is_absolute()
        or args.token_file.is_symlink()
        or not args.token_file.is_file()
    ):
        print("sahayak-sandbox-task: worker token file unavailable", file=sys.stderr)
        return 2
    if args.network != "bridge":
        print("sahayak-sandbox-task: requires the bridge worker network", file=sys.stderr)
        return 2
    research_proxy_url = ""
    if args.research_proxy.strip():
        try:
            research_proxy_url = validate_research_proxy_url(args.research_proxy)
        except SandboxError:
            print("sahayak-sandbox-task: research proxy URL is invalid", file=sys.stderr)
            return 2
    raw_control = os.environ.get("SAHAYAK_TASK_CONTROL_FILE", "").strip()
    control_path = Path(raw_control) if raw_control else None
    if control_path is not None and (
        not control_path.is_absolute()
        or control_path.is_symlink()
        or not control_path.resolve().is_relative_to(args.results_dir.resolve())
    ):
        print("sahayak-sandbox-task: control file path is unsafe", file=sys.stderr)
        return 2
    try:
        bridge_url = validate_bridge_url(args.bridge_url)
    except SandboxError:
        print("sahayak-sandbox-task: private bridge URL is invalid", file=sys.stderr)
        return 2
    if args.model != "sahayak-qwen37-flash":
        print("sahayak-sandbox-task: model must be sahayak-qwen37-flash", file=sys.stderr)
        return 2
    token = args.token_file.read_text(encoding="utf-8").strip()
    if not token:
        print("sahayak-sandbox-task: worker token file is empty", file=sys.stderr)
        return 2
    checkpoint = os.environ.get("SAHAYAK_SANDBOX_CHECKPOINT", DEFAULT_CHECKPOINT).strip()
    project = (
        os.environ.get("SAHAYAK_RAILWAY_PROJECT_ID") or os.environ.get("RAILWAY_PROJECT_ID") or ""
    ).strip()
    environment = (
        os.environ.get("SAHAYAK_RAILWAY_ENVIRONMENT_ID")
        or os.environ.get("RAILWAY_ENVIRONMENT_ID")
        or ""
    ).strip()
    if not project or not environment:
        print("sahayak-sandbox-task: Railway project/environment IDs are required", file=sys.stderr)
        return 2
    try:
        skills_encoded = _encode_skills_dir(args.skills_dir)
        seed_encoded = _encode_seed_dir(args.seed_dir)
    except (OSError, ValueError) as exc:
        print(f"sahayak-sandbox-task: {type(exc).__name__}", file=sys.stderr)
        return 2
    bootstrap: dict[str, str] = {
        "SAHAYAK_BRIDGE_URL": bridge_url,
        "SAHAYAK_BRIDGE_MODEL": args.model,
        "SAHAYAK_BRIDGE_TOKEN": token,
        "SAHAYAK_BRIDGE_MAX_OUTPUT": os.environ.get("SAHAYAK_BRIDGE_MAX_OUTPUT", "16384").strip()
        or "16384",
        "SAHAYAK_TASK_RESULTS_DIR": "/workspace/results",
        "SAHAYAK_TASK_SKILLS_DIR": "/workspace/skills",
        "SAHAYAK_TASK_RUN_ID": slug,
        "SAHAYAK_TASK_PROMPT_B64": base64.b64encode(args.custom_prompt.encode("utf-8")).decode(
            "ascii"
        ),
        "SAHAYAK_TASK_TIMEOUT": str(int(args.timeout)),
    }
    if seed_encoded:
        bootstrap["SAHAYAK_TASK_SEED_B64"] = seed_encoded
    if research_proxy_url:
        # Controlled public-web egress for the worker (python + Chromium);
        # private bridge traffic stays direct through NO_PROXY.
        bootstrap["SAHAYAK_RESEARCH_PROXY_URL"] = research_proxy_url
    # NOTE: skills deliberately do NOT travel in the env-file — Railway
    # Sandboxes refuse to start a shell session when the bootstrap env file
    # exceeds a platform size limit (~750-792 KB encoded observed). Skills
    # ship via chunked exec inside the session (_ship_skills_to_sandbox).
    if _is_true(os.environ.get("SAHAYAK_SANDBOX_DRY_RUN")):
        bootstrap["SAHAYAK_TASK_DRY_RUN"] = "1"
    # Owner-approved worker runtime knobs (2026-12-20): the process limit is
    # raised to the minimum reliable level for research-grade Chromium use and
    # the worker may run reviewed tools unattended inside its isolated
    # container. Both are validated again by the bootstrap contract.
    if os.environ.get("SAHAYAK_WORKER_PIDS_LIMIT", "").strip():
        bootstrap["SAHAYAK_WORKER_PIDS_LIMIT"] = os.environ["SAHAYAK_WORKER_PIDS_LIMIT"].strip()
    if os.environ.get("SAHAYAK_WORKER_UNATTENDED", "").strip():
        bootstrap["SAHAYAK_WORKER_UNATTENDED"] = os.environ["SAHAYAK_WORKER_UNATTENDED"].strip()
    if os.environ.get("SAHAYAK_WORKER_MAX_TURNS", "").strip():
        bootstrap["SAHAYAK_WORKER_MAX_TURNS"] = os.environ["SAHAYAK_WORKER_MAX_TURNS"].strip()
    # The task runner forwards the owner-authorized, credential-free provider
    # fingerprint through the scoped Sandbox bootstrap only when all three
    # values are present; the in-Sandbox bridge forwarder adds them to chat
    # completions so the task remains pinned across provider re-selection.
    for snapshot_name in (
        "SAHAYAK_TASK_SELECTION_ID",
        "SAHAYAK_TASK_PROVIDER_VERSION",
        "SAHAYAK_TASK_PROVIDER_CONFIG_HASH",
    ):
        snapshot_value = os.environ.get(snapshot_name, "").strip()
        if snapshot_value:
            bootstrap[snapshot_name] = snapshot_value
    args.results_dir.mkdir(parents=True, exist_ok=True)
    ephemeral_dir = Path("/run/sahayak")
    env_parent = (
        str(ephemeral_dir) if ephemeral_dir.is_dir() and os.access(ephemeral_dir, os.W_OK) else None
    )
    env_root = Path(tempfile.mkdtemp(prefix=".sandbox-env-", dir=env_parent))
    env_file = env_root / "bootstrap.env"
    try:
        env_file.write_text(
            "".join(f"{key}={value}\n" for key, value in bootstrap.items()),
            encoding="utf-8",
        )
        os.chmod(env_file, 0o600)
        parse_bootstrap_env_file(env_file)
        runner = RailwaySandboxRunner(
            executable=os.environ.get("RAILWAY_CLI", "railway"),
            project=project,
            environment=environment,
            lock_path=args.results_dir / ".railway-sandbox.lock",
        )
        with runner.session(
            checkpoint=checkpoint,
            env_file=env_file,
            idle_timeout_minutes=5,
            private_network=True,
        ) as sandbox:
            # Skills travel over exec (chunked), never in the env-file: the
            # Sandbox cannot start a shell session with a large bootstrap env.
            _ship_skills_to_sandbox(sandbox, skills_encoded)
            _ship_sandbox_scripts(sandbox)
            _write_control(control_path, sandbox.sandbox_id)
            stdout = sandbox.exec(
                ["python3", "/opt/sahayak/sandbox_checkpoint_task.py"],
                timeout_seconds=int(args.timeout) + 90,
                allow_nonzero=True,
            )
            # Keep extraction inside the session lock so concurrent invocations
            # for the same slug cannot race destination removal/copy.
            inner_rc, encoded_archive = _parse_archive(stdout)
            if not encoded_archive:
                print(
                    f"sahayak-sandbox-task: worker returned status {inner_rc}",
                    file=sys.stderr,
                )
                return inner_rc if 1 <= inner_rc <= 255 else 1
            staging = Path(tempfile.mkdtemp(prefix=".sandbox-out-", dir=str(args.results_dir)))
            try:
                _safe_extract(encoded_archive, staging)
                sandbox_results = staging / "results"
                source_task = sandbox_results / slug
                if not source_task.is_dir():
                    raise ValueError("Sandbox did not return the task result directory")
                destination_task = args.results_dir / slug
                if destination_task.exists():
                    shutil.rmtree(destination_task)
                shutil.copytree(source_task, destination_task)
                manifest_path = destination_task / "manifest.json"
                if not manifest_path.is_file():
                    raise ValueError("Sandbox returned no task manifest")
                _rewrite_manifest(
                    manifest_path,
                    destination_task,
                    f"/workspace/results/{slug}",
                    slug,
                )
                if args.skills_dir is not None:
                    _merge_skills(staging / "skills", args.skills_dir)
                    _copy_session_logs(staging / "results", args.results_dir, slug)
            finally:
                shutil.rmtree(staging, ignore_errors=True)
    except SandboxError as exc:
        print(f"sahayak-sandbox-task: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2
    except (OSError, ValueError, tarfile.TarError) as exc:
        print(
            f"sahayak-sandbox-task: result transfer failed ({type(exc).__name__})", file=sys.stderr
        )
        return 2
    finally:
        if control_path is not None:
            control_path.unlink(missing_ok=True)
        shutil.rmtree(env_root, ignore_errors=True)
    if inner_rc != 0:
        print(f"sahayak-sandbox-task: worker returned status {inner_rc}", file=sys.stderr)
        return inner_rc if 1 <= inner_rc <= 255 else 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
