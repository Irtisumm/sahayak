"""Phase 06: optional Cloudflare public-site gateway (offline, deterministic).

No test creates a Cloudflare resource, reads real credentials, or makes a
network call. Publisher tests inject an in-memory :class:`ObjectTransport`;
Worker tests execute the real ``worker.mjs`` under Node with a mocked R2
binding (skipped explicitly if Node is unavailable). The existing R2 artifact
archive implementation is exercised only through its public store class.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from structlog.testing import capture_logs

from core.cloud.config import R2ArtifactConfig
from core.cloud.errors import (
    ArtifactIntegrityError,
    ArtifactTooLargeError,
    CloudArtifactError,
    InvalidArtifactPathError,
    InvalidObjectKeyError,
)
from core.cloud.store import R2ArtifactStore
from core.cloud.transport import ObjectInfo, ObjectPayload, ObjectTransportError
from core.cloudflare.config import (
    DEFAULT_MAX_FILE_BYTES,
    DEFAULT_MAX_FILES,
    DEFAULT_MAX_TOTAL_BYTES,
    DEFAULT_PREFIX,
    ENV_NAMES,
    HARD_MAX_FILES,
    CloudflarePublishConfig,
)
from core.cloudflare.errors import CloudflareConfigurationError, PublicSitePublishError
from core.cloudflare.publish import (
    ALLOWED_CONTENT_TYPES,
    CONTENT_TYPES,
    MANIFEST_NAME,
    MAX_MANIFEST_BYTES,
    PUBLIC_MANIFEST_SCHEMA,
    PublicSiteFile,
    _build_manifest,
    content_type_for_path,
    manifest_key_for_site,
    public_file_key,
    publish_public_site,
    scan_site_directory,
    site_prefix,
    validate_public_path,
)
from core.cloudflare.publish_site import main as publish_cli_main

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKER_SOURCE = REPO_ROOT / "deploy" / "cloud" / "cloudflare" / "public-site-gateway" / "worker.mjs"
WRANGLER_EXAMPLE = WORKER_SOURCE.parent / "wrangler.toml.example"
PUBLISH_ENV_EXAMPLE = REPO_ROOT / "deploy" / "cloud" / "cloudflare" / "publish.env.example"
SECRET_VALUE = "cf-secret-value-must-never-leak-1234567890"
ACCESS_VALUE = "access-key-must-never-leak-abc123"
BUCKET = "sahayak-test-bucket"
R2_PREFIX = "sahayak/artifacts"
PUBLISH_PREFIX = "sahayak/public"
SITE = "demo"


@pytest.fixture(autouse=True)
def _clear_publish_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)


def _r2_env(enabled: bool = True, overrides: dict[str, str] | None = None) -> dict[str, str]:
    values = {
        "SAHAYAK_R2_ENABLED": "true" if enabled else "false",
        "SAHAYAK_R2_ENDPOINT": "https://r2.example.invalid",
        "SAHAYAK_R2_BUCKET": BUCKET,
        "SAHAYAK_R2_PREFIX": R2_PREFIX,
        "SAHAYAK_R2_ACCESS_KEY_ID": ACCESS_VALUE,
        "SAHAYAK_R2_SECRET_ACCESS_KEY": SECRET_VALUE,
        "SAHAYAK_R2_MAX_RETRIES": "0",
    }
    if overrides:
        values.update(overrides)
    return values


def _r2_config(**overrides: str) -> R2ArtifactConfig:
    return R2ArtifactConfig.from_env(_r2_env(overrides=overrides))


def _publish_config(**overrides: Any) -> CloudflarePublishConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "site": SITE,
        "prefix": PUBLISH_PREFIX,
    }
    values.update(overrides)
    return CloudflarePublishConfig(**values)


@dataclass
class _StoredObject:
    data: bytes
    sha256: str
    content_type: str


class _FakeTransport:
    """In-memory ObjectTransport; records calls and supports scripted failures."""

    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], _StoredObject] = {}
        self.calls: list[tuple[str, str]] = []
        self.put_keys: list[str] = []
        self.fail_put_keys: set[str] = set()

    def seed(self, key: str, data: bytes, *, sha256: str, content_type: str) -> None:
        self.objects[(BUCKET, key)] = _StoredObject(
            data=data, sha256=sha256, content_type=content_type
        )

    def put_count(self) -> int:
        return sum(1 for operation, _key in self.calls if operation == "put")

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        self.calls.append(("head", key))
        stored = self.objects.get((bucket, key))
        if stored is None:
            return None
        return ObjectInfo(
            size=len(stored.data), sha256=stored.sha256, content_type=stored.content_type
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
        if key in self.fail_put_keys:
            raise ObjectTransportError("server_error", retryable=False)
        self.put_keys.append(key)
        self.objects[(bucket, key)] = _StoredObject(
            data=data, sha256=sha256, content_type=content_type
        )

    async def get(self, bucket: str, key: str, *, max_bytes: int) -> ObjectPayload | None:
        self.calls.append(("get", key))
        stored = self.objects.get((bucket, key))
        if stored is None:
            return None
        if len(stored.data) > max_bytes:
            raise ObjectTransportError("too_large", retryable=False)
        return ObjectPayload(
            data=stored.data,
            size=len(stored.data),
            sha256=stored.sha256,
            content_type=stored.content_type,
        )


def _write_site(root: Path, files: dict[str, bytes]) -> Path:
    for relative, data in files.items():
        path = root / Path(*relative.split("/"))
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    return root


def _sample_site(tmp_path: Path) -> Path:
    return _write_site(
        tmp_path / "site",
        {
            "index.html": b"<!doctype html><h1>Hello</h1>",
            "assets/app.js": b"console.log('sahayak');",
            "assets/site.css": b"body { color: #142B43; }",
            "logo.png": b"\x89PNG\r\n\x1a\nfake",
            "notes.txt": b"public notes",
        },
    )


# ── configuration ────────────────────────────────────────────────────────────


def test_publish_config_disabled_by_default_and_repr_safe() -> None:
    config = CloudflarePublishConfig.from_env({})
    assert config.enabled is False
    assert config.site == ""
    assert config.prefix == DEFAULT_PREFIX
    assert config.max_file_bytes == DEFAULT_MAX_FILE_BYTES
    assert config.max_total_bytes == DEFAULT_MAX_TOTAL_BYTES
    assert config.max_files == DEFAULT_MAX_FILES
    assert "SAHAYAK_CF_PUBLISH" not in repr(config)
    assert SECRET_VALUE not in repr(config)


def test_publish_config_env_and_settings_parsing() -> None:
    config = CloudflarePublishConfig.from_env(
        {
            "SAHAYAK_CF_PUBLISH_ENABLED": "yes",
            "SAHAYAK_CF_PUBLISH_SITE": SITE,
            "SAHAYAK_CF_PUBLISH_PREFIX": PUBLISH_PREFIX,
            "SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES": "2048",
            "SAHAYAK_CF_PUBLISH_MAX_TOTAL_BYTES": "8192",
            "SAHAYAK_CF_PUBLISH_MAX_FILES": "10",
        }
    )
    assert config == CloudflarePublishConfig(
        enabled=True,
        site=SITE,
        prefix=PUBLISH_PREFIX,
        max_file_bytes=2048,
        max_total_bytes=8192,
        max_files=10,
    )

    settings = SimpleNamespace(
        sahayak_cf_publish_enabled=False,
        sahayak_cf_publish_site="other-site",
        sahayak_cf_publish_prefix="other/public",
        sahayak_cf_publish_max_file_bytes=1024,
        sahayak_cf_publish_max_total_bytes=2048,
        sahayak_cf_publish_max_files=4,
    )
    from_settings = CloudflarePublishConfig.from_settings(settings)
    assert from_settings.enabled is False
    assert from_settings.site == "other-site"
    assert from_settings.prefix == "other/public"


_VALID_CONFIG = {
    "SAHAYAK_CF_PUBLISH_ENABLED": "true",
    "SAHAYAK_CF_PUBLISH_SITE": SITE,
}


@pytest.mark.parametrize(
    ("values", "env_name"),
    [
        ({"SAHAYAK_CF_PUBLISH_ENABLED": "true"}, "SAHAYAK_CF_PUBLISH_SITE"),
        (
            {**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_SITE": "Bad_Site"},
            "SAHAYAK_CF_PUBLISH_SITE",
        ),
        ({**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_ENABLED": "maybe"}, "SAHAYAK_CF_PUBLISH_ENABLED"),
        ({**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_PREFIX": "a/../b"}, "SAHAYAK_CF_PUBLISH_PREFIX"),
        ({**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_PREFIX": ""}, "SAHAYAK_CF_PUBLISH_PREFIX"),
        (
            {**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES": "0"},
            "SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES",
        ),
        (
            {**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_MAX_TOTAL_BYTES": str(1024**4)},
            "SAHAYAK_CF_PUBLISH_MAX_TOTAL_BYTES",
        ),
        (
            {**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_MAX_FILES": "not-int"},
            "SAHAYAK_CF_PUBLISH_MAX_FILES",
        ),
        (
            {**_VALID_CONFIG, "SAHAYAK_CF_PUBLISH_MAX_FILES": str(HARD_MAX_FILES + 1)},
            "SAHAYAK_CF_PUBLISH_MAX_FILES",
        ),
    ],
)
def test_publish_config_rejects_invalid_values_safely(
    values: dict[str, str], env_name: str
) -> None:
    with pytest.raises(CloudflareConfigurationError) as excinfo:
        CloudflarePublishConfig.from_env(values)
    message = str(excinfo.value)
    assert env_name in message
    assert SECRET_VALUE not in message


def test_publish_config_error_never_echoes_secret_content() -> None:
    invalid_site = f"Bad_{SECRET_VALUE}"
    with pytest.raises(CloudflareConfigurationError) as excinfo:
        CloudflarePublishConfig.from_env(
            {
                "SAHAYAK_CF_PUBLISH_ENABLED": "true",
                "SAHAYAK_CF_PUBLISH_SITE": invalid_site,
            }
        )
    assert invalid_site not in str(excinfo.value)
    assert SECRET_VALUE not in str(excinfo.value)
    assert "SAHAYAK_CF_PUBLISH_SITE" in str(excinfo.value)


# ── path/key helpers ─────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "path",
    ["index.html", "assets/app.v1.js", "a_b/c-d.txt", "deep/a/b/c.png"],
)
def test_validate_public_path_accepts_safe_relative_paths(path: str) -> None:
    assert validate_public_path(path) == path


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/index.html",
        "index.html/",
        "a//b",
        "a\\b",
        "../secret.txt",
        "a/../b",
        "..",
        "a..b",
        ".hidden",
        "a/.hidden",
        "with space.txt",
        "ümlaut.txt",
        "trailing.",
        "a/" + "b" * 600,
    ],
)
def test_validate_public_path_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises((InvalidArtifactPathError, CloudArtifactError)):
        validate_public_path(path)


def test_content_type_allowlist_and_keys() -> None:
    assert content_type_for_path("index.html") == "text/html"
    assert content_type_for_path("app.JS") == "text/javascript"
    assert content_type_for_path("photo.jpeg") == "image/jpeg"
    with pytest.raises(PublicSitePublishError) as excinfo:
        content_type_for_path("malware.exe")
    assert excinfo.value.code == "unsupported_file_type"

    expected_prefix = f"{PUBLISH_PREFIX}/sites/{SITE}"
    digest = "ab" * 32
    assert site_prefix(PUBLISH_PREFIX, SITE) == expected_prefix
    assert manifest_key_for_site(PUBLISH_PREFIX, SITE) == f"{expected_prefix}/{MANIFEST_NAME}"
    assert (
        public_file_key(PUBLISH_PREFIX, SITE, "assets/app.js", digest)
        == f"{expected_prefix}/files/{digest[:24]}/assets/app.js"
    )
    with pytest.raises(PublicSitePublishError):
        public_file_key(PUBLISH_PREFIX, SITE, "assets/app.js", "not-a-digest")
    with pytest.raises(CloudflareConfigurationError):
        site_prefix(PUBLISH_PREFIX, "../escape")


# ── preflight scanning ───────────────────────────────────────────────────────


def test_scan_site_directory_is_deterministic_and_metadata_complete(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    files = scan_site_directory(site, _publish_config())
    assert [item.path for item in files] == [
        "assets/app.js",
        "assets/site.css",
        "index.html",
        "logo.png",
        "notes.txt",
    ]
    by_path = {item.path: item for item in files}
    index = by_path["index.html"]
    assert index.url_path == "/index.html"
    assert index.content_type == "text/html"
    assert index.size == len(b"<!doctype html><h1>Hello</h1>")
    assert index.sha256 == hashlib.sha256(index.local_path.read_bytes()).hexdigest()
    assert by_path["notes.txt"].content_type == "text/plain"


def test_scan_rejects_hidden_entries_symlinks_and_bad_types(tmp_path: Path) -> None:
    hidden_file = _write_site(tmp_path / "hidden_file", {"index.html": b"ok", ".env": b"x"})
    with pytest.raises(InvalidArtifactPathError):
        scan_site_directory(hidden_file, _publish_config())

    hidden_dir = _write_site(tmp_path / "hidden_dir", {"index.html": b"ok", ".git/config": b"x"})
    with pytest.raises(InvalidArtifactPathError):
        scan_site_directory(hidden_dir, _publish_config())

    bad_type = _write_site(tmp_path / "bad_type", {"index.html": b"ok", "payload.exe": b"x"})
    with pytest.raises(PublicSitePublishError) as excinfo:
        scan_site_directory(bad_type, _publish_config())
    assert excinfo.value.code == "unsupported_file_type"

    empty_subdir = _write_site(tmp_path / "empty_subdir", {"index.html": b"ok"})
    (empty_subdir / "sub").mkdir(exist_ok=False)
    scanned = scan_site_directory(empty_subdir, _publish_config())
    assert [item.path for item in scanned] == ["index.html"]

    link_site = _write_site(tmp_path / "link_site", {"index.html": b"ok"})
    (link_site / "link_target.txt").write_bytes(b"secret")
    try:
        (link_site / "link.txt").symlink_to(link_site / "link_target.txt")
    except (OSError, NotImplementedError):
        pass
    else:
        with pytest.raises(InvalidArtifactPathError):
            scan_site_directory(link_site, _publish_config())


def test_scan_enforces_limits_and_empty_or_missing_site(tmp_path: Path) -> None:
    site = _write_site(
        tmp_path / "limits_site",
        {"a.txt": b"1234567890", "b.txt": b"abcdefghij"},
    )
    with pytest.raises(PublicSitePublishError) as files_exc:
        scan_site_directory(site, _publish_config(max_files=1))
    assert files_exc.value.code == "limit_exceeded"

    with pytest.raises(ArtifactTooLargeError):
        scan_site_directory(site, _publish_config(max_file_bytes=5))

    with pytest.raises(ArtifactTooLargeError):
        scan_site_directory(site, _publish_config(max_total_bytes=15))

    empty = tmp_path / "empty_site"
    empty.mkdir()
    with pytest.raises(PublicSitePublishError) as empty_exc:
        scan_site_directory(empty, _publish_config())
    assert empty_exc.value.code == "site_empty"

    with pytest.raises(PublicSitePublishError) as missing_exc:
        scan_site_directory(tmp_path / "does_not_exist", _publish_config())
    assert missing_exc.value.code == "site_unavailable"

    not_dir = tmp_path / "file.txt"
    not_dir.write_text("x", encoding="utf-8")
    with pytest.raises(PublicSitePublishError) as file_exc:
        scan_site_directory(not_dir, _publish_config())
    assert file_exc.value.code == "site_unavailable"


def test_scan_rejects_case_insensitive_collisions_when_fs_allows(tmp_path: Path) -> None:
    site = _write_site(tmp_path / "case_site", {"A.txt": b"a"})
    second = site / "a.txt"
    if second.exists():
        pytest.skip("filesystem is case-insensitive; colliding names cannot coexist")
    try:
        second.write_bytes(b"b")
    except OSError:
        pytest.skip("filesystem cannot create colliding names")
    if len(list(site.iterdir())) < 2:
        pytest.skip("filesystem collapsed the colliding names")
    with pytest.raises(PublicSitePublishError) as excinfo:
        scan_site_directory(site, _publish_config())
    assert excinfo.value.code == "path_collision"


# ── publish behavior ─────────────────────────────────────────────────────────


async def test_publish_disabled_returns_none_without_io_or_sdk(tmp_path: Path) -> None:
    transport = _FakeTransport()
    r2 = _r2_config()
    result = await publish_public_site(
        tmp_path / "missing-site",
        config=CloudflarePublishConfig(enabled=False),
        r2_config=r2,
        transport=transport,
    )
    assert result is None
    assert transport.calls == []


async def test_publish_uploads_files_then_deterministic_manifest(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    transport = _FakeTransport()
    r2 = _r2_config()
    config = _publish_config()

    result = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert result is not None
    assert result.site == SITE
    assert result.manifest_key == f"{PUBLISH_PREFIX}/sites/{SITE}/manifest.json"
    assert result.index_html_present is True
    assert len(result.files) == 5
    assert result.uploaded_files == 5
    assert result.total_bytes == sum(item.size for item in result.files)
    assert result.manifest_already_present is False

    expected_keys = [
        public_file_key(PUBLISH_PREFIX, SITE, item.path, item.sha256) for item in result.files
    ]
    assert transport.put_keys[:-1] == expected_keys
    assert transport.put_keys[-1] == result.manifest_key

    manifest_obj = transport.objects[(BUCKET, result.manifest_key)]
    assert manifest_obj.content_type == "application/json"
    assert hashlib.sha256(manifest_obj.data).hexdigest() == result.manifest_sha256
    manifest = json.loads(manifest_obj.data.decode("utf-8"))
    assert manifest["schema"] == PUBLIC_MANIFEST_SCHEMA
    assert manifest["site"] == SITE
    assert [entry["path"] for entry in manifest["files"]] == [
        f"/{item.path}" for item in result.files
    ]
    for entry, uploaded in zip(manifest["files"], result.files, strict=True):
        assert entry["key"] == uploaded.object_key
        assert entry["size"] == uploaded.size
        assert entry["sha256"] == uploaded.sha256
        assert entry["content_type"] == uploaded.content_type
    decoded = manifest_obj.data.decode("utf-8")
    assert str(site) not in decoded
    assert str(tmp_path) not in decoded

    # Repeating the publish with unchanged content is fully idempotent: no new PUTs.
    puts_before = transport.put_count()
    repeated = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert repeated is not None
    assert repeated.uploaded_files == 0
    assert repeated.manifest_already_present is True
    assert transport.put_count() == puts_before


async def test_publish_updates_manifest_and_content_addressed_keys_allow_rollback(
    tmp_path: Path,
) -> None:
    site = _sample_site(tmp_path)
    transport = _FakeTransport()
    r2 = _r2_config()
    config = _publish_config()
    first = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert first is not None
    old_manifest = transport.objects[(BUCKET, first.manifest_key)].data
    old_index_key = next(item.object_key for item in first.files if item.path == "index.html")

    # New file appears: existing files stay present, new file uploads, manifest updates.
    (site / "new.txt").write_bytes(b"new content")
    second = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert second is not None
    assert second.uploaded_files == 1
    assert second.manifest_already_present is False
    assert transport.objects[(BUCKET, second.manifest_key)].data != old_manifest

    # Changing an existing file uses a new content-addressed key; the previous
    # object stays untouched and the manifest is explicitly replaced.
    (site / "index.html").write_bytes(b"<!doctype html><h1>CHANGED</h1>")
    third = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert third is not None
    assert third.uploaded_files == 1
    assert third.manifest_already_present is False
    new_index_key = next(item.object_key for item in third.files if item.path == "index.html")
    assert new_index_key != old_index_key
    assert (BUCKET, old_index_key) in transport.objects
    manifest = json.loads(transport.objects[(BUCKET, third.manifest_key)].data)
    assert next(e for e in manifest["files"] if e["path"] == "/index.html")["key"] == new_index_key

    # Roll back content: the old content-addressed objects already exist, so no
    # new file PUTs occur; only the manifest changes back to its old bytes.
    (site / "index.html").write_bytes(b"<!doctype html><h1>Hello</h1>")
    (site / "new.txt").unlink()
    puts_before = transport.put_count()
    rolled_back = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert rolled_back is not None
    assert rolled_back.uploaded_files == 0
    assert transport.put_count() == puts_before + 1  # manifest overwrite only
    assert transport.objects[(BUCKET, rolled_back.manifest_key)].data == old_manifest


async def test_publish_failure_before_manifest_leaves_no_advertised_manifest(
    tmp_path: Path,
) -> None:
    site = _write_site(tmp_path / "partial", {"a.txt": b"123", "b.txt": b"456"})
    transport = _FakeTransport()
    r2 = _r2_config(SAHAYAK_R2_MAX_RETRIES="1", SAHAYAK_R2_RETRY_BACKOFF_SECONDS="0")
    config = _publish_config()
    failed_key = public_file_key(PUBLISH_PREFIX, SITE, "b.txt", hashlib.sha256(b"456").hexdigest())
    transport.fail_put_keys.add(failed_key)
    with pytest.raises(CloudArtifactError):
        await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert (BUCKET, manifest_key_for_site(PUBLISH_PREFIX, SITE)) not in transport.objects
    # a.txt may have uploaded; that is safe because no manifest advertises it.
    assert f"{PUBLISH_PREFIX}/sites/{SITE}/files/" in transport.put_keys[0]


async def test_publish_requires_enabled_non_overlapping_r2_config(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    transport = _FakeTransport()

    with pytest.raises(CloudflareConfigurationError) as disabled_exc:
        await publish_public_site(
            site,
            config=_publish_config(),
            r2_config=R2ArtifactConfig(enabled=False),
            transport=transport,
        )
    assert "disabled" in str(disabled_exc.value)
    assert transport.calls == []

    for bad_prefix in (R2_PREFIX, f"{R2_PREFIX}/public", "sahayak"):
        with pytest.raises(CloudflareConfigurationError) as overlap_exc:
            await publish_public_site(
                site,
                config=_publish_config(prefix=bad_prefix),
                r2_config=_r2_config(),
                transport=transport,
            )
        assert "SAHAYAK_CF_PUBLISH_PREFIX" in str(overlap_exc.value)
        assert SECRET_VALUE not in str(overlap_exc.value)
    assert transport.calls == []

    with pytest.raises(CloudflareConfigurationError) as size_exc:
        await publish_public_site(
            site,
            config=_publish_config(max_file_bytes=100),
            r2_config=_r2_config(SAHAYAK_R2_MAX_ARTIFACT_BYTES="50"),
            transport=transport,
        )
    assert "SAHAYAK_CF_PUBLISH_MAX_FILE_BYTES" in str(size_exc.value)


async def test_publish_with_store_injection_and_local_change_integrity(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    transport = _FakeTransport()
    r2 = _r2_config()
    store = R2ArtifactStore(r2, transport)
    config = _publish_config()
    preflight = scan_site_directory(site, config)
    target = site / "index.html"
    target.write_bytes(b"x")  # size changes after preflight

    # A direct upload through the same scanner/read path detects local drift.
    with pytest.raises(ArtifactIntegrityError):
        from core.cloudflare.publish import _read_verified_file

        _read_verified_file(
            preflight[[f.path for f in preflight].index("index.html")], config.max_file_bytes
        )

    # A fresh publish call rescans, so it succeeds with the new content.
    result = await publish_public_site(site, config=config, store=store)
    assert result is not None
    assert result.site == SITE


def test_public_file_key_rejects_key_over_object_key_limit() -> None:
    prefix = "/".join(["a" * 124] * 4)  # 499 bytes, valid segments
    path = "/".join(["b" * 124] * 4 + ["c.html"])  # 506 bytes, valid segments
    with pytest.raises(InvalidObjectKeyError):
        public_file_key(prefix, SITE, path, "a" * 64)


class _AmbiguousLandedManifestTransport(_FakeTransport):
    """Manifest PUT lands, then reports an ambiguous network outcome once."""

    def __init__(self) -> None:
        super().__init__()
        self._failed_once = False

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        await super().put(bucket, key, data, content_type=content_type, sha256=sha256)
        if key == manifest_key_for_site(PUBLISH_PREFIX, SITE) and not self._failed_once:
            self._failed_once = True
            raise ObjectTransportError("network_error", retryable=True, ambiguous=True)


class _AmbiguousNeverLandedManifestTransport(_FakeTransport):
    """Manifest PUT always fails ambiguously without storing anything."""

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        if key == manifest_key_for_site(PUBLISH_PREFIX, SITE):
            self.calls.append(("put", key))
            raise ObjectTransportError("network_error", retryable=True, ambiguous=True)
        await super().put(bucket, key, data, content_type=content_type, sha256=sha256)


async def test_manifest_write_retries_ambiguous_landed_upload_via_head(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    transport = _AmbiguousLandedManifestTransport()
    r2 = _r2_config(SAHAYAK_R2_MAX_RETRIES="2", SAHAYAK_R2_RETRY_BACKOFF_SECONDS="0")
    result = await publish_public_site(
        site, config=_publish_config(), r2_config=r2, transport=transport
    )
    assert result is not None
    manifest_key = manifest_key_for_site(PUBLISH_PREFIX, SITE)
    stored_manifest = transport.objects[(BUCKET, manifest_key)].data
    assert hashlib.sha256(stored_manifest).hexdigest() == result.manifest_sha256
    assert result.manifest_already_present is True


async def test_manifest_write_exhausted_ambiguous_fails_without_success(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    transport = _AmbiguousNeverLandedManifestTransport()
    r2 = _r2_config(SAHAYAK_R2_MAX_RETRIES="1", SAHAYAK_R2_RETRY_BACKOFF_SECONDS="0")
    with pytest.raises(CloudArtifactError) as excinfo:
        await publish_public_site(site, config=_publish_config(), r2_config=r2, transport=transport)
    assert excinfo.value.code == "upload_outcome_unknown"
    assert excinfo.value.ambiguous is True
    assert (BUCKET, manifest_key_for_site(PUBLISH_PREFIX, SITE)) not in transport.objects


async def test_manifest_write_failure_preserves_previous_manifest(tmp_path: Path) -> None:
    site = _sample_site(tmp_path)
    transport = _FakeTransport()
    r2 = _r2_config()
    config = _publish_config()
    first = await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert first is not None
    old_manifest = transport.objects[(BUCKET, first.manifest_key)].data

    (site / "index.html").write_bytes(b"<!doctype html><h1>NEW</h1>")
    transport.fail_put_keys.add(first.manifest_key)
    with pytest.raises(CloudArtifactError) as excinfo:
        await publish_public_site(site, config=config, r2_config=r2, transport=transport)
    assert excinfo.value.code == "storage_unavailable"
    assert transport.objects[(BUCKET, first.manifest_key)].data == old_manifest


class _ScriptedManifestTransport(_FakeTransport):
    """Script raw transient OS errors on manifest HEAD/PUT in order."""

    def __init__(self, failures: list[str]) -> None:
        super().__init__()
        self._failures = list(failures)

    async def head(self, bucket: str, key: str) -> ObjectInfo | None:
        if key == manifest_key_for_site(PUBLISH_PREFIX, SITE) and self._failures:
            if self._failures[0] == "head_timeout":
                self._failures.pop(0)
                self.calls.append(("head", key))
                raise TimeoutError("raw temporary connect timeout must not leak")
        return await super().head(bucket, key)

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        if key == manifest_key_for_site(PUBLISH_PREFIX, SITE) and self._failures:
            failure = self._failures[0]
            if failure == "put_timeout":
                self._failures.pop(0)
                self.calls.append(("put", key))
                raise TimeoutError("raw temporary read timeout must not leak")
            if failure == "put_connection_after_land":
                self._failures.pop(0)
                await super().put(bucket, key, data, content_type=content_type, sha256=sha256)
                raise ConnectionError("interrupted connection after upload landed")
        await super().put(bucket, key, data, content_type=content_type, sha256=sha256)


class _UnexpectedManifestPutTransport(_FakeTransport):
    """Raise an unexpected raw provider error containing sensitive text."""

    async def put(
        self,
        bucket: str,
        key: str,
        data: bytes,
        *,
        content_type: str,
        sha256: str,
    ) -> None:
        if key == manifest_key_for_site(PUBLISH_PREFIX, SITE):
            self.calls.append(("put", key))
            raise RuntimeError(f"provider raw failure {SECRET_VALUE} at https://internal.invalid")
        await super().put(bucket, key, data, content_type=content_type, sha256=sha256)


async def test_manifest_retries_raw_transient_timeout_with_bounded_backoff(
    tmp_path: Path,
) -> None:
    site = _sample_site(tmp_path)
    transport = _ScriptedManifestTransport(["head_timeout", "put_timeout"])
    r2 = _r2_config(
        SAHAYAK_R2_MAX_RETRIES="2",
        SAHAYAK_R2_RETRY_BACKOFF_SECONDS="20",
    )
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with capture_logs() as logs:
        result = await publish_public_site(
            site,
            config=_publish_config(),
            r2_config=r2,
            transport=transport,
            sleep=fake_sleep,
        )
    assert result is not None
    assert sleeps == [20.0, 30.0]  # exponential 20 -> 40 capped at 30 seconds
    assert result.manifest_already_present is False
    stored = transport.objects[(BUCKET, result.manifest_key)].data
    assert hashlib.sha256(stored).hexdigest() == result.manifest_sha256
    retries = [
        entry for entry in logs if entry.get("event") == "cloudflare_publish.retry_scheduled"
    ]
    assert len(retries) == 2
    assert [entry["delay_seconds"] for entry in retries] == [20.0, 30.0]
    assert all(entry["transport_code"] == "network_error" for entry in retries)
    assert SECRET_VALUE not in json.dumps(logs, default=str)


async def test_manifest_recovers_interrupted_connection_after_landed_upload(
    tmp_path: Path,
) -> None:
    site = _sample_site(tmp_path)
    transport = _ScriptedManifestTransport(["put_connection_after_land"])
    r2 = _r2_config(
        SAHAYAK_R2_MAX_RETRIES="1",
        SAHAYAK_R2_RETRY_BACKOFF_SECONDS="0.5",
    )
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    result = await publish_public_site(
        site,
        config=_publish_config(),
        r2_config=r2,
        transport=transport,
        sleep=fake_sleep,
    )
    assert result is not None
    assert result.manifest_already_present is True
    assert sleeps == [0.5]
    stored = transport.objects[(BUCKET, result.manifest_key)].data
    assert hashlib.sha256(stored).hexdigest() == result.manifest_sha256


async def test_manifest_exhausted_transient_head_failure_is_safe_unavailable(
    tmp_path: Path,
) -> None:
    site = _sample_site(tmp_path)
    transport = _ScriptedManifestTransport(["head_timeout", "head_timeout", "head_timeout"])
    r2 = _r2_config(
        SAHAYAK_R2_MAX_RETRIES="2",
        SAHAYAK_R2_RETRY_BACKOFF_SECONDS="0.5",
    )
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with pytest.raises(CloudArtifactError) as excinfo:
        await publish_public_site(
            site,
            config=_publish_config(),
            r2_config=r2,
            transport=transport,
            sleep=fake_sleep,
        )
    exc = excinfo.value
    assert exc.code == "storage_unavailable"
    assert exc.attempts == 3
    assert exc.retryable is True
    assert exc.ambiguous is False
    assert exc.transport_code == "network_error"
    assert sleeps == [0.5, 1.0]
    assert (BUCKET, manifest_key_for_site(PUBLISH_PREFIX, SITE)) not in transport.objects


async def test_manifest_unexpected_error_is_safe_non_retryable_and_logged(
    tmp_path: Path,
) -> None:
    site = _sample_site(tmp_path)
    transport = _UnexpectedManifestPutTransport()
    r2 = _r2_config(SAHAYAK_R2_MAX_RETRIES="2", SAHAYAK_R2_RETRY_BACKOFF_SECONDS="0")
    sleeps: list[float] = []

    async def fake_sleep(delay: float) -> None:
        sleeps.append(delay)

    with capture_logs() as logs:
        with pytest.raises(CloudArtifactError) as excinfo:
            await publish_public_site(
                site,
                config=_publish_config(),
                r2_config=r2,
                transport=transport,
                sleep=fake_sleep,
            )
    exc = excinfo.value
    assert exc.code == "upload_outcome_unknown"
    assert exc.attempts == 1
    assert exc.retryable is False
    assert exc.ambiguous is True
    assert exc.transport_code == "transport_error"
    assert sleeps == []
    rendered = str(exc)
    assert SECRET_VALUE not in rendered
    assert "internal.invalid" not in rendered
    assert exc.__cause__ is None
    assert exc.__suppress_context__ is True
    failed_logs = [
        entry for entry in logs if entry.get("event") == "cloudflare_publish.manifest_failed"
    ]
    assert len(failed_logs) == 1
    assert failed_logs[0]["transport_code"] == "transport_error"
    assert SECRET_VALUE not in json.dumps(logs, default=str)
    assert "internal.invalid" not in json.dumps(logs, default=str)
    assert (BUCKET, manifest_key_for_site(PUBLISH_PREFIX, SITE)) not in transport.objects


def test_build_manifest_rejects_oversized_manifest(tmp_path: Path) -> None:
    config = _publish_config(max_files=HARD_MAX_FILES)
    fake_files = tuple(
        PublicSiteFile(
            path=f"{'a' * 128}/{'b' * 128}/{'c' * 128}/f{index:04d}.html",
            url_path=f"/{'a' * 128}/{'b' * 128}/{'c' * 128}/f{index:04d}.html",
            local_path=tmp_path / "unused.html",
            size=1,
            sha256="0" * 64,
            content_type="text/html",
        )
        for index in range(1000)
    )
    with pytest.raises(PublicSitePublishError) as excinfo:
        _build_manifest(config, fake_files)
    assert excinfo.value.code == "manifest_too_large"
    assert MAX_MANIFEST_BYTES == 512 * 1024


def test_publish_cli_disabled_and_config_error_never_print_secrets(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    for name in (
        *ENV_NAMES.values(),
        *[
            f"SAHAYAK_R2_{part}"
            for part in ("ENABLED", "ENDPOINT", "BUCKET", "ACCESS_KEY_ID", "SECRET_ACCESS_KEY")
        ],
    ):
        monkeypatch.delenv(name, raising=False)
    assert publish_cli_main([str(tmp_path)]) == 2
    captured = capsys.readouterr()
    assert "disabled" in captured.out
    assert "failed" not in captured.err

    monkeypatch.setenv("SAHAYAK_CF_PUBLISH_ENABLED", "true")
    monkeypatch.setenv("SAHAYAK_CF_PUBLISH_SITE", SITE)
    monkeypatch.setenv("SAHAYAK_R2_ENABLED", "false")
    monkeypatch.setenv("SAHAYAK_R2_SECRET_ACCESS_KEY", SECRET_VALUE)
    assert publish_cli_main([str(tmp_path)]) == 1
    captured = capsys.readouterr()
    assert "[configuration_invalid]" in captured.err
    assert SECRET_VALUE not in captured.out
    assert SECRET_VALUE not in captured.err


def test_imports_are_lazy_and_offline() -> None:
    script = (
        "import sys\n"
        "attempts = []\n"
        "def hook(event, args):\n"
        "    if event in {'socket.connect', 'socket.getaddrinfo', 'socket.getnameinfo'}:\n"
        "        attempts.append(event)\n"
        "        raise RuntimeError('network blocked')\n"
        "sys.addaudithook(hook)\n"
        "import core.cloudflare\n"
        "from core.cloudflare import config, publish, publish_site\n"
        "assert 'boto3' not in sys.modules\n"
        "assert 'httpx' not in sys.modules\n"
        "cfg = config.CloudflarePublishConfig.from_env()\n"
        "assert cfg.enabled is True and cfg.site == 'demo'\n"
        "assert not attempts, attempts\n"
        "print('ok')\n"
    )
    env = dict(os.environ)
    env.update(
        {
            "SAHAYAK_R2_ENABLED": "true",
            "SAHAYAK_R2_ENDPOINT": "https://r2.example.invalid",
            "SAHAYAK_R2_BUCKET": BUCKET,
            "SAHAYAK_R2_ACCESS_KEY_ID": ACCESS_VALUE,
            "SAHAYAK_R2_SECRET_ACCESS_KEY": SECRET_VALUE,
            "SAHAYAK_CF_PUBLISH_ENABLED": "true",
            "SAHAYAK_CF_PUBLISH_SITE": SITE,
        }
    )
    proc = subprocess.run(
        [sys.executable, "-c", script],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    assert proc.stdout.strip() == "ok"


def test_cloudflare_publisher_is_operator_cli_only_not_wired_into_apps_or_railway() -> None:
    paths = [REPO_ROOT / "core" / "config.py"]
    for base_rel in ("apps", "deploy/railway"):
        base = REPO_ROOT / base_rel
        if base.exists():
            paths.extend(
                item
                for item in base.rglob("*")
                if item.is_file()
                and item.suffix in {".py", ".sh", ".json", ".toml", ".yaml", ".yml"}
            )
    forbidden = (
        "core.cloudflare",
        "publish_public_site",
        "SAHAYAK_CF_PUBLISH_ENABLED",
        "CloudflarePublishConfig",
        "cloudflare_public",
    )
    for path in paths:
        text = path.read_text(encoding="utf-8", errors="replace")
        rel = path.relative_to(REPO_ROOT).as_posix()
        for token in forbidden:
            assert token not in text, (
                f"{rel} unexpectedly wires optional Cloudflare publishing ({token})"
            )
    assert "sahayak_cf_publish" not in (REPO_ROOT / "core" / "config.py").read_text(
        encoding="utf-8"
    )
    railway_entrypoint = REPO_ROOT / "deploy" / "railway" / "entrypoint.sh"
    if railway_entrypoint.exists():
        assert "cloudflare" not in railway_entrypoint.read_text(encoding="utf-8").lower()


# ── Worker source static checks and mocked execution ─────────────────────────


def test_worker_and_deploy_templates_are_safe_placeholders() -> None:
    source = WORKER_SOURCE.read_text(encoding="utf-8")
    assert "SITE_BUCKET" in source
    assert "SITE_MANIFEST_KEY" in source
    assert "X-Content-Type-Options" in source
    assert "GET" in source and "HEAD" in source
    assert "await fetch(" not in source
    assert "globalThis.fetch" not in source
    assert "XMLHttpRequest" not in source
    assert "WebSocket" not in source
    assert "https://" not in source and "http://" not in source
    assert "eval(" not in source
    assert PUBLIC_MANIFEST_SCHEMA in source
    for content_type in sorted(ALLOWED_CONTENT_TYPES):
        assert f'"{content_type}"' in source, content_type
    assert set(CONTENT_TYPES.values()) == set(ALLOWED_CONTENT_TYPES)
    assert SECRET_VALUE not in source and ACCESS_VALUE not in source

    wrangler = WRANGLER_EXAMPLE.read_text(encoding="utf-8")
    assert "workers_dev = false" in wrangler
    assert 'binding = "SITE_BUCKET"' in wrangler
    assert "replace-with-private-sahayak-bucket" in wrangler
    assert "replace-with-site-slug" in wrangler
    active_lines = [
        line.strip()
        for line in wrangler.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]
    assert not any(line.startswith("routes") for line in active_lines)
    for line in active_lines:
        low = line.lower()
        for forbidden in ("secret", "token", "access_key", "password"):
            assert forbidden not in low
    assert SECRET_VALUE not in wrangler

    env_example = PUBLISH_ENV_EXAMPLE.read_text(encoding="utf-8")
    assert "SAHAYAK_CF_PUBLISH_ENABLED=false" in env_example
    for line in env_example.splitlines():
        if line.strip().startswith("#") or "=" not in line:
            continue
        key, _value = line.split("=", 1)
        assert not any(
            marker in key.upper()
            for marker in ("SECRET", "TOKEN", "PASSWORD", "API_KEY", "ACCESS_KEY")
        )
    assert SECRET_VALUE not in env_example


@pytest.mark.skipif(shutil.which("node") is None, reason="Node.js is not installed")
def test_worker_executes_offline_with_mocked_r2_binding(tmp_path: Path) -> None:
    node = shutil.which("node")
    assert node is not None
    harness = tmp_path / "worker_harness.mjs"
    harness.write_text(_WORKER_HARNESS, encoding="utf-8")
    proc = subprocess.run(
        [node, str(harness), str(WORKER_SOURCE)],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert proc.returncode == 0, f"node failed: {proc.stderr}\n{proc.stdout}"
    results = json.loads(proc.stdout)
    cases = results["cases"]

    root = cases["root_get"]
    assert root["status"] == 200
    assert root["body"] == "<h1>Hello</h1>"
    assert root["headers"]["content-type"] == "text/html; charset=utf-8"
    assert root["headers"]["x-content-type-options"] == "nosniff"
    assert root["headers"]["referrer-policy"] == "no-referrer"
    assert "max-age=60" in root["headers"]["cache-control"]
    assert root["log"] == [
        "sahayak/public/sites/demo/manifest.json",
        "sahayak/public/sites/demo/files/index.html",
    ]

    js = cases["js_get"]
    assert js["status"] == 200
    assert js["headers"]["content-type"] == "text/javascript; charset=utf-8"
    assert js["body"] == "console.log(1);"

    png = cases["png_get"]
    assert png["status"] == 200
    assert png["headers"]["content-type"] == "image/png"

    head = cases["head_root"]
    assert head["status"] == 200
    assert head["body"] == ""
    assert head["headers"]["content-length"] == "14"
    assert head["log"][-1] == "sahayak/public/sites/demo/files/index.html"

    assert cases["query_get"]["status"] == 200
    assert cases["missing_get"]["status"] == 404
    assert cases["encoded_traversal_get"]["status"] == 404
    assert cases["missing_get"]["log"] == ["sahayak/public/sites/demo/manifest.json"]

    post = cases["post_root"]
    assert post["status"] == 405
    assert post["headers"]["allow"] == "GET, HEAD"
    assert post["log"] == []
    put = cases["put_root"]
    assert put["status"] == 405
    assert put["log"] == []

    assert cases["manifest_missing"]["status"] == 404
    too_large = cases["manifest_too_large"]
    assert too_large["status"] == 500
    assert "manifest" in too_large["cancel_log"]
    assert cases["manifest_bad_json"]["status"] == 500
    assert cases["manifest_wrong_schema"]["status"] == 500
    assert cases["manifest_bad_key"]["status"] == 500
    assert cases["manifest_key_outside_prefix"]["status"] == 500
    assert cases["manifest_bad_content_type"]["status"] == 500
    assert cases["manifest_duplicate_path"]["status"] == 500
    assert cases["manifest_bad_path"]["status"] == 500
    assert cases["manifest_too_many_files"]["status"] == 500

    assert cases["missing_object"]["status"] == 404
    mismatch = cases["size_mismatch"]
    assert mismatch["status"] == 502
    assert "sahayak/public/sites/demo/files/index.html" in mismatch["cancel_log"]
    assert cases["response_limit"]["status"] == 500
    assert cases["response_limit"]["log"] == ["sahayak/public/sites/demo/manifest.json"]
    assert cases["bad_limit"]["status"] == 500
    assert cases["bad_limit"]["log"] == []
    assert cases["missing_bucket"]["status"] == 500
    assert cases["bad_manifest_key"]["status"] == 500
    assert cases["non_manifest_key"]["status"] == 500
    assert cases["no_index"]["status"] == 404
    assert cases["long_path"]["status"] == 404
    assert cases["long_path"]["log"] == []
    assert cases["storage_throw"]["status"] == 502
    assert cases["storage_throw"]["body"] == "storage unavailable"
    assert cases["size_mismatch"]["body"] == "object unavailable"
    assert "simulated storage failure" not in json.dumps(cases)


_WORKER_HARNESS = r"""
import { pathToFileURL } from "node:url";

