"""Phase 06: optional R2/S3-compatible artifact storage (offline, deterministic).

No test creates a provider resource, reads real credentials/ledger files, or
makes a network call. All object I/O goes through an in-memory transport; the
optional SDK adapter is exercised only with injected fake clients/modules.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import shutil
import subprocess
import sys
import types
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import pytest
from structlog.testing import capture_logs

from apps.cloud_artifacts import (
    config_from_env,
    config_from_settings,
    persist_task_artifacts,
    restore_task_artifacts,
    verify_task_artifacts,
)
from core.cloud import s3_transport
from core.cloud.config import (
    DEFAULT_PREFIX,
    ENV_NAMES,
    HARD_MAX_ARTIFACT_BYTES,
    R2ArtifactConfig,
)
from core.cloud.errors import (
    ArtifactConflictError,
    ArtifactIntegrityError,
    ArtifactNotFoundError,
    ArtifactTooLargeError,
    CloudArtifactError,
    InvalidArtifactPathError,
    InvalidManifestError,
    InvalidObjectKeyError,
    R2ConfigurationError,
    RestoreTargetExistsError,
    SdkUnavailableError,
    StorageUnavailableError,
    UploadOutcomeUnknownError,
    safe_log_fields,
)
from core.cloud.keys import (
    artifact_key,
    local_artifact_path,
    task_manifest_key,
    validate_object_key,
    validate_prefix,
    validate_relative_path,
    validate_task_slug,
)
from core.cloud.s3_transport import Boto3S3Transport, create_boto3_transport
from core.cloud.store import R2ArtifactStore
from core.cloud.task_archive import (
    MANIFEST_CONTENT_TYPE,
    MANIFEST_NAME,
    REMOTE_MANIFEST_SCHEMA,
    TaskArtifactArchive,
)
from core.cloud.transport import ObjectInfo, ObjectPayload, ObjectTransportError

BUCKET = "sahayak-test-bucket"
SECRET = "r2-secret-value-must-never-leak-1234567890"
ACCESS = "access-key-must-never-leak-abc123"
REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _clear_r2_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)


@dataclass
class _Stored:
    data: bytes
    sha256: str | None
    content_type: str | None


class _FakeTransport:
    """In-memory transport with scripted failures; counts every call."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], _Stored] = {}
        self.calls: list[tuple[str, str]] = []
        self.puts: list[str] = []
        self.failures: dict[str, list[Any]] = {}

    def fail(self, operation: str, *actions: Any) -> None:
        self.failures.setdefault(operation, []).extend(actions)

    def tamper(self, bucket: str, key: str, data: bytes) -> None:
        self.objects[(bucket, key)].data = data

    def _next_failure(self, operation: str) -> Any:
        queue = self.failures.get(operation)
        if not queue:
            return None
        return queue.pop(0)

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        self.calls.append(("head", key))
        action = self._next_failure("head")
        if isinstance(action, Exception):
            raise action
        stored = self.objects.get((bucket, key))
        if stored is None:
            return None
        return ObjectInfo(
            size=len(stored.data),
            sha256=stored.sha256,
            content_type=stored.content_type,
        )

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        self.calls.append(("put", key))
        self.puts.append(key)
        action = self._next_failure("put")
        if isinstance(action, tuple) and action[0] == "apply_then_raise":
            self.objects[(bucket, key)] = _Stored(
                data=data, sha256=sha256, content_type=content_type
            )
            raise action[1]
        if isinstance(action, Exception):
            raise action
        self.objects[(bucket, key)] = _Stored(data=data, sha256=sha256, content_type=content_type)

    async def get(self, bucket: str, key: str, *, max_bytes: int) -> ObjectPayload | None:
        self.calls.append(("get", key))
        action = self._next_failure("get")
        if isinstance(action, Exception):
            raise action
        stored = self.objects.get((bucket, key))
        if stored is None:
            return None
        # Deliberately return the full object so the store's own bound is tested.
        return ObjectPayload(
            data=stored.data,
            size=len(stored.data),
            sha256=stored.sha256,
            content_type=stored.content_type,
        )


class _SleepRecorder:
    def __init__(self) -> None:
        self.delays: list[float] = []

    async def __call__(self, delay: float) -> None:
        self.delays.append(delay)


def _config(**overrides: Any) -> R2ArtifactConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "endpoint": "https://r2.example.invalid",
        "bucket": BUCKET,
        "prefix": DEFAULT_PREFIX,
        "region": "auto",
        "access_key_id": ACCESS,
        "secret_access_key": SECRET,
        "max_artifact_bytes": 1024 * 1024,
        "timeout_seconds": 5.0,
        "max_retries": 2,
        "retry_backoff_seconds": 0.25,
    }
    values.update(overrides)
    return R2ArtifactConfig(**values)


def _store(
    *,
    transport: _FakeTransport | None = None,
    sleep: _SleepRecorder | None = None,
    **config_overrides: Any,
) -> tuple[R2ArtifactStore, _FakeTransport, _SleepRecorder]:
    fake = transport if transport is not None else _FakeTransport()
    recorder = sleep if sleep is not None else _SleepRecorder()
    return (
        R2ArtifactStore(_config(**config_overrides), fake, sleep=recorder),
        fake,
        recorder,
    )


