"""Optional integration helper + operator CLI for R2 task artifacts.

When disabled (the default), :func:`persist_task_artifacts` returns ``None``
without importing an SDK, reading credentials, or contacting a provider. The
accepted local artifacts and claim-based Telegram outbox are untouched: this
helper only archives/restores files and the accepted task manifest contract.

Recommended coordinator wiring (after review, in ``apps/agent_tasks.py``)::

    from apps.cloud_artifacts import persist_task_artifacts, config_from_settings
    from core.cloud.errors import CloudArtifactError, safe_log_fields

    # After the accepted manifest is validated and the accepted Telegram
    # payloads are durably enqueued; never gate or alter that delivery.
    try:
        await persist_task_artifacts(
            config.results_dir / slug,
            config=config_from_settings(deps.settings),
        )
    except CloudArtifactError as exc:
        log.warning("agent_task.r2_archive_failed", task_slug=slug, **safe_log_fields(exc))
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path

from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import CloudArtifactError, R2ConfigurationError, safe_log_fields
from core.cloud.s3_transport import create_boto3_transport
from core.cloud.store import R2ArtifactStore, Sleep
from core.cloud.task_archive import (
    PersistResult,
    RestoreResult,
    TaskArtifactArchive,
    VerifyResult,
)
from core.cloud.transport import ObjectTransport

__all__ = [
    "config_from_env",
    "config_from_settings",
    "error_log_fields",
    "persist_task_artifacts",
    "r2_enabled",
    "restore_task_artifacts",
    "verify_task_artifacts",
]

error_log_fields = safe_log_fields


def config_from_env(environ: Mapping[str, str] | None = None) -> R2ArtifactConfig:
    """Read validated R2 settings from process environment or an explicit map."""

    return R2ArtifactConfig.from_env(environ)


def config_from_settings(settings: object) -> R2ArtifactConfig:
    """Read ``sahayak_r2_*`` fields from application Settings after wiring."""

    return R2ArtifactConfig.from_settings(settings)


def r2_enabled(config: R2ArtifactConfig | None = None) -> bool:
    """Return whether R2 storage is enabled without importing an SDK."""

    selected = config if config is not None else R2ArtifactConfig.from_env()
    return selected.enabled


def _resolve_archive(
    *,
    config: R2ArtifactConfig | None,
    transport: ObjectTransport | None,
    store: R2ArtifactStore | None,
    sleep: Sleep | None,
    require_enabled: bool,
) -> TaskArtifactArchive | None:
    if store is not None:
        if not store.enabled:
            if require_enabled:
                raise R2ConfigurationError("R2 artifact storage is disabled")
            return None
        return TaskArtifactArchive(store)
    selected = config if config is not None else R2ArtifactConfig.from_env()
    if not selected.enabled:
        if require_enabled:
            raise R2ConfigurationError("R2 artifact storage is disabled")
        return None
    actual_transport = transport if transport is not None else create_boto3_transport(selected)
    return TaskArtifactArchive(R2ArtifactStore(selected, actual_transport, sleep=sleep))


async def persist_task_artifacts(
    task_dir: str | Path,
    *,
    config: R2ArtifactConfig | None = None,
    transport: ObjectTransport | None = None,
    store: R2ArtifactStore | None = None,
    sleep: Sleep | None = None,
) -> PersistResult | None:
    """Archive one task manifest + artifacts, or return ``None`` when disabled.

    When enabled, failures raise :class:`CloudArtifactError` (never a false
    success). Persistence is idempotent and safe to retry. Callers must not
    turn a failure into a Telegram delivery failure or change the accepted
    local files/outbox path.
    """

    archive = _resolve_archive(
        config=config,
        transport=transport,
        store=store,
        sleep=sleep,
        require_enabled=False,
    )
    if archive is None:
        return None
    return await archive.persist_task(task_dir)


async def restore_task_artifacts(
    task_slug: str,
    results_dir: str | Path,
    *,
    config: R2ArtifactConfig | None = None,
    transport: ObjectTransport | None = None,
    store: R2ArtifactStore | None = None,
    sleep: Sleep | None = None,
) -> RestoreResult:
    """Recover a task under ``results_dir`` after verifying every checksum."""

    archive = _resolve_archive(
        config=config,
        transport=transport,
        store=store,
        sleep=sleep,
        require_enabled=True,
    )
    assert archive is not None  # narrowed by require_enabled=True
    return await archive.restore_task(task_slug, results_dir)


async def verify_task_artifacts(
    task_slug: str,
    *,
    config: R2ArtifactConfig | None = None,
    transport: ObjectTransport | None = None,
    store: R2ArtifactStore | None = None,
    sleep: Sleep | None = None,
) -> VerifyResult:
    """Verify the remote manifest and every artifact without writing locally."""

    archive = _resolve_archive(
        config=config,
        transport=transport,
        store=store,
        sleep=sleep,
        require_enabled=True,
    )
    assert archive is not None  # narrowed by require_enabled=True
    return await archive.verify_task(task_slug)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m apps.cloud_artifacts",
        description=(
            "Optional R2/S3-compatible task artifact archival and recovery. "
            "Configuration is read only from SAHAYAK_R2_* environment variables; "
            "credentials are never accepted on the command line."
        ),
    )
    subparsers = parser.add_subparsers(dest="command", required=True)

    persist = subparsers.add_parser("persist", help="archive one task directory")
    persist.add_argument("--task-dir", type=Path, required=True)

    restore = subparsers.add_parser("restore", help="recover one task by slug")
    restore.add_argument("--task-slug", required=True)
    restore.add_argument("--results-dir", type=Path, required=True)

    verify = subparsers.add_parser("verify", help="verify remote task integrity")
    verify.add_argument("--task-slug", required=True)
    return parser


async def _run_command(args: argparse.Namespace) -> int:
    try:
        if args.command == "persist":
            persist_result = await persist_task_artifacts(args.task_dir)
            if persist_result is None:
                print("R2 artifact storage is disabled; nothing uploaded.")
                return 2
            print(
                f"Persisted task {persist_result.task_slug}: "
                f"{len(persist_result.artifacts)} artifact(s), "
                f"{persist_result.uploaded_artifacts} uploaded, "
                f"{persist_result.total_bytes} byte(s); "
                f"manifest {'already present' if persist_result.manifest_already_present else 'uploaded'}."
            )
            return 0
        if args.command == "restore":
            restore_result = await restore_task_artifacts(args.task_slug, args.results_dir)
            print(
                f"Restored task {restore_result.task_slug} to {restore_result.task_dir}: "
                f"{len(restore_result.artifacts)} artifact(s), "
                f"{restore_result.total_bytes} byte(s) checksum-verified."
            )
            return 0
        if args.command == "verify":
            verify_result = await verify_task_artifacts(args.task_slug)
            print(
                f"Verified task {verify_result.task_slug}: "
                f"{verify_result.artifacts} artifact(s), "
                f"{verify_result.total_bytes} byte(s) match the remote manifest."
            )
            return 0
    except CloudArtifactError as exc:
        print(
            f"R2 artifact operation failed [{exc.code}] {exc} "
            f"(attempts={exc.attempts}, ambiguous={str(exc.ambiguous).lower()}).",
            file=sys.stderr,
        )
        return 1
    except Exception as exc:
        # Never print raw exception text; it may contain provider details.
        print(
            f"R2 artifact operation failed [{type(exc).__name__}].",
            file=sys.stderr,
        )
        return 1
    return 1


def main(argv: Sequence[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    return asyncio.run(_run_command(args))


if __name__ == "__main__":
    raise SystemExit(main())