const workerPath = process.argv[2];
const mod = await import(pathToFileURL(workerPath).href);
const worker = mod.default;

const SCHEMA = "sahayak.cloudflare-public-site.v1";
const MANIFEST_KEY = "sahayak/public/sites/demo/manifest.json";
const FILES = {
  "/index.html": {
    key: "sahayak/public/sites/demo/files/index.html",
    text: "<h1>Hello</h1>",
    content_type: "text/html",
  },
  "/assets/app.js": {
    key: "sahayak/public/sites/demo/files/assets/app.js",
    text: "console.log(1);",
    content_type: "text/javascript",
  },
  "/logo.png": {
    key: "sahayak/public/sites/demo/files/logo.png",
    text: "PNGDATA",
    content_type: "image/png",
  },
};

const enc = (value) => new TextEncoder().encode(value);
const sizeOf = (value) => enc(value).length;

function manifestFiles() {
  return Object.entries(FILES).map(([path, file]) => ({
    path,
    key: file.key,
    size: sizeOf(file.text),
    sha256: "0".repeat(64),
    content_type: file.content_type,
  }));
}

function makeManifest(overrides = {}) {
  return {
    schema: overrides.schema ?? SCHEMA,
    site: "demo",
    files: overrides.files ?? manifestFiles(),
  };
}