def _sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _make_task(
    results_root: Path,
    *,
    slug: str = "task-0123456789abcdef",
    artifacts: dict[str, bytes] | None = None,
    summary: str = "কাজ সম্পন্ন হয়েছে।",
    ok: bool = True,
    spend: dict[str, Any] | None = None,
) -> Path:
    task_dir = results_root / slug
    task_dir.mkdir(parents=True, exist_ok=False)
    entries: list[dict[str, Any]] = []
    for relative, data in (artifacts or {}).items():
        destination = task_dir / Path(*relative.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
        entries.append(
            {
                "path": str(destination.resolve()),
                "size": len(data),
                "sha256": _sha(data),
            }
        )
    manifest = {
        "ok": ok,
        "summary": summary,
        "artifacts": entries,
        "spend": spend if spend is not None else {"requests": 2},
    }
    (task_dir / MANIFEST_NAME).write_text(
        json.dumps(manifest, ensure_ascii=False), encoding="utf-8"
    )
    return task_dir


def _assert_restored_manifest_paths(manifest: dict[str, Any], task_dir: Path) -> None:
    assert len(manifest["artifacts"]) == 3
    for entry in manifest["artifacts"]:
        restored_file = Path(entry["path"])
        assert restored_file.is_absolute()
        assert restored_file.is_file()
        assert task_dir in restored_file.parents
        data = restored_file.read_bytes()
        assert entry["size"] == len(data)
        assert entry["sha256"] == _sha(data)


def _assert_no_restore(root: Path, slug: str) -> None:
    assert not (root / slug).exists()
    if root.exists():
        assert list(root.iterdir()) == []


def _remote_manifest_payload(transport: _FakeTransport, key: str) -> dict[str, Any]:
    parsed = json.loads(transport.objects[(BUCKET, key)].data.decode("utf-8"))
    return cast(dict[str, Any], parsed)


def _replace_remote_manifest(transport: _FakeTransport, key: str, payload: dict[str, Any]) -> None:
    data = json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )
    stored = transport.objects[(BUCKET, key)]
    stored.data = data
    stored.sha256 = _sha(data)
    stored.content_type = MANIFEST_CONTENT_TYPE


# ── disabled mode / lazy imports ──────────────────────────────────────────


def test_default_config_is_disabled_and_needs_no_credentials() -> None:
    config = R2ArtifactConfig.from_env({})

    assert config.enabled is False
    assert config.endpoint == ""
    assert config.bucket == ""
    assert config.prefix == DEFAULT_PREFIX
    assert config.region == "auto"
    assert config.access_key_id == ""
    assert config.secret_access_key == ""
    assert SECRET not in repr(config)
    assert ACCESS not in repr(config)


async def test_disabled_persist_returns_none_without_transport_or_sdk(
    tmp_path: Path,
) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"report.txt": b"local only"})
    before = {
        path.relative_to(task_dir).as_posix(): path.read_bytes()
        for path in task_dir.rglob("*")
        if path.is_file()
    }
    fake = _FakeTransport()
    config = _config(enabled=False)

    result = await persist_task_artifacts(task_dir, config=config, transport=fake)

    assert result is None
    assert fake.calls == []
    after = {
        path.relative_to(task_dir).as_posix(): path.read_bytes()
        for path in task_dir.rglob("*")
        if path.is_file()
    }
    assert after == before


async def test_disabled_restore_and_verify_fail_explicitly(tmp_path: Path) -> None:
    fake = _FakeTransport()
    config = _config(enabled=False)

    with pytest.raises(R2ConfigurationError):
        await restore_task_artifacts(
            "task-0123456789abcdef", tmp_path, config=config, transport=fake
        )
    with pytest.raises(R2ConfigurationError):
        await verify_task_artifacts("task-0123456789abcdef", config=config, transport=fake)
    assert fake.calls == []


def test_importing_cloud_modules_has_no_sdk_network_or_env_side_effects() -> None:
    code = r"""
import os
import socket
import sys

class BlockedSocket(socket.socket):
    def connect(self, *args, **kwargs):
        raise RuntimeError("network access attempted during import")

    def connect_ex(self, *args, **kwargs):
        raise RuntimeError("network access attempted during import")

def denied(*args, **kwargs):
    raise RuntimeError("network access attempted during import")

socket.socket = BlockedSocket
socket.create_connection = denied
socket.getaddrinfo = denied

import core.cloud
import core.cloud.config
import core.cloud.errors
import core.cloud.keys
import core.cloud.transport
import core.cloud.store
import core.cloud.task_archive
import core.cloud.s3_transport
import apps.cloud_artifacts

assert "boto3" not in sys.modules, "boto3 imported eagerly"
assert "botocore" not in sys.modules, "botocore imported eagerly"
assert not any(
    key.startswith("SAHAYAK_R2_")
    for key in os.environ
), "import must not inspect R2 environment"
"""
    env = os.environ.copy()
    for key in list(env):
        if key.startswith("SAHAYAK_R2_"):
            env.pop(key)
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr


# ── configuration validation ─────────────────────────────────────────────


