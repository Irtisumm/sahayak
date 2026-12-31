#!/usr/bin/env python3
"""Prepare a safe local Railway upload context from the Phase 6 worktree.

Railway's local ``railway up`` does not reliably apply a custom
``build.dockerfilePath`` from ``railway.toml``; its builder defaults to the
root ``/Dockerfile``. The repository's root Dockerfile is the legacy API image.
This script creates an explicit upload-only staging directory whose root
``Dockerfile`` is ``Dockerfile.railway`` and copies only the runtime build
context (never tests, docs, credentials, databases, or runtime state).
"""

from __future__ import annotations

import argparse
import hashlib
import re
import shutil
import sys
from pathlib import Path

ROOT_FILES = (
    "pyproject.toml",
    "uv.lock",
    "README.md",
    "alembic.ini",
    ".dockerignore",
    "railway.toml",
)
SOURCE_DIRS = ("apps", "core", "migrations", "prompts", "scripts")
EXTRA_PATHS = (
    "deploy/railway/entrypoint.sh",
    "deploy/railway/sandbox_checkpoint_task.py",
    "deploy/phase05-acceptance/run_acceptance.py",
    "deploy/phase05-acceptance/sahayak_workbook.py",
    "deploy/phase05-acceptance/sahayak_sheetcalc.py",
    "deploy/cloud/hermes/bridge-proxy/bridge_proxy.py",
    "benchmarks/hermes/bridge_serve.py",
    "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/__init__.py",
    "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/plugin.yaml",
)
IGNORE = shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache", ".mypy_cache")


def prepare(source: Path, destination: Path, *, replace: bool = False) -> dict[str, object]:
    source = source.resolve(strict=True)
    destination = destination.expanduser().resolve(strict=False)
    if source == destination or source in destination.parents:
        raise ValueError("staging destination must be outside the source worktree")
    if destination.exists():
        if not replace:
            raise ValueError(
                "staging destination already exists; pass --replace for a script-owned stage"
            )
        if not (destination / ".railway-staging").is_file():
            raise ValueError("refusing to remove a directory not created by this script")
        shutil.rmtree(destination)
    destination.mkdir(parents=True)
    try:
        for name in ROOT_FILES:
            src = source / name
            if not src.is_file():
                raise ValueError(f"missing required source file: {name}")
            shutil.copy2(src, destination / name)
        dockerfile = (source / "Dockerfile.railway").read_bytes()
        (destination / "Dockerfile").write_bytes(dockerfile)
        staged_toml = destination / "railway.toml"
        toml_text = staged_toml.read_text(encoding="utf-8")
        toml_text = re.sub(
            r'(?m)^dockerfilePath\s*=\s*"Dockerfile\.railway"\s*$',
            'dockerfilePath = "Dockerfile"',
            toml_text,
        )
        if 'dockerfilePath = "Dockerfile"' not in toml_text:
            raise ValueError("staged railway.toml does not target the root Dockerfile")
        staged_toml.write_text(toml_text, encoding="utf-8")
        for name in SOURCE_DIRS:
            src = source / name
            if not src.is_dir():
                raise ValueError(f"missing required source directory: {name}")
            shutil.copytree(src, destination / name, ignore=IGNORE)
        for relative in EXTRA_PATHS:
            src = source / relative
            if not src.is_file():
                raise ValueError(f"missing required context file: {relative}")
            dst = destination / relative
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
        # Defense in depth: never upload credential/runtime files even if the
        # source worktree changes unexpectedly.
        for path in list(destination.rglob("*")):
            if not path.is_file():
                continue
            name = path.name
            if name in {".env", ".env.bench", "docker-compose.yml"} or (
                name.startswith(".env.") and name != ".env.example"
            ):
                path.unlink()
            elif path.suffix.lower() in {
                ".db",
                ".sqlite",
                ".token",
                ".key",
                ".pem",
                ".p12",
                ".pfx",
            }:
                path.unlink()
        for required in (
            "core/models/provider_registry.py",
            "core/models/provider_repository.py",
            "core/models/provider_runtime.py",
            "core/security/pinned_http.py",
            "core/model_bridge.py",
            "core/hermes_adapter.py",
            "apps/hermes_integration.py",
            "deploy/cloud/hermes/bridge-proxy/bridge_proxy.py",
            "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/__init__.py",
            "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/plugin.yaml",
        ):
            if not (destination / required).is_file():
                raise ValueError(f"staged package is missing required runtime file: {required}")
        (destination / ".railway-staging").write_text(
            "created by deploy/railway/prepare_staging.py\n", encoding="utf-8"
        )
        if (
            hashlib.sha256((destination / "Dockerfile").read_bytes()).digest()
            != hashlib.sha256(dockerfile).digest()
        ):
            raise ValueError("root Dockerfile does not match Dockerfile.railway")
        files = [p for p in destination.rglob("*") if p.is_file()]
        return {
            "destination": str(destination),
            "file_count": len(files),
            "total_bytes": sum(p.stat().st_size for p in files),
            "dockerfile_sha256": hashlib.sha256(dockerfile).hexdigest(),
        }
    except BaseException:
        shutil.rmtree(destination, ignore_errors=True)
        raise


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[2])
    parser.add_argument("--destination", type=Path, required=True)
    parser.add_argument("--replace", action="store_true")
    args = parser.parse_args(argv)
    try:
        result = prepare(args.source, args.destination, replace=args.replace)
    except (OSError, ValueError) as exc:
        print(f"railway-stage: {exc}", file=sys.stderr)
        return 2
    print(
        f"railway-stage: ready at {result['destination']} "
        f"({result['file_count']} files, {result['total_bytes']} bytes, "
        f"Dockerfile sha256={result['dockerfile_sha256']})"
    )
    print("Next: railway up . --path-as-root --service <trial-service> --detach --json")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