function makeEnv(options = {}) {
  const objects = new Map();
  const log = [];
  const cancelLog = [];
  if (Object.prototype.hasOwnProperty.call(options, "manifestRaw")) {
    const raw = options.manifestRaw;
    if (raw && raw.body && typeof raw.body.cancel === "function") {
      const originalCancel = raw.body.cancel.bind(raw.body);
      raw.body.cancel = (...args) => {
        cancelLog.push("manifest");
        return originalCancel(...args);
      };
    }
    objects.set(MANIFEST_KEY, { raw });
  } else if (options.manifestText !== undefined) {
    objects.set(MANIFEST_KEY, {
      text: options.manifestText,
      size: options.manifestSize ?? sizeOf(options.manifestText),
    });
  } else if (!options.omitManifest) {
    objects.set(MANIFEST_KEY, {
      text: JSON.stringify(makeManifest()),
      size: sizeOf(JSON.stringify(makeManifest())),
    });
  }
  for (const [path, file] of Object.entries(FILES)) {
    if (options.omitFile === path) {
      continue;
    }
    objects.set(file.key, {
      text: file.text,
      size: options.fileSizeOverride?.[path] ?? sizeOf(file.text),
      cancelKey: file.key,
    });
  }
  const bucket = {
    async get(key) {
      log.push(key);
      if (options.throwOnGet) {
        throw new Error("simulated storage failure");
      }
      const item = objects.get(key);
      if (!item) {
        return null;
      }
      if (item.raw) {
        return item.raw;
      }
      const body = new ReadableStream({
        start(controller) {
          controller.enqueue(enc(item.text));
          controller.close();
        },
        cancel() {
          cancelLog.push(item.cancelKey ?? key);
        },
      });
      return {
        size: item.size,
        body,
        async text() {
          return item.text;
        },
      };
    },
  };
  const env = {
    SITE_BUCKET: bucket,
    SITE_MANIFEST_KEY: MANIFEST_KEY,
    MAX_RESPONSE_BYTES: "10485760",
    MAX_MANIFEST_BYTES: "524288",
    ...(options.vars ?? {}),
  };
  if (options.noBucket) {
    delete env.SITE_BUCKET;
  }
  return { env, log, cancelLog };
}