def test_valid_environment_config_is_normalized() -> None:
    config = config_from_env(
        {
            "SAHAYAK_R2_ENABLED": "true",
            "SAHAYAK_R2_ENDPOINT": "HTTPS://R2.Example.Invalid:443/",
            "SAHAYAK_R2_BUCKET": BUCKET,
            "SAHAYAK_R2_PREFIX": "team/artifacts",
            "SAHAYAK_R2_ACCESS_KEY_ID": ACCESS,
            "SAHAYAK_R2_SECRET_ACCESS_KEY": SECRET,
            "SAHAYAK_R2_MAX_ARTIFACT_BYTES": "4096",
            "SAHAYAK_R2_TIMEOUT_SECONDS": "12.5",
            "SAHAYAK_R2_MAX_RETRIES": "4",
            "SAHAYAK_R2_RETRY_BACKOFF_SECONDS": "1.5",
        }
    )

    assert config.enabled is True
    assert config.endpoint == "https://r2.example.invalid"
    assert config.bucket == BUCKET
    assert config.prefix == "team/artifacts"
    assert config.region == "auto"
    assert config.max_artifact_bytes == 4096
    assert config.timeout_seconds == 12.5
    assert config.max_retries == 4
    assert config.max_attempts == 5
    assert config.retry_backoff_seconds == 1.5


def test_settings_bridge_matches_lowercase_attributes() -> None:
    settings = types.SimpleNamespace(
        sahayak_r2_enabled=True,
        sahayak_r2_endpoint="https://r2.example.invalid",
        sahayak_r2_bucket=BUCKET,
        sahayak_r2_prefix="sahayak/artifacts",
        sahayak_r2_region="auto",
        sahayak_r2_access_key_id=ACCESS,
        sahayak_r2_secret_access_key=SECRET,
        sahayak_r2_max_artifact_bytes=2048,
        sahayak_r2_timeout_seconds=7.0,
        sahayak_r2_max_retries=0,
        sahayak_r2_retry_backoff_seconds=0.0,
    )

    config = config_from_settings(settings)

    assert config.enabled is True
    assert config.max_artifact_bytes == 2048
    assert config.max_retries == 0
    assert config_from_settings(types.SimpleNamespace()).enabled is False


async def test_enabled_requires_all_core_fields_without_leaking_secret() -> None:
    with pytest.raises(R2ConfigurationError) as error:
        R2ArtifactConfig.from_env(
            {
                "SAHAYAK_R2_ENABLED": "1",
                "SAHAYAK_R2_SECRET_ACCESS_KEY": SECRET,
            }
        )

    text = str(error.value)
    assert SECRET not in text
    assert "SAHAYAK_R2_ENDPOINT" in text
    assert "SAHAYAK_R2_BUCKET" in text
    assert "SAHAYAK_R2_ACCESS_KEY_ID" in text


@pytest.mark.parametrize(
    ("env_name", "value"),
    [
        ("SAHAYAK_R2_ENDPOINT", "http://r2.example.invalid"),
        ("SAHAYAK_R2_ENDPOINT", "https://user:urlpass-secret@r2.example.invalid"),
        ("SAHAYAK_R2_ENDPOINT", "https://r2.example.invalid/prefix"),
        ("SAHAYAK_R2_ENDPOINT", "https://r2.example.invalid?token=abc"),
        ("SAHAYAK_R2_ENDPOINT", "https://r2.example.invalid#fragment"),
        ("SAHAYAK_R2_ENDPOINT", "not-a-url"),
        ("SAHAYAK_R2_BUCKET", "../bucket"),
        ("SAHAYAK_R2_BUCKET", "UPPERCASE"),
        ("SAHAYAK_R2_BUCKET", "ab"),
        ("SAHAYAK_R2_BUCKET", "-leading"),
        ("SAHAYAK_R2_PREFIX", "../escape"),
        ("SAHAYAK_R2_PREFIX", "/leading"),
        ("SAHAYAK_R2_PREFIX", "trailing/"),
        ("SAHAYAK_R2_PREFIX", "double//slash"),
        ("SAHAYAK_R2_PREFIX", "back\\slash"),
        ("SAHAYAK_R2_REGION", "bad region"),
        ("SAHAYAK_R2_MAX_ARTIFACT_BYTES", "-0"),
        ("SAHAYAK_R2_MAX_ARTIFACT_BYTES", str(HARD_MAX_ARTIFACT_BYTES + 1)),
        ("SAHAYAK_R2_MAX_ARTIFACT_BYTES", "1.5"),
        ("SAHAYAK_R2_TIMEOUT_SECONDS", "-0"),
        ("SAHAYAK_R2_TIMEOUT_SECONDS", "nan"),
        ("SAHAYAK_R2_MAX_RETRIES", "6"),
        ("SAHAYAK_R2_RETRY_BACKOFF_SECONDS", "-1"),
        ("SAHAYAK_R2_ENABLED", "sometimes"),
    ],
)
def test_malformed_config_is_rejected_without_echoing_values(env_name: str, value: str) -> None:
    env = {
        "SAHAYAK_R2_ENABLED": "true",
        "SAHAYAK_R2_ENDPOINT": "https://r2.example.invalid",
        "SAHAYAK_R2_BUCKET": BUCKET,
        "SAHAYAK_R2_ACCESS_KEY_ID": ACCESS,
        "SAHAYAK_R2_SECRET_ACCESS_KEY": SECRET,
    }
    env[env_name] = value

    with pytest.raises(R2ConfigurationError) as error:
        R2ArtifactConfig.from_env(env)

    message = str(error.value)
    assert env_name in message
    assert SECRET not in message
    assert ACCESS not in message
    assert "urlpass-secret" not in message
    assert value not in message


