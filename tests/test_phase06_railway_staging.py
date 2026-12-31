"""Reproducible safe staging tests for Railway local uploads."""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parents[1]


def _load_prepare() -> ModuleType:
    path = ROOT / "deploy" / "railway" / "prepare_staging.py"
    spec = importlib.util.spec_from_file_location("prepare_staging_test", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


prepare_staging = _load_prepare()


def test_staging_root_dockerfile_is_railway_image_and_no_secrets_or_runtime_state(
    tmp_path: Path,
) -> None:
    destination = tmp_path / "railway-stage"
    result = prepare_staging.prepare(ROOT, destination)
    assert Path(result["destination"]) == destination.resolve()
    assert result["file_count"] > 100
    assert (destination / "Dockerfile").read_bytes() == (ROOT / "Dockerfile.railway").read_bytes()
    staged_toml = (destination / "railway.toml").read_text(encoding="utf-8")
    assert 'dockerfilePath = "Dockerfile"' in staged_toml
    assert "Dockerfile.railway" not in staged_toml
    assert (
        hashlib.sha256((destination / "Dockerfile").read_bytes()).hexdigest()
        == (result["dockerfile_sha256"])
    )
    assert (destination / ".railway-staging").is_file()
    assert not (destination / "benchmarks/cloud").exists()
    staged_acceptance = destination / "deploy/phase05-acceptance"
    assert staged_acceptance.is_dir()
    assert {path.name for path in staged_acceptance.iterdir() if path.is_file()} == {
        "run_acceptance.py",
        "sahayak_workbook.py",
        "sahayak_sheetcalc.py",
    }
    assert not (destination / ".env").exists()
    for packaged in (
        "core/security/pinned_http.py",
        "core/models/provider_registry.py",
        "core/models/provider_repository.py",
        "core/models/provider_runtime.py",
        "core/model_bridge.py",
        "core/hermes_adapter.py",
        "apps/hermes_integration.py",
        "deploy/cloud/hermes/bridge-proxy/bridge_proxy.py",
        "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/__init__.py",
        "deploy/hermes-phase05/plugins/model-providers/sahayak-bridge/plugin.yaml",
    ):
        assert (destination / packaged).is_file()
    for path in destination.rglob("*"):
        if path.is_file():
            assert path.suffix.lower() not in {".db", ".sqlite", ".token", ".key", ".pem"}
            assert path.name not in {".env", ".env.bench", "docker-compose.yml"}


def test_staging_refuses_destination_inside_source_and_unowned_replace(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="outside"):
        prepare_staging.prepare(ROOT, ROOT / "deploy" / "staged")
    existing = tmp_path / "existing"
    existing.mkdir()
    (existing / "important").write_text("keep", encoding="utf-8")
    with pytest.raises(ValueError, match="already exists"):
        prepare_staging.prepare(ROOT, existing)
    with pytest.raises(ValueError, match="not created by this script"):
        prepare_staging.prepare(ROOT, existing, replace=True)
    assert (existing / "important").read_text(encoding="utf-8") == "keep"


def test_root_initialization_is_narrow_symlink_safe_and_drops_privileges() -> None:
    dockerfile = (ROOT / "Dockerfile.railway").read_text(encoding="utf-8")
    entrypoint = (ROOT / "deploy" / "railway" / "entrypoint.sh").read_text(encoding="utf-8")
    dockerignore = (ROOT / ".dockerignore").read_text(encoding="utf-8")
    assert "USER root" in dockerfile
    assert "util-linux" in dockerfile and "findutils" in dockerfile
    assert 'if [ "$DATA_ROOT" != "/data/sahayak" ]; then' in entrypoint
    assert 'find -P "$DATA_ROOT" -xdev -mindepth 1 ! -type l' in entrypoint
    assert "exec setpriv --reuid=10001 --regid=10001 --clear-groups" in entrypoint
    assert "chown -R" not in entrypoint
    for line in (
        "benchmarks/cloud/",
        "benchmarks/hermes/*budget*.json",
        "benchmarks/hermes/*budget*.lock",
        # Since c6e2a4c the runner script ships into the image (per-run script
        # staging reads it from disk), so only the rest of the folder is ignored.
        "deploy/phase05-acceptance/*",
        "!deploy/phase05-acceptance/run_acceptance.py",
        "deploy/hermes-phase05/",
    ):
        assert line in dockerignore.splitlines()
