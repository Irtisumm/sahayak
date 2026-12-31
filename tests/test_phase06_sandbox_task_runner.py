"""Offline tests for Sandbox task runner manifest/archive handling."""

from __future__ import annotations

import base64
import hashlib
import importlib.util
import io
import json
import sys
import tarfile
from pathlib import Path
from types import ModuleType

import pytest

from core.hermes_runtime.railway_sandbox import (
    SandboxConfigError,
    validate_bootstrap_env,
)

ROOT = Path(__file__).resolve().parents[1]


def _load_module(name: str, relative_path: str) -> ModuleType:
    path = ROOT / relative_path
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_runner() -> ModuleType:
    return _load_module(
        "railway_sandbox_task_runner_test", "scripts/railway_sandbox_task_runner.py"
    )


runner = _load_runner()
checkpoint_task = _load_module(
    "sandbox_checkpoint_task_test", "deploy/railway/sandbox_checkpoint_task.py"
)


def test_snapshot_injector_adds_exact_task_fingerprint():
    body = json.dumps({"model": "sahayak-qwen37-flash", "messages": []}).encode()
    request = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Host: localhost\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    updated = checkpoint_task._inject_provider_snapshot(
        request,
        selection_id="provider-b",
        version=3,
        config_hash="a" * 64,
    )
    header, _, updated_body = updated.partition(b"\r\n\r\n")
    payload = json.loads(updated_body)
    assert payload["selection_id"] == "provider-b"
    assert payload["selection_version"] == 3
    assert payload["selection_config_hash"] == "a" * 64
    assert f"Content-Length: {len(updated_body)}".encode() in header


def test_snapshot_injector_rejects_attempted_provider_override():
    body = json.dumps({"selection_id": "provider-a"}).encode()
    request = (
        b"POST /v1/chat/completions HTTP/1.1\r\n"
        b"Content-Length: " + str(len(body)).encode() + b"\r\n\r\n" + body
    )
    with pytest.raises(ValueError, match="override provider selection"):
        checkpoint_task._inject_provider_snapshot(
            request,
            selection_id="provider-b",
            version=3,
            config_hash="a" * 64,
        )