def test_direct_config_construction_rejects_malformed_values() -> None:
    with pytest.raises(R2ConfigurationError):
        _config(bucket="../bucket")
    with pytest.raises(R2ConfigurationError):
        _config(max_artifact_bytes=HARD_MAX_ARTIFACT_BYTES + 1)
    with pytest.raises(R2ConfigurationError):
        _config(endpoint="http://r2.example.invalid")


# ── key and path validation ──────────────────────────────────────────────


@pytest.mark.parametrize(
    "bad_key",
    [
        "",
        "../escape",
        "/absolute/key",
        "a//b",
        "a/./b",
        "a/../b",
        "a\\b",
        "a?b",
        "a#b",
        "a%2fb",
        "a b",
        "a\x00b",
        "trailing/",
        "bad/segment.",
        "a/" + ("x" * 130),
        "x" * 1025,
    ],
)
def test_validate_object_key_rejects_traversal_and_ambiguity(bad_key: str) -> None:
    with pytest.raises(InvalidObjectKeyError):
        validate_object_key(bad_key)


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "../escape.txt",
        "/absolute.txt",
        "a//b.txt",
        "a/./b.txt",
        "a\\b.txt",
        "a:b.txt",
        "CON.txt",
        "folder/COM1.pdf",
        "trailing./file.txt",
        "trailing /file.txt",
        "control\x01.txt",
    ],
)
def test_relative_artifact_paths_reject_traversal_and_ambiguous_names(
    bad_path: str,
) -> None:
    with pytest.raises(InvalidArtifactPathError):
        validate_relative_path(bad_path)


def test_artifact_keys_are_safe_deterministic_and_collision_resistant() -> None:
    first = artifact_key("sahayak/artifacts", "task-abc123", "reports/২০২৬ রিপোর্ট.pdf")
    again = artifact_key("sahayak/artifacts", "task-abc123", "reports/২০২৬ রিপোর্ট.pdf")
    same_name_other_dir = artifact_key(
        "sahayak/artifacts", "task-abc123", "archive/২০২৬ রিপোর্ট.pdf"
    )

    assert first == again
    assert first != same_name_other_dir
    assert first.startswith("sahayak/artifacts/tasks/task-abc123/artifacts/")
    assert ".." not in first
    assert "\\" not in first
    assert "২০২৬" not in first  # raw local names never become key material
    assert validate_object_key(first) == first


def test_task_slug_and_prefix_validation() -> None:
    with pytest.raises(InvalidArtifactPathError):
        validate_task_slug("../evil")
    with pytest.raises(InvalidArtifactPathError):
        validate_task_slug("task.with.dots")
    with pytest.raises(InvalidObjectKeyError):
        validate_prefix("../escape")
    with pytest.raises(InvalidObjectKeyError):
        validate_prefix("/root")
    assert task_manifest_key("sahayak/artifacts", "task-abc") == (
        "sahayak/artifacts/tasks/task-abc/manifest.json"
    )


def test_local_artifact_path_stays_inside_root(tmp_path: Path) -> None:
    root = tmp_path / "task-root"
    root.mkdir()
    assert (
        local_artifact_path(root, "nested/file.txt")
        == (root.resolve() / "nested" / "file.txt").resolve()
    )
    with pytest.raises(InvalidArtifactPathError):
        local_artifact_path(root, "../outside.txt")


# ── store retries, ambiguity, integrity, and redaction ───────────────────


async def test_put_retries_transient_failure_then_verifies() -> None:
    store, fake, sleep = _store()
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    fake.fail("put", ObjectTransportError("network_error", retryable=True))

    result = await store.put_object(key, b"hello", content_type="text/plain; charset=utf-8")

    assert result.already_present is False
    assert result.content_type == "text/plain"
    assert result.sha256 == _sha(b"hello")
    assert fake.objects[(BUCKET, key)].data == b"hello"
    assert len(fake.puts) == 2  # one failed attempt, one successful attempt
    assert sleep.delays == [0.25]


async def test_ambiguous_upload_is_resolved_idempotently_on_retry() -> None:
    store, fake, sleep = _store()
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    fake.fail(
        "put",
        (
            "apply_then_raise",
            ObjectTransportError("timeout", retryable=True, ambiguous=True),
        ),
    )

    result = await store.put_object(key, b"exactly once", content_type="text/plain")

    assert result.already_present is True
    assert fake.objects[(BUCKET, key)].data == b"exactly once"
    assert len(fake.puts) == 1
    assert sleep.delays == [0.25]