const results = {};

async function runCase(name, options = {}) {
  const { env, log, cancelLog } = makeEnv(options.envOptions ?? {});
  if (options.mutateEnv) {
    options.mutateEnv(env);
  }
  const method = options.method ?? "GET";
  const path = options.path ?? "/";
  const request = new Request("https://public.example" + path, { method });
  try {
    const response = await worker.fetch(request, env, {});
    let body = "";
    if (method !== "HEAD") {
      body = await response.text();
    }
    const headers = {};
    for (const name of [
      "content-type",
      "content-length",
      "cache-control",
      "x-content-type-options",
      "referrer-policy",
      "allow",
    ]) {
      headers[name] = response.headers.get(name);
    }
    results[name] = {
      status: response.status,
      body,
      headers,
      log,
      cancel_log: cancelLog,
    };
  } catch (error) {
    results[name] = { threw: String(error && error.name) };
  }
}

await runCase("root_get");
await runCase("js_get", { path: "/assets/app.js" });
await runCase("png_get", { path: "/logo.png" });
await runCase("head_root", { method: "HEAD" });
await runCase("query_get", { path: "/?cache=1" });
await runCase("missing_get", { path: "/missing.txt" });
await runCase("encoded_traversal_get", { path: "/%2e%2e/not-published.txt" });
await runCase("post_root", { method: "POST" });
await runCase("put_root", { method: "PUT" });
await runCase("manifest_missing", { envOptions: { omitManifest: true } });
await runCase("manifest_too_large", {
  envOptions: {
    manifestRaw: {
      size: 999999,
      body: { cancel: () => { return Promise.resolve(); } },
      text: () => { throw new Error("must not read oversized manifest"); },
    },
  },
});
await runCase("manifest_bad_json", { envOptions: { manifestText: "{not json" } });
await runCase("manifest_wrong_schema", {
  envOptions: { manifestText: JSON.stringify(makeManifest({ schema: "other" })) },
});
await runCase("manifest_bad_key", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: [
          {
            ...manifestFiles()[0],
            key: "sahayak/artifacts/tasks/x/manifest.json",
          },
        ],
      }),
    ),
  },
});
await runCase("manifest_key_outside_prefix", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: [
          {
            ...manifestFiles()[0],
            key: "sahayak/public/sites/other/files/index.html",
          },
        ],
      }),
    ),
  },
});
await runCase("manifest_bad_content_type", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: [{ ...manifestFiles()[0], content_type: "application/octet-stream" }],
      }),
    ),
  },
});
await runCase("manifest_duplicate_path", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: [manifestFiles()[0], manifestFiles()[0]],
      }),
    ),
  },
});
await runCase("manifest_bad_path", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: [{ ...manifestFiles()[0], path: "index.html" }],
      }),
    ),
  },
});
await runCase("manifest_too_many_files", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: Array.from({ length: 257 }, (_, index) => ({
          path: `/f${index}.html`,
          key: `sahayak/public/sites/demo/files/f${index}.html`,
          size: 1,
          sha256: "0".repeat(64),
          content_type: "text/html",
        })),
      }),
    ),
  },
});
await runCase("missing_object", {
  path: "/assets/app.js",
  envOptions: { omitFile: "/assets/app.js" },
});
await runCase("size_mismatch", {
  envOptions: { fileSizeOverride: { "/index.html": 999 } },
});
await runCase("response_limit", {
  envOptions: { vars: { MAX_RESPONSE_BYTES: "5" } },
});
await runCase("bad_limit", {
  envOptions: { vars: { MAX_RESPONSE_BYTES: "abc" } },
});
await runCase("missing_bucket", { envOptions: { noBucket: true } });
await runCase("bad_manifest_key", {
  mutateEnv: (env) => {
    env.SITE_MANIFEST_KEY = "not a valid key";
  },
});
await runCase("non_manifest_key", {
  mutateEnv: (env) => {
    env.SITE_MANIFEST_KEY = "sahayak/public/sites/demo/other.json";
  },
});
await runCase("no_index", {
  envOptions: {
    manifestText: JSON.stringify(
      makeManifest({
        files: [
          {
            path: "/other.html",
            key: "sahayak/public/sites/demo/files/other.html",
            size: 2,
            sha256: "0".repeat(64),
            content_type: "text/html",
          },
        ],
      }),
    ),
  },
});
await runCase("long_path", { path: "/" + "a".repeat(1100) + ".html" });
await runCase("storage_throw", { envOptions: { throwOnGet: true } });

process.stdout.write(JSON.stringify({ cases: results }));
"""