def test_manifest_artifact_paths_rewrite_to_local_extracted_files(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-slug"
    task_dir.mkdir()
    artifact = task_dir / "result.txt"
    artifact.write_text("hello", encoding="utf-8")
    digest = hashlib.sha256(b"hello").hexdigest()
    manifest = task_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "ok": True,
                "summary": "",
                "artifacts": [
                    {
                        "path": "/workspace/results/task-slug/result.txt",
                        "size": 5,
                        "sha256": digest,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    runner._rewrite_manifest(manifest, task_dir, "/workspace/results/task-slug", "task-slug")
    rewritten = json.loads(manifest.read_text(encoding="utf-8"))
    returned = Path(rewritten["artifacts"][0]["path"])
    assert returned == artifact.resolve()
    assert returned.is_file()


@pytest.mark.parametrize(
    "path_value",
    [
        "/workspace/results/task-slug/../escape.txt",
        "/workspace/results/other/result.txt",
        "relative/result.txt",
        "/workspace/results/task-slug/missing.txt",
    ],
)
def test_manifest_artifact_paths_refuse_escape_or_missing(tmp_path: Path, path_value: str) -> None:
    task_dir = tmp_path / "task-slug"
    task_dir.mkdir()
    manifest = task_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "ok": True,
                "summary": "",
                "artifacts": [{"path": path_value, "size": 1, "sha256": "0" * 64}],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        runner._rewrite_manifest(manifest, task_dir, "/workspace/results/task-slug", "task-slug")


@pytest.mark.parametrize(
    ("size", "digest"),
    [
        (5, "0" * 64),
        (6, hashlib.sha256(b"hello").hexdigest()),
        (5, "x"),
    ],
)
def test_manifest_artifact_refuses_wrong_size_or_digest(
    tmp_path: Path, size: int, digest: str
) -> None:
    task_dir = tmp_path / "task-slug"
    task_dir.mkdir()
    (task_dir / "result.txt").write_text("hello", encoding="utf-8")
    manifest = task_dir / "manifest.json"
    manifest.write_text(
        json.dumps(
            {
                "ok": True,
                "summary": "",
                "artifacts": [
                    {
                        "path": "/workspace/results/task-slug/result.txt",
                        "size": size,
                        "sha256": digest,
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(ValueError):
        runner._rewrite_manifest(manifest, task_dir, "/workspace/results/task-slug", "task-slug")


@pytest.mark.parametrize("slug", ["../escape", "..", "a/b", "a\\b", "", "a..b"])
def test_task_slug_validation_rejects_traversal(slug: str) -> None:
    with pytest.raises(ValueError):
        runner._validate_task_slug(slug)


def test_archive_parser_extracts_marker_status_and_base64() -> None:
    encoded = base64.b64encode(b"synthetic").decode()
    stdout = (
        "log line\n"
        + runner.RESULT_MARKER
        + '{"rc": 0}\n'
        + runner.ARCHIVE_BEGIN
        + "\n"
        + encoded
        + "\n"
        + runner.ARCHIVE_END
        + "\n"
    )
    rc, archive = runner._parse_archive(stdout)
    assert rc == 0
    assert base64.b64decode(archive) == b"synthetic"


def test_archive_parser_rejects_missing_archive() -> None:
    with pytest.raises(ValueError):
        runner._parse_archive(runner.RESULT_MARKER + '{"rc": 0}\n')


def test_seed_archive_is_bounded_and_round_trips(tmp_path: Path) -> None:
    seed = tmp_path / "seed"
    seed.mkdir()
    (seed / "result.txt").write_text("source artifact", encoding="utf-8")
    (seed / "checkpoint.json").write_text("{}", encoding="utf-8")
    assert runner._encode_seed_dir(None) == ""
    encoded = runner._encode_seed_dir(seed)
    raw = base64.b64decode(encoded)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        assert sorted(archive.getnames()) == ["checkpoint.json", "result.txt"]
    staging = tmp_path / "staging"
    runner._safe_extract(encoded, staging)
    assert (staging / "result.txt").read_text(encoding="utf-8") == "source artifact"


def test_skills_archive_is_safe_and_merge_preserves_existing(tmp_path: Path) -> None:
    source_skills = tmp_path / "source-skills"
    source_skills.mkdir()
    (source_skills / "learned.md").write_text("new skill", encoding="utf-8")
    encoded = runner._encode_skills_dir(source_skills)
    raw = base64.b64decode(encoded)
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        assert archive.getnames() == ["learned.md"]

    staging = tmp_path / "staging"
    staging.mkdir()
    runner._safe_extract(encoded, staging / "skills")
    local = tmp_path / "local-skills"
    local.mkdir()
    (local / "existing.md").write_text("keep", encoding="utf-8")
    runner._merge_skills(staging / "skills", local)
    assert (local / "existing.md").read_text(encoding="utf-8") == "keep"
    assert (local / "learned.md").read_text(encoding="utf-8") == "new skill"


def test_bootstrap_env_accepts_bounded_prompt_and_rejects_bad_base64() -> None:
    base = {
        "SAHAYAK_BRIDGE_URL": "http://sahayak.railway.internal:8791/v1",
        "SAHAYAK_BRIDGE_MODEL": "sahayak-qwen37-flash",
        "SAHAYAK_BRIDGE_TOKEN": "A" * 32,
    }
    prompt = base64.b64encode(b"Summarize notes.").decode()
    cleaned = validate_bootstrap_env(
        {
            **base,
            "SAHAYAK_TASK_PROMPT_B64": prompt,
            "SAHAYAK_TASK_TIMEOUT": "120",
            "SAHAYAK_TASK_DRY_RUN": "0",
        }
    )
    assert cleaned["SAHAYAK_TASK_TIMEOUT"] == "120"
    snapshot_env = validate_bootstrap_env(
        {
            **base,
            "SAHAYAK_TASK_SELECTION_ID": "provider-b",
            "SAHAYAK_TASK_PROVIDER_VERSION": "3",
            "SAHAYAK_TASK_PROVIDER_CONFIG_HASH": "a" * 64,
        }
    )
    assert snapshot_env["SAHAYAK_TASK_SELECTION_ID"] == "provider-b"
    with pytest.raises(SandboxConfigError, match="supplied together"):
        validate_bootstrap_env({**base, "SAHAYAK_TASK_SELECTION_ID": "provider-b"})
    seeded = validate_bootstrap_env(
        {**base, "SAHAYAK_TASK_SEED_B64": base64.b64encode(b"synthetic-tar").decode()}
    )
    assert seeded["SAHAYAK_TASK_SEED_B64"]
    with pytest.raises(SandboxConfigError):
        validate_bootstrap_env({**base, "SAHAYAK_TASK_SEED_B64": "not-base64"})
    with pytest.raises(SandboxConfigError):
        validate_bootstrap_env({**base, "SAHAYAK_TASK_PROMPT_B64": "not-base64"})
    with pytest.raises(SandboxConfigError):
        validate_bootstrap_env({**base, "SAHAYAK_TASK_TIMEOUT": "9999"})
    with pytest.raises(SandboxConfigError):
        validate_bootstrap_env(
            {**base, "SAHAYAK_TASK_PROMPT_B64": "!!!", "TOKEN_HARBOR_API_KEY": "x"}
        )


class _RecordingSandbox:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    def exec(self, argv: list[str], **_kwargs: object) -> str:
        self.calls.append(list(argv))
        return ""


def test_ship_file_to_sandbox_chunks_base64_and_reassembles(tmp_path: Path) -> None:
    payload = bytes(range(256)) * 400  # 102,400 bytes → ~136 KB base64 → 5 chunks
    source = tmp_path / "run_acceptance.py"
    source.write_bytes(payload)
    sandbox = _RecordingSandbox()
    runner._ship_file_to_sandbox(sandbox, source, "/opt/sahayak/run_acceptance.py")
    assert len(sandbox.calls) == 1 + 5 + 1
    import re as _re

    parts = [
        match.group(1)
        for call in sandbox.calls
        if (match := _re.match(r"printf '%s' '([^']*)' >>", call[-1]))
    ]
    joined = "".join(parts)
    assert base64.b64decode(joined) == payload
    final = sandbox.calls[-1][-1]
    assert "base64 -d /tmp/.run_acceptance.py.b64 > /opt/sahayak/run_acceptance.py.tmp" in final
    assert "mv /opt/sahayak/run_acceptance.py.tmp /opt/sahayak/run_acceptance.py" in final


def test_sandbox_script_sources_point_at_deployed_scripts() -> None:
    sources = runner._sandbox_script_sources()
    targets = {target for _source, target in sources}
    assert targets == {
        "/opt/sahayak/sandbox_checkpoint_task.py",
        "/opt/sahayak/run_acceptance.py",
        "/opt/sahayak/sahayak_workbook.py",
        "/opt/sahayak/sahayak_sheetcalc.py",
    }
    for source, _target in sources:
        assert source.name in {
            "sandbox_checkpoint_task.py",
            "run_acceptance.py",
            "sahayak_workbook.py",
            "sahayak_sheetcalc.py",
        }