async def test_exhausted_ambiguous_upload_never_claims_success() -> None:
    store, fake, sleep = _store(max_retries=2)
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    fake.fail(
        "put",
        ObjectTransportError("timeout", retryable=True, ambiguous=True),
        ObjectTransportError("server_error", retryable=True, ambiguous=True),
        ObjectTransportError("network_error", retryable=True, ambiguous=True),
    )

    with pytest.raises(UploadOutcomeUnknownError) as error:
        await store.put_object(key, b"data", content_type="text/plain")

    assert error.value.code == "upload_outcome_unknown"
    assert error.value.ambiguous is True
    assert error.value.attempts == 3
    assert len(fake.puts) == 3
    assert sleep.delays == [0.25, 0.5]
    assert (BUCKET, key) not in fake.objects


async def test_nonretryable_upload_fails_once_without_ambiguous_claim() -> None:
    store, fake, sleep = _store()
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    fake.fail("put", ObjectTransportError("access_denied", retryable=False))

    with pytest.raises(StorageUnavailableError) as error:
        await store.put_object(key, b"data", content_type="text/plain")

    assert error.value.ambiguous is False
    assert error.value.attempts == 1
    assert len(fake.puts) == 1
    assert sleep.delays == []
    assert (BUCKET, key) not in fake.objects


async def test_existing_different_object_is_a_conflict_not_overwritten() -> None:
    store, fake, sleep = _store()
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    fake.objects[(BUCKET, key)] = _Stored(
        data=b"older", sha256=_sha(b"older"), content_type="text/plain"
    )

    with pytest.raises(ArtifactConflictError):
        await store.put_object(key, b"newer", content_type="text/plain")

    assert fake.objects[(BUCKET, key)].data == b"older"
    assert fake.puts == []
    assert sleep.delays == []


async def test_download_retries_transient_get_failure() -> None:
    store, fake, sleep = _store()
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    data = b"retryable download"
    fake.objects[(BUCKET, key)] = _Stored(data=data, sha256=_sha(data), content_type="text/plain")
    fake.fail("get", ObjectTransportError("network_error", retryable=True))

    result = await store.get_object(
        key,
        expected_sha256=_sha(data),
        expected_size=len(data),
        expected_content_type="text/plain",
    )

    assert result.data == data
    assert result.sha256 == _sha(data)
    assert sleep.delays == [0.25]


async def test_checksum_mismatch_on_download_raises_without_returning_bytes() -> None:
    store, fake, sleep = _store()
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    data = b"original bytes"
    fake.objects[(BUCKET, key)] = _Stored(
        data=b"tampered bytes", sha256=_sha(data), content_type="text/plain"
    )

    with pytest.raises(ArtifactIntegrityError) as error:
        await store.get_object(key, expected_sha256=_sha(data), expected_size=len(data))

    assert error.value.code == "integrity_mismatch"
    assert sleep.delays == []


async def test_oversized_download_is_rejected_before_bytes_are_returned() -> None:
    store, fake, sleep = _store(max_artifact_bytes=4)
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    data = b"12345"
    fake.objects[(BUCKET, key)] = _Stored(data=data, sha256=_sha(data), content_type="text/plain")

    with pytest.raises(ArtifactTooLargeError):
        await store.get_object(key, expected_sha256=_sha(data))
    assert sleep.delays == []


async def test_raw_transport_error_text_and_credentials_are_never_logged() -> None:
    store, fake, _sleep = _store(max_retries=1, max_artifact_bytes=1024)
    key = "sahayak/artifacts/tasks/task-abc/artifacts/item.txt"
    fake.fail(
        "put",
        RuntimeError(
            f"provider echoed {SECRET} access={ACCESS} "
            "https://signed.example.invalid/?X-Amz-Signature=abc"
        ),
    )

    with capture_logs() as logs:
        with pytest.raises(UploadOutcomeUnknownError) as error:
            await store.put_object(key, b"data", content_type="text/plain")

    combined = f"{error.value!s} {error.value!r} {logs!r}"
    assert SECRET not in combined
    assert ACCESS not in combined
    assert "X-Amz-Signature" not in combined
    assert error.value.code == "upload_outcome_unknown"
    assert error.value.ambiguous is True
    assert error.value.__cause__ is None
    assert any(entry.get("event") == "r2_artifact.operation_failed" for entry in logs)
    assert "r2-secret" not in repr(error.value)
    fields = safe_log_fields(error.value)
    assert fields["error_code"] == "upload_outcome_unknown"
    assert SECRET not in repr(fields)


# ── task-level persistence, round trip, idempotence, recovery ────────────


async def test_persist_restore_round_trip_preserves_local_and_telegram_inputs(
    tmp_path: Path,
) -> None:
    results_root = tmp_path / "old-vps" / "agent-tasks"
    task_dir = _make_task(
        results_root,
        artifacts={
            "report.pdf": b"%PDF-1.4 fake report",
            "reports/২০২৬ রিপোর্ট.txt": "বাংলা রিপোর্ট\n".encode(),
            "nested/data.csv": b"a,b\n1,2\n",
        },
        summary="তিনটি ফাইল তৈরি হয়েছে।",
        spend={"requests": 3, "delta_requests": 3},
    )
    original_manifest = (task_dir / MANIFEST_NAME).read_bytes()
    original_files = {
        rel: (task_dir / Path(*rel.split("/"))).read_bytes()
        for rel in ("report.pdf", "reports/২০২৬ রিপোর্ট.txt", "nested/data.csv")
    }
    store, fake, _sleep = _store()

    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)

    assert persisted is not None
    assert persisted.task_slug == task_dir.name
    assert len(persisted.artifacts) == 3
    assert persisted.uploaded_artifacts == 3
    assert persisted.total_bytes == sum(len(data) for data in original_files.values())
    assert persisted.manifest_key == (f"{DEFAULT_PREFIX}/tasks/{task_dir.name}/manifest.json")
    assert persisted.manifest_already_present is False
    assert (task_dir / MANIFEST_NAME).read_bytes() == original_manifest
    for rel, data in original_files.items():
        assert (task_dir / Path(*rel.split("/"))).read_bytes() == data

    # Remote manifest is portable: no host paths, only relative paths/keys/hashes.
    remote_raw = fake.objects[(BUCKET, persisted.manifest_key)].data
    remote = json.loads(remote_raw.decode("utf-8"))
    assert remote["schema"] == REMOTE_MANIFEST_SCHEMA
    assert remote["task_slug"] == task_dir.name
    assert remote["ok"] is True
    assert remote["summary"] == "তিনটি ফাইল তৈরি হয়েছে।"
    assert remote["spend"] == {"requests": 3, "delta_requests": 3}
    assert str(results_root) not in remote_raw.decode("utf-8")
    assert str(task_dir) not in remote_raw.decode("utf-8")
    assert [entry["path"] for entry in remote["artifacts"]] == [
        "nested/data.csv",
        "report.pdf",
        "reports/২০২৬ রিপোর্ট.txt",
    ]
    for entry in remote["artifacts"]:
        assert entry["object_key"].startswith(f"{DEFAULT_PREFIX}/tasks/{task_dir.name}/artifacts/")
        assert entry["object_key"] in {key for (bucket, key) in fake.objects if bucket == BUCKET}

    # Idempotent second upload: no new PUTs; manifest stays byte-identical.
    puts_after_first = list(fake.puts)
    persisted_again = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted_again is not None
    assert set(fake.puts) == set(puts_after_first)
    assert len(fake.puts) == len(puts_after_first)
    assert persisted_again.manifest_already_present is True
    assert all(item.already_present for item in persisted_again.artifacts)
    assert fake.objects[(BUCKET, persisted.manifest_key)].data == remote_raw

    # Simulate VPS replacement: old local directory is gone.
    shutil.rmtree(results_root)
    new_results = tmp_path / "new-vps" / "agent-tasks"

    restored = await restore_task_artifacts(
        task_dir.name, new_results, config=store.config, transport=fake
    )

    assert restored.task_slug == task_dir.name
    assert restored.task_dir == (new_results / task_dir.name).resolve()
    assert restored.manifest_sha256 == persisted.manifest_sha256
    assert restored.artifacts == (
        "nested/data.csv",
        "report.pdf",
        "reports/২০২৬ রিপোর্ট.txt",
    )
    assert restored.total_bytes == persisted.total_bytes
    for rel, data in original_files.items():
        restored_path = restored.task_dir / Path(*rel.split("/"))
        assert restored_path.read_bytes() == data

    local_manifest_path = restored.manifest_path
    assert local_manifest_path.exists()
    recovered_manifest = json.loads(local_manifest_path.read_text(encoding="utf-8"))
    assert set(recovered_manifest) == {"ok", "summary", "artifacts", "spend"}
    assert recovered_manifest["ok"] is True
    assert recovered_manifest["summary"] == "তিনটি ফাইল তৈরি হয়েছে।"
    assert recovered_manifest["spend"] == {"requests": 3, "delta_requests": 3}
    await asyncio.to_thread(_assert_restored_manifest_paths, recovered_manifest, restored.task_dir)

    verified = await verify_task_artifacts(task_dir.name, config=store.config, transport=fake)
    assert verified.task_slug == task_dir.name
    assert verified.artifacts == 3
    assert verified.total_bytes == persisted.total_bytes
    assert verified.manifest_sha256 == persisted.manifest_sha256

    # Existing recovery targets are never overwritten.
    with pytest.raises(RestoreTargetExistsError):
        await restore_task_artifacts(
            task_dir.name, new_results, config=store.config, transport=fake
        )
    assert (restored.task_dir / "report.pdf").read_bytes() == original_files["report.pdf"]


async def test_manifest_only_task_is_recoverable(tmp_path: Path) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={}, summary="only text")
    store, fake, _sleep = _store()

    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted is not None
    assert persisted.artifacts == ()
    assert persisted.total_bytes == 0

    shutil.rmtree(tmp_path / "results")
    restored = await restore_task_artifacts(
        task_dir.name, tmp_path / "restored", config=store.config, transport=fake
    )
    assert restored.artifacts == ()
    manifest = json.loads(restored.manifest_path.read_text(encoding="utf-8"))
    assert manifest == {
        "ok": True,
        "summary": "only text",
        "artifacts": [],
        "spend": {"requests": 2},
    }


async def test_local_checksum_mismatch_fails_before_any_upload(tmp_path: Path) -> None:
    task_dir = _make_task(
        tmp_path / "results",
        artifacts={"good.txt": b"good", "changed.txt": b"after-manifest"},
    )
    store, fake, _sleep = _store()
    (task_dir / "changed.txt").write_bytes(b"tampered locally")

    with pytest.raises(ArtifactIntegrityError):
        await persist_task_artifacts(task_dir, config=store.config, transport=fake)

    assert fake.calls == []
    assert fake.objects == {}


async def test_oversized_local_artifact_fails_before_any_upload(tmp_path: Path) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"big.bin": b"123456789"})
    store, fake, _sleep = _store(max_artifact_bytes=8)

    with pytest.raises(ArtifactTooLargeError):
        await persist_task_artifacts(task_dir, config=store.config, transport=fake)

    assert fake.calls == []
    assert fake.objects == {}


async def test_missing_local_manifest_artifact_is_an_error(tmp_path: Path) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"gone.txt": b"x"})
    (task_dir / "gone.txt").unlink()
    store, fake, _sleep = _store()

    with pytest.raises(CloudArtifactError) as error:
        await persist_task_artifacts(task_dir, config=store.config, transport=fake)

    assert error.value.code == "local_artifact_unavailable"
    assert fake.calls == []


async def test_remote_tamper_aborts_restore_and_cleans_staging(tmp_path: Path) -> None:
    task_dir = _make_task(
        tmp_path / "results",
        artifacts={"first.txt": b"first", "second.txt": b"second"},
    )
    store, fake, _sleep = _store()
    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted is not None
    tampered = next(item for item in persisted.artifacts if item.path == "second.txt")
    fake.tamper(BUCKET, tampered.object_key, b"tampered!!")
    shutil.rmtree(tmp_path / "results")
    restore_root = tmp_path / "restore-root"

    with pytest.raises(ArtifactIntegrityError):
        await restore_task_artifacts(
            task_dir.name, restore_root, config=store.config, transport=fake
        )

    await asyncio.to_thread(_assert_no_restore, restore_root, task_dir.name)


async def test_missing_remote_manifest_is_not_found(tmp_path: Path) -> None:
    store, fake, _sleep = _store()

    with pytest.raises(ArtifactNotFoundError):
        await verify_task_artifacts("task-missing", config=store.config, transport=fake)
    assert (BUCKET, task_manifest_key(DEFAULT_PREFIX, "task-missing")) not in fake.objects


async def test_remote_manifest_missing_checksum_metadata_is_rejected(
    tmp_path: Path,
) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"a.txt": b"a"})
    store, fake, _sleep = _store()
    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted is not None
    fake.objects[(BUCKET, persisted.manifest_key)].sha256 = None

    with pytest.raises(ArtifactIntegrityError):
        await verify_task_artifacts(task_dir.name, config=store.config, transport=fake)


async def test_tampered_remote_manifest_path_traversal_is_rejected(
    tmp_path: Path,
) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"a.txt": b"a"})
    store, fake, _sleep = _store()
    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted is not None
    payload = _remote_manifest_payload(fake, persisted.manifest_key)
    payload["artifacts"][0]["path"] = "../../escape.txt"
    _replace_remote_manifest(fake, persisted.manifest_key, payload)
    restore_root = tmp_path / "restore-root"

    with pytest.raises(InvalidManifestError):
        await restore_task_artifacts(
            task_dir.name, restore_root, config=store.config, transport=fake
        )

    await asyncio.to_thread(_assert_no_restore, restore_root, task_dir.name)
    assert not (tmp_path / "escape.txt").exists()


async def test_tampered_remote_manifest_key_outside_task_layout_is_rejected(
    tmp_path: Path,
) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"a.txt": b"a"})
    store, fake, _sleep = _store()
    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted is not None
    payload = _remote_manifest_payload(fake, persisted.manifest_key)
    payload["artifacts"][0]["object_key"] = f"{DEFAULT_PREFIX}/tasks/task-other/manifest.json"
    _replace_remote_manifest(fake, persisted.manifest_key, payload)

    with pytest.raises(InvalidManifestError):
        await verify_task_artifacts(task_dir.name, config=store.config, transport=fake)


async def test_malformed_local_manifest_is_rejected_before_network(
    tmp_path: Path,
) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"a.txt": b"a"})
    manifest_path = task_dir / MANIFEST_NAME
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["artifacts"][0]["path"] = "../outside.txt"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    store, fake, _sleep = _store()

    with pytest.raises(InvalidManifestError):
        await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert fake.calls == []


async def test_restore_manifest_only_content_type_and_duplicate_json_checks(
    tmp_path: Path,
) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"a.txt": b"a"})
    store, fake, _sleep = _store()
    persisted = await persist_task_artifacts(task_dir, config=store.config, transport=fake)
    assert persisted is not None
    duplicate_json = b'{"schema":"x","schema":"y"}'
    stored = fake.objects[(BUCKET, persisted.manifest_key)]
    stored.data = duplicate_json
    stored.sha256 = _sha(duplicate_json)

    with pytest.raises(InvalidManifestError):
        await verify_task_artifacts(task_dir.name, config=store.config, transport=fake)


# ── optional boto3 adapter (offline fakes only) ───────────────────────────


class _ClientErrorLike(Exception):
    def __init__(self, status: int, code: str, message: str) -> None:
        self.response = {
            "Error": {"Code": code, "Message": message},
            "ResponseMetadata": {"HTTPStatusCode": status},
        }
        super().__init__(message)


class _FakeBotoClient:
    def __init__(self, *, head_error: Exception | None = None) -> None:
        self.head_error = head_error

    def head_object(self, **kwargs: Any) -> Any:
        if self.head_error is not None:
            raise self.head_error
        return {
            "ContentLength": 3,
            "ContentType": "text/plain",
            "Metadata": {"sha256": _sha(b"abc")},
        }

    def put_object(self, **kwargs: Any) -> Any:
        return {}

    def get_object(self, **kwargs: Any) -> Any:
        raise _ClientErrorLike(404, "NoSuchKey", f"secret {SECRET}")


async def test_boto_adapter_maps_errors_without_leaking_provider_text() -> None:
    error = _ClientErrorLike(403, "AccessDenied", f"echoed {SECRET} {ACCESS}")
    transport = Boto3S3Transport(_FakeBotoClient(head_error=error))

    with pytest.raises(ObjectTransportError) as raised:
        await transport.head(BUCKET, "sahayak/artifacts/tasks/task-a/artifacts/x")

    assert raised.value.code == "access_denied"
    assert raised.value.retryable is False
    assert raised.value.ambiguous is False
    assert SECRET not in str(raised.value)
    assert SECRET not in repr(raised.value)
    assert raised.value.__cause__ is None


async def test_boto_adapter_marks_put_after_5xx_as_ambiguous() -> None:
    class _PutClient(_FakeBotoClient):
        def put_object(self, **kwargs: Any) -> Any:
            raise _ClientErrorLike(503, "ServiceUnavailable", f"leak {SECRET}")

    transport = Boto3S3Transport(_PutClient())

    with pytest.raises(ObjectTransportError) as raised:
        await transport.put(
            BUCKET,
            "sahayak/artifacts/tasks/task-a/artifacts/x",
            b"data",
            content_type="text/plain",
            sha256=_sha(b"data"),
        )

    assert raised.value.code == "server_error"
    assert raised.value.retryable is True
    assert raised.value.ambiguous is True
    assert SECRET not in repr(raised.value)


async def test_boto_adapter_maps_404_get_to_none_and_normal_head() -> None:
    transport = Boto3S3Transport(_FakeBotoClient())
    key = "sahayak/artifacts/tasks/task-a/artifacts/x"

    assert await transport.get(BUCKET, key, max_bytes=10) is None
    info = await transport.head(BUCKET, key)
    assert info == ObjectInfo(size=3, sha256=_sha(b"abc"), content_type="text/plain")


async def test_boto_factory_reports_missing_optional_sdk_safely(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setitem(sys.modules, "boto3", None)
    monkeypatch.setitem(sys.modules, "botocore", None)
    monkeypatch.setitem(sys.modules, "botocore.config", None)

    with pytest.raises(SdkUnavailableError) as error:
        create_boto3_transport(_config())

    assert error.value.code == "sdk_unavailable"
    assert SECRET not in str(error.value)
    assert ACCESS not in str(error.value)


def test_boto_factory_wires_credentials_endpoint_and_single_attempt_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    seen: dict[str, Any] = {}

    class FakeConfig:
        def __init__(self, **kwargs: Any) -> None:
            seen["config"] = kwargs

    class FakeSession:
        def __init__(self, **kwargs: Any) -> None:
            seen["session"] = kwargs

        def client(self, service: str, **kwargs: Any) -> Any:
            seen["client"] = (service, kwargs)
            return object()

    fake_boto3 = types.SimpleNamespace(session=types.SimpleNamespace(Session=FakeSession))
    fake_botocore_config = types.SimpleNamespace(Config=FakeConfig)

    def fake_import(name: str) -> Any:
        if name == "boto3":
            return fake_boto3
        if name == "botocore.config":
            return fake_botocore_config
        raise ImportError(name)

    monkeypatch.setattr(s3_transport.importlib, "import_module", fake_import)

    transport = create_boto3_transport(_config(timeout_seconds=9.0))

    assert isinstance(transport, Boto3S3Transport)
    assert seen["session"]["aws_access_key_id"] == ACCESS
    assert seen["session"]["aws_secret_access_key"] == SECRET
    assert seen["session"]["region_name"] == "auto"
    assert seen["client"][0] == "s3"
    assert seen["client"][1]["endpoint_url"] == "https://r2.example.invalid"
    assert seen["config"]["signature_version"] == "s3v4"
    assert seen["config"]["retries"] == {"max_attempts": 1}
    assert seen["config"]["connect_timeout"] == 9.0
    assert seen["config"]["read_timeout"] == 9.0


def test_boto_factory_does_not_import_sdk_when_disabled() -> None:
    with pytest.raises(R2ConfigurationError):
        create_boto3_transport(_config(enabled=False))


async def test_archive_disabled_store_raises_on_direct_use(tmp_path: Path) -> None:
    task_dir = _make_task(tmp_path / "results", artifacts={"a.txt": b"a"})
    store = R2ArtifactStore(_config(enabled=False), _FakeTransport())

    with pytest.raises(R2ConfigurationError):
        await TaskArtifactArchive(store).persist_task(task_dir)
