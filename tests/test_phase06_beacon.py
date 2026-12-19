"""Phase 06: optional Beacon publishing adapter (offline, deterministic).

No test creates an account, uses a real credential, or makes a network call.
All HTTP traffic goes through ``httpx.MockTransport`` and local site fixtures
live under pytest's temporary directories.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
from pathlib import Path
from typing import Any

import httpx
import pytest

from core.publishing.beacon import (
    BEACON_BASE_URL,
    BeaconConfig,
    BeaconConfigurationError,
    BeaconError,
    BeaconHttpError,
    BeaconNetworkError,
    BeaconOutcomeUnknownError,
    BeaconPublisher,
    BeaconResponseError,
    BeaconResponseTooLargeError,
    BeaconTimeoutError,
    InvalidFinalizeUrlError,
    InvalidManifestError,
    InvalidSiteDirectoryError,
    InvalidSlugError,
    InvalidUploadUrlError,
    SiteTooLargeError,
    TooManyFilesError,
    build_site_manifest,
    content_type_for,
    publish_generated_site,
    safe_log_fields,
    slug_is_valid,
    validate_site_path,
)
from core.publishing.beacon.config import ENV_NAMES

API_KEY = "chk_offline_placeholder_value_0000"
LEAK_MARKER = "must-never-appear-in-errors-or-logs-9876543210"
UPLOAD_HOST = "https://account.r2.cloudflarestorage.com"
SLUG = "demo-site-01"


@pytest.fixture(autouse=True)
def _clear_beacon_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    for name in ENV_NAMES.values():
        monkeypatch.delenv(name, raising=False)


def _config(**overrides: Any) -> BeaconConfig:
    values: dict[str, Any] = {
        "enabled": True,
        "api_key": API_KEY,
        "slug": SLUG,
        "timeout_seconds": 5.0,
        "max_site_bytes": 1024 * 1024,
        "max_files": 100,
        "max_response_bytes": 64 * 1024,
    }
    values.update(overrides)
    return BeaconConfig(**values)


def _make_site(
    root: Path,
    files: dict[str, bytes] | None = None,
    *,
    name: str = "site",
) -> Path:
    site_dir = root / name
    site_dir.mkdir(parents=True)
    selected = files or {
        "index.html": b"<!doctype html><h1>Sahayak</h1>",
        "assets/app.js": b"console.log('ok');",
        "styles.css": b"body { color: #142B43; }",
    }
    for relative, data in selected.items():
        destination = site_dir / Path(*relative.split("/"))
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    return site_dir


def _sha(data: bytes) -> str:
    return "sha256:" + hashlib.sha256(data).hexdigest()


class FakeBeacon:
    """In-memory Beacon API double with scripted errors and request capture."""

    def __init__(self, **options: Any) -> None:
        self.slug = options.pop("slug", SLUG)
        self.existing = options.pop("existing", False)
        self.skipped = set(options.pop("skipped", ()))
        self.upload_url_override = options.pop("upload_url_override", None)
        self.finalize_url_override = options.pop("finalize_url_override", None)
        self.upload_method_override = options.pop("upload_method_override", "put")
        self.create_status = options.pop("create_status", 200)
        self.create_error_body = options.pop("create_error_body", None)
        self.finalize_status = options.pop("finalize_status", 200)
        self.finalize_error_body = options.pop("finalize_error_body", None)
        self.finalize_raise = options.pop("finalize_raise", None)
        self.create_raise = options.pop("create_raise", None)
        self.upload_status = options.pop("upload_status", 200)
        self.get_status = options.pop("get_status", None)
        self.create_body_override = options.pop("create_body_override", None)
        self.create_huge = options.pop("create_huge", False)
        self.delay = options.pop("delay", None)
        self.pending_paths_override = options.pop("pending_paths_override", None)
        self.finalize_version_status = options.pop("finalize_version_status", "live")
        self.payloads: list[dict[str, Any]] = []
        self.calls: list[tuple[str, str, dict[str, str], bytes]] = []
        self.uploads: dict[str, tuple[bytes, str]] = {}
        self.version_id = "01JQTESTVERSION0001"
        self.uploaded_urls: list[str] = []
        assert not options

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self._handle)

    async def _handle(self, request: httpx.Request) -> httpx.Response:
        body = await request.aread()
        self.calls.append((request.method, str(request.url), dict(request.headers), body))
        if self.delay is not None:
            await asyncio.sleep(self.delay)
        path = request.url.path
        method = request.method
        if method == "GET" and path == f"/v1/sites/{self.slug}":
            if self.get_status is not None:
                return httpx.Response(self.get_status, json={"error": "not_found"})
            if not self.existing:
                return httpx.Response(404, json={"error": "not_found"})
            return httpx.Response(
                200,
                json={
                    "site": {
                        "slug": self.slug,
                        "url": f"https://{self.slug}.beacon.host",
                    },
                    "currentVersion": None,
                },
            )
        if method == "POST" and path in {"/v1/sites", f"/v1/sites/{self.slug}/versions"}:
            context = "update" if path.endswith("/versions") else "create"
            if self.create_raise is not None and context == "create":
                raise self.create_raise
            if not 200 <= self.create_status < 300:
                payload = self.create_error_body or {
                    "error": "unauthorized",
                    "code": "unauthorized",
                }
                return httpx.Response(
                    self.create_status,
                    content=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"},
                )
            manifest = json.loads(body.decode("utf-8"))
            self.payloads.append(manifest)
            if self.create_body_override is not None:
                return httpx.Response(
                    200,
                    content=json.dumps(self.create_body_override).encode(),
                    headers={"Content-Type": "application/json"},
                )
            if self.create_huge:
                return httpx.Response(
                    200,
                    content=b"{" + b" " * 4096 + b"}",
                    headers={"Content-Type": "application/json"},
                )
            return self._create_response(manifest)
        if method == "PUT" and request.url.host.endswith(".r2.cloudflarestorage.com"):
            self.uploaded_urls.append(str(request.url))
            if not 200 <= self.upload_status < 300:
                return httpx.Response(self.upload_status, content=b"error")
            prefix = f"/bucket/{self.slug}/"
            relative = path[len(prefix) :]
            self.uploads[relative] = (
                body,
                request.headers.get("content-type", ""),
            )
            return httpx.Response(200)
        if (
            method == "POST"
            and path.startswith(f"/v1/sites/{self.slug}/versions/")
            and path.endswith("/finalize")
        ):
            if self.finalize_raise is not None:
                raise self.finalize_raise
            if not 200 <= self.finalize_status < 300:
                payload = self.finalize_error_body or {"error": "server_error"}
                return httpx.Response(
                    self.finalize_status,
                    content=json.dumps(payload).encode(),
                    headers={"Content-Type": "application/json"},
                )
            return httpx.Response(
                200,
                json={
                    "site": {
                        "slug": self.slug,
                        "url": f"https://{self.slug}.beacon.host",
                    },
                    "version": {
                        "id": self.version_id,
                        "status": self.finalize_version_status,
                    },
                },
            )
        raise AssertionError(f"unexpected request: {method} {request.url}")

    def _create_response(self, manifest: dict[str, Any]) -> httpx.Response:
        files = manifest.get("files", [])
        pending = []
        skipped = []
        for entry in files:
            relative = entry["path"]
            if self.pending_paths_override is not None:
                if relative not in self.pending_paths_override:
                    continue
            if relative in self.skipped:
                skipped.append({"path": relative, "reason": "already-stored"})
                continue
            upload_url = self.upload_url_override or (
                f"{UPLOAD_HOST}/bucket/{self.slug}/{relative}?X-Amz-Signature=offline"
            )
            pending.append(
                {
                    "path": relative,
                    "uploadUrl": upload_url,
                    "uploadMethod": self.upload_method_override,
                }
            )
        finalize_url = self.finalize_url_override or (
            f"/v1/sites/{self.slug}/versions/{self.version_id}/finalize"
        )
        return httpx.Response(
            200,
            json={
                "site": {
                    "id": "site-id-1",
                    "slug": self.slug,
                    "url": f"https://{self.slug}.beacon.host",
                },
                "version": {"id": self.version_id, "finalizeUrl": finalize_url},
                "uploads": {"pending": pending, "skipped": skipped},
            },
        )


def _find_call(
    fake: FakeBeacon, method: str, fragment: str
) -> tuple[str, str, dict[str, str], bytes]:
    for call in fake.calls:
        if call[0] == method and fragment in call[1]:
            return call
    raise AssertionError(f"no call matching {method} {fragment}")


# ── configuration ──────────────────────────────────────────────────────────


def test_config_disabled_by_default_and_hides_api_key() -> None:
    assert BEACON_BASE_URL == "https://beacon.host"
    config = BeaconConfig.from_env({})
    assert config.enabled is False
    assert config.api_key == ""
    assert config.slug == ""
    assert config.update_existing is False
    assert "offline_placeholder" not in repr(config)
    secret_config = BeaconConfig(enabled=False, api_key="not-printed-anywhere")
    assert "not-printed-anywhere" not in repr(secret_config)
    assert "not-printed-anywhere" not in str(secret_config)


def test_config_loads_placeholders_from_environment() -> None:
    config = BeaconConfig.from_env(
        {
            "SAHAYAK_BEACON_ENABLED": "true",
            "SAHAYAK_BEACON_API_KEY": API_KEY,
            "SAHAYAK_BEACON_SLUG": "my-site-01",
            "SAHAYAK_BEACON_UPDATE_EXISTING": "yes",
            "SAHAYAK_BEACON_TIMEOUT_SECONDS": "12.5",
            "SAHAYAK_BEACON_MAX_SITE_BYTES": "2048",
            "SAHAYAK_BEACON_MAX_FILES": "5",
            "SAHAYAK_BEACON_MAX_RESPONSE_BYTES": "8192",
        }
    )
    assert config.enabled is True
    assert config.api_key == API_KEY
    assert config.slug == "my-site-01"
    assert config.update_existing is True
    assert config.timeout_seconds == 12.5
    assert config.max_site_bytes == 2048
    assert config.max_files == 5
    assert config.max_response_bytes == 8192
    assert API_KEY not in repr(config)


def test_config_enabled_requires_api_key_without_echoing_value() -> None:
    with pytest.raises(BeaconConfigurationError) as excinfo:
        BeaconConfig.from_env({"SAHAYAK_BEACON_ENABLED": "true"})
    assert "SAHAYAK_BEACON_API_KEY" in str(excinfo.value)
    assert LEAK_MARKER not in str(excinfo.value)

    bad = f"{LEAK_MARKER}!invalid"
    with pytest.raises(BeaconConfigurationError) as excinfo:
        BeaconConfig.from_env({"SAHAYAK_BEACON_ENABLED": "true", "SAHAYAK_BEACON_API_KEY": bad})
    assert "SAHAYAK_BEACON_API_KEY" in str(excinfo.value)
    assert LEAK_MARKER not in str(excinfo.value)
    assert bad not in str(excinfo.value)


@pytest.mark.parametrize(
    "overrides, variable",
    [
        ({"timeout_seconds": 0}, "SAHAYAK_BEACON_TIMEOUT_SECONDS"),
        ({"timeout_seconds": 121}, "SAHAYAK_BEACON_TIMEOUT_SECONDS"),
        ({"timeout_seconds": float("nan")}, "SAHAYAK_BEACON_TIMEOUT_SECONDS"),
        ({"max_site_bytes": 0}, "SAHAYAK_BEACON_MAX_SITE_BYTES"),
        ({"max_site_bytes": 100 * 1024 * 1024 + 1}, "SAHAYAK_BEACON_MAX_SITE_BYTES"),
        ({"max_files": 0}, "SAHAYAK_BEACON_MAX_FILES"),
        ({"max_files": 10_001}, "SAHAYAK_BEACON_MAX_FILES"),
        ({"max_response_bytes": 100}, "SAHAYAK_BEACON_MAX_RESPONSE_BYTES"),
        ({"slug": "Bad_Slug"}, "SAHAYAK_BEACON_SLUG"),
        ({"slug": "ab"}, "SAHAYAK_BEACON_SLUG"),
    ],
)
def test_config_rejects_out_of_range_values(overrides: dict[str, Any], variable: str) -> None:
    with pytest.raises(BeaconConfigurationError) as excinfo:
        _config(**overrides)
    assert variable in str(excinfo.value)


def test_config_update_existing_requires_slug_and_from_settings() -> None:
    with pytest.raises(BeaconConfigurationError) as excinfo:
        _config(slug="", update_existing=True)
    assert "SAHAYAK_BEACON_SLUG" in str(excinfo.value)

    class FakeSettings:
        sahayak_beacon_enabled = False
        sahayak_beacon_timeout_seconds = 3
        sahayak_beacon_max_files = 7

    settings_config = BeaconConfig.from_settings(FakeSettings())
    assert settings_config.enabled is False
    assert settings_config.timeout_seconds == 3.0
    assert settings_config.max_files == 7


def test_disabled_publish_returns_none_without_reading_or_network(
    tmp_path: Path,
) -> None:
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        raise AssertionError("network must not be used while disabled")

    config = BeaconConfig(enabled=False, api_key="", slug="")
    result = asyncio.run(
        publish_generated_site(
            tmp_path / "does-not-exist",
            config=config,
            transport=httpx.MockTransport(handler),
        )
    )
    assert result is None
    assert calls == []
    assert not (tmp_path / "does-not-exist").exists()

    with pytest.raises(BeaconConfigurationError):
        BeaconPublisher(config)


def test_disabled_publish_via_env_without_credentials(tmp_path: Path) -> None:
    result = asyncio.run(
        publish_generated_site(
            tmp_path / "missing",
            config=BeaconConfig.from_env({"SAHAYAK_BEACON_ENABLED": "false"}),
        )
    )
    assert result is None


# ── manifest validation ────────────────────────────────────────────────────


def test_manifest_is_deterministic_and_hashes_exact_bytes(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    manifest = build_site_manifest(site, max_files=100, max_site_bytes=1024 * 1024)
    assert [item.path for item in manifest.files] == [
        "assets/app.js",
        "index.html",
        "styles.css",
    ]
    assert manifest.total_bytes == sum(item.size for item in manifest.files)
    assert manifest.files[0].content_type == "text/javascript; charset=utf-8"
    assert manifest.files[1].content_type == "text/html; charset=utf-8"
    assert manifest.files[2].content_type == "text/css; charset=utf-8"
    for item in manifest.files:
        assert item.hash.startswith("sha256:")
        assert len(item.hash) == 71
        assert item.data == (site / Path(*item.path.split("/"))).read_bytes()
        assert item.hash == _sha(item.data)
    assert manifest.api_files()[1] == {
        "path": "index.html",
        "size": manifest.files[1].size,
        "contentType": "text/html; charset=utf-8",
        "hash": manifest.files[1].hash,
    }
    second = build_site_manifest(site, max_files=100, max_site_bytes=1024 * 1024)
    assert manifest.digest() == second.digest()
    assert manifest.api_files() == second.api_files()
    assert content_type_for("file.unknown") == "application/octet-stream"


def test_manifest_requires_index_html_and_refuses_empty(
    tmp_path: Path,
) -> None:
    with pytest.raises(InvalidSiteDirectoryError):
        build_site_manifest(tmp_path / "missing", max_files=10, max_site_bytes=100)
    file_path = tmp_path / "not-a-dir"
    file_path.write_text("x", encoding="utf-8")
    with pytest.raises(InvalidSiteDirectoryError):
        build_site_manifest(file_path, max_files=10, max_site_bytes=100)

    empty = tmp_path / "empty"
    empty.mkdir()
    with pytest.raises(InvalidManifestError):
        build_site_manifest(empty, max_files=10, max_site_bytes=100)

    no_index = _make_site(tmp_path, {"about.html": b"<h1>About</h1>"}, name="no-index")
    with pytest.raises(InvalidManifestError) as excinfo:
        build_site_manifest(no_index, max_files=10, max_site_bytes=100)
    assert "index.html" in str(excinfo.value)


def test_manifest_ignores_only_documented_excluded_top_level_dirs(
    tmp_path: Path,
) -> None:
    site = _make_site(tmp_path)
    (site / ".git").mkdir()
    (site / ".git" / "config").write_text("secret", encoding="utf-8")
    (site / ".beacon").mkdir()
    (site / ".beacon" / "config.json").write_text("{}", encoding="utf-8")
    (site / ".well-known").mkdir()
    (site / ".well-known" / "security.txt").write_text("ok", encoding="utf-8")
    manifest = build_site_manifest(site, max_files=10, max_site_bytes=1024 * 1024)
    paths = {item.path for item in manifest.files}
    assert ".well-known/security.txt" in paths
    assert not any(path.startswith((".git/", ".beacon/")) for path in paths)


@pytest.mark.parametrize(
    "path",
    [
        "",
        "/index.html",
        "index.html/",
        "../index.html",
        "assets/../index.html",
        "./index.html",
        "assets//app.js",
        "assets\\app.js",
        "a:b",
        "file?.js",
        "file#x.js",
        "file%20.js",
        "nul",
        "CON.txt",
        "trailing.",
        "trailing ",
        "bad\x00name",
        "bad\nname",
    ],
)
def test_validate_site_path_rejects_unsafe_paths(path: str) -> None:
    with pytest.raises(InvalidManifestError):
        validate_site_path(path)


def test_validate_site_path_accepts_nested_and_bangla_names() -> None:
    assert validate_site_path("index.html") == "index.html"
    assert validate_site_path("assets/app.js") == "assets/app.js"
    assert validate_site_path("docs/প্রতিবেদন.html") == "docs/প্রতিবেদন.html"


def test_manifest_enforces_size_and_file_limits(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    with pytest.raises(TooManyFilesError):
        build_site_manifest(site, max_files=1, max_site_bytes=1024 * 1024)
    with pytest.raises(SiteTooLargeError):
        build_site_manifest(site, max_files=10, max_site_bytes=10)
    with pytest.raises(InvalidManifestError):
        build_site_manifest(site, max_files=0, max_site_bytes=100)


def test_manifest_rejects_symlinks(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    outside = tmp_path / "outside.txt"
    outside.write_text("outside site", encoding="utf-8")
    link = site / "outside.txt"
    try:
        os.symlink(outside, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not permitted on this host")
    with pytest.raises(InvalidManifestError):
        build_site_manifest(site, max_files=10, max_site_bytes=1024 * 1024)


# ── publish workflow and HTTP contract ─────────────────────────────────────


def test_publish_full_workflow_uses_verified_endpoints_and_redacts_upload_auth(
    tmp_path: Path,
) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon()
    result = asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    assert result is not None
    assert result.url == f"https://{SLUG}.beacon.host"
    assert result.slug == SLUG
    assert result.version_id == fake.version_id
    assert result.file_count == 3
    assert result.total_bytes == sum(len(v) for v in site_file_bytes(site).values())
    assert result.skipped_files == 0
    assert result.updated is False
    assert len(result.manifest_digest) == 64

    # POST /v1/sites with Auth + client id + deterministic manifest JSON.
    create = _find_call(fake, "POST", "/v1/sites")
    assert create[1] == "https://beacon.host/v1/sites"
    assert create[2]["authorization"] == f"Bearer {API_KEY}"
    assert create[2]["x-beacon-client"].startswith("sahayak/")
    assert create[2]["content-type"] == "application/json"
    payload = json.loads(create[3].decode("utf-8"))
    assert payload["slug"] == SLUG
    assert [entry["path"] for entry in payload["files"]] == [
        "assets/app.js",
        "index.html",
        "styles.css",
    ]
    for entry in payload["files"]:
        assert set(entry) == {"path", "size", "contentType", "hash"}
        assert entry["hash"] == _sha(site_file_bytes(site)[entry["path"]])

    # PUT each pending file to the presigned URL without API credentials.
    uploads = [call for call in fake.calls if call[0] == "PUT"]
    assert len(uploads) == 3
    assert fake.uploads == {
        path: (data, content_type_for(path)) for path, data in site_file_bytes(site).items()
    }
    for call in uploads:
        assert "authorization" not in call[2]
        assert "x-beacon-client" not in call[2]
        assert call[1].startswith(UPLOAD_HOST)
        assert "X-Amz-Signature=offline" in call[1]

    # Finalize the returned relative finalizeUrl on beacon.host.
    finalize = _find_call(fake, "POST", "/finalize")
    assert finalize[1] == (
        f"https://beacon.host/v1/sites/{SLUG}/versions/{fake.version_id}/finalize"
    )
    assert finalize[2]["authorization"] == f"Bearer {API_KEY}"
    assert all("/v1/sites" in call[1] or call[0] == "PUT" for call in fake.calls)
    assert not any("claim" in call[1] for call in fake.calls)


def site_file_bytes(site: Path) -> dict[str, bytes]:
    return {
        "index.html": (site / "index.html").read_bytes(),
        "assets/app.js": (site / "assets" / "app.js").read_bytes(),
        "styles.css": (site / "styles.css").read_bytes(),
    }


def test_publish_skips_files_server_already_has(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(skipped={"assets/app.js"})
    result = asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    assert result is not None
    assert result.skipped_files == 1
    assert set(fake.uploads) == {"index.html", "styles.css"}
    assert len([call for call in fake.calls if call[0] == "PUT"]) == 2


def test_publish_auto_generated_slug_omits_slug_from_create_payload(
    tmp_path: Path,
) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(slug="quiet-river-42")
    config = _config(slug="")
    result = asyncio.run(publish_generated_site(site, config=config, transport=fake.transport))
    assert result is not None
    assert result.slug == "quiet-river-42"
    assert result.url == "https://quiet-river-42.beacon.host"
    payload = json.loads(_find_call(fake, "POST", "/v1/sites")[3].decode("utf-8"))
    assert "slug" not in payload


def test_publish_update_existing_site_uses_versions_endpoint(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(existing=True)
    config = _config(update_existing=True)
    result = asyncio.run(publish_generated_site(site, config=config, transport=fake.transport))
    assert result is not None
    assert result.updated is True
    lookup = _find_call(fake, "GET", f"/v1/sites/{SLUG}")
    assert lookup[2]["authorization"] == f"Bearer {API_KEY}"
    update = _find_call(fake, "POST", f"/v1/sites/{SLUG}/versions")
    payload = json.loads(update[3].decode("utf-8"))
    assert "slug" not in payload
    assert not any(
        call[0] == "POST" and call[1] == "https://beacon.host/v1/sites" for call in fake.calls
    )


def test_publish_update_existing_creates_when_get_returns_404(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(existing=False)
    config = _config(update_existing=True)
    result = asyncio.run(publish_generated_site(site, config=config, transport=fake.transport))
    assert result is not None
    assert result.updated is False
    assert any(call[0] == "GET" for call in fake.calls)
    assert any(
        call[0] == "POST" and call[1] == "https://beacon.host/v1/sites" for call in fake.calls
    )


def test_publish_slug_override_and_invalid_slug(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(slug="other-site-02")
    result = asyncio.run(
        publish_generated_site(
            site, config=_config(), transport=fake.transport, slug="other-site-02"
        )
    )
    assert result is not None and result.slug == "other-site-02"
    with pytest.raises(InvalidSlugError):
        asyncio.run(
            publish_generated_site(
                site, config=_config(), transport=fake.transport, slug="Bad_Slug"
            )
        )
    assert slug_is_valid("abc") and not slug_is_valid("ab")


# ── response / URL validation and errors ───────────────────────────────────


@pytest.mark.parametrize(
    "bad_url",
    [
        "http://account.r2.cloudflarestorage.com/bucket/x",
        "https://evil.example/bucket/x",
        "https://account.r2.cloudflarestorage.com.evil.example/bucket/x",
        "https://user:pass@account.r2.cloudflarestorage.com/bucket/x",
        "https://account.r2.cloudflarestorage.com:8443/bucket/x",
    ],
)
def test_untrusted_upload_url_is_refused_before_put(tmp_path: Path, bad_url: str) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(upload_url_override=bad_url)
    with pytest.raises(InvalidUploadUrlError) as excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    assert bad_url not in str(excinfo.value)
    assert not any(call[0] == "PUT" for call in fake.calls)


@pytest.mark.parametrize(
    "bad_finalize",
    [
        "https://evil.example/v1/sites/demo-site-01/versions/01JQTESTVERSION0001/finalize",
        "http://beacon.host/v1/sites/demo-site-01/versions/01JQTESTVERSION0001/finalize",
        "/v1/sites/demo-site-01/versions/01JQTESTVERSION0001/rollback",
        "/v1/sites/demo-site-01/versions/../finalize",
        "/v1/sites/demo-site-01/versions/01JQTESTVERSION0001/finalize?redirect=x",
    ],
)
def test_untrusted_finalize_url_is_refused_before_request(
    tmp_path: Path, bad_finalize: str
) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(finalize_url_override=bad_finalize)
    with pytest.raises(InvalidFinalizeUrlError):
        asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    assert not any(call[0] == "POST" and call[1].endswith("/finalize") for call in fake.calls)


@pytest.mark.parametrize(
    "override, expected_code",
    [
        ({"pending_paths_override": {"index.html"}}, "invalid_response"),
        ({"upload_method_override": "multipart"}, "invalid_response"),
        (
            {
                "create_body_override": {
                    "site": {
                        "slug": "demo-site-01",
                        "url": "https://evil.example/demo-site-01",
                    },
                    "version": {
                        "id": "01JQTESTVERSION0001",
                        "finalizeUrl": "/v1/sites/demo-site-01/versions/01JQTESTVERSION0001/finalize",
                    },
                    "uploads": {"pending": [], "skipped": []},
                }
            },
            "invalid_response",
        ),
    ],
)
def test_malformed_create_responses_fail_closed(
    tmp_path: Path, override: dict[str, Any], expected_code: str
) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(**override)
    with pytest.raises(BeaconError) as excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    assert excinfo.value.code == expected_code
    assert str(excinfo.value).find(API_KEY) == -1


@pytest.mark.parametrize("status", [401, 409, 422, 429])
def test_http_errors_expose_only_safe_fields(tmp_path: Path, status: int) -> None:
    site = _make_site(tmp_path)
    error_body = {
        "error": "unauthorized",
        "code": "content_blocked" if status == 422 else "unauthorized",
        "detail": LEAK_MARKER,
        "retryable": status == 429,
    }
    fake = FakeBeacon(create_status=status, create_error_body=error_body)
    with pytest.raises(BeaconHttpError) as excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    error = excinfo.value
    assert error.status == status
    assert error.provider_code == error_body["code"]
    assert error.retryable is (status == 429)
    assert error.ambiguous is False
    assert LEAK_MARKER not in str(error)
    assert API_KEY not in str(error)
    fields = safe_log_fields(error)
    assert set(fields) <= {"error_code", "retryable", "ambiguous", "status", "provider_code"}
    assert LEAK_MARKER not in repr(fields)
    assert API_KEY not in repr(fields)
    assert "response" not in fields


def test_upload_failure_never_contains_presigned_url_or_key(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(upload_status=500)
    with pytest.raises(BeaconHttpError) as excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
    error = excinfo.value
    assert error.status == 500
    assert error.retryable is True
    assert UPLOAD_HOST not in str(error)
    assert "X-Amz-Signature" not in str(error)
    assert API_KEY not in str(error)
    assert not any(call[0] == "POST" and call[1].endswith("/finalize") for call in fake.calls)


def test_response_size_cap_is_enforced(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon(create_huge=True)
    config = _config(max_response_bytes=1024)
    with pytest.raises(BeaconResponseTooLargeError) as excinfo:
        asyncio.run(publish_generated_site(site, config=config, transport=fake.transport))
    assert excinfo.value.code == "response_too_large"
    assert not any(call[0] == "PUT" for call in fake.calls)


def test_timeout_and_network_failures_are_safe(tmp_path: Path) -> None:
    site = _make_site(tmp_path)

    slow = FakeBeacon(delay=2.5)
    config = _config(timeout_seconds=1.0)
    with pytest.raises(BeaconTimeoutError) as excinfo:
        asyncio.run(publish_generated_site(site, config=config, transport=slow.transport))
    assert excinfo.value.code == "timeout"
    assert excinfo.value.retryable is True
    assert API_KEY not in str(excinfo.value)
    assert "https://" not in str(excinfo.value)

    network = FakeBeacon(create_raise=httpx.ConnectError("connection failed " + LEAK_MARKER))
    with pytest.raises(BeaconNetworkError) as network_excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=network.transport))
    assert network_excinfo.value.code == "network_error"
    assert network_excinfo.value.retryable is True
    assert LEAK_MARKER not in str(network_excinfo.value)
    assert API_KEY not in str(network_excinfo.value)


def test_finalize_failure_marks_outcome_unknown_only_when_warranted(
    tmp_path: Path,
) -> None:
    site = _make_site(tmp_path)

    timeout = FakeBeacon(finalize_raise=httpx.ReadTimeout("lost " + LEAK_MARKER))
    with pytest.raises(BeaconOutcomeUnknownError) as excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=timeout.transport))
    assert excinfo.value.ambiguous is True
    assert excinfo.value.retryable is False
    assert LEAK_MARKER not in str(excinfo.value)
    assert API_KEY not in str(excinfo.value)

    server = FakeBeacon(finalize_status=500, finalize_error_body={"error": "internal"})
    with pytest.raises(BeaconOutcomeUnknownError) as excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=server.transport))
    assert excinfo.value.ambiguous is True
    assert excinfo.value.status == 500

    rejected = FakeBeacon(
        finalize_status=422,
        finalize_error_body={"error": "content_blocked", "code": "content_blocked"},
    )
    with pytest.raises(BeaconHttpError) as rejected_excinfo:
        asyncio.run(publish_generated_site(site, config=_config(), transport=rejected.transport))
    assert rejected_excinfo.value.ambiguous is False
    assert rejected_excinfo.value.provider_code == "content_blocked"
    assert rejected_excinfo.value.status == 422


def test_safe_log_fields_never_echo_unknown_exception_text() -> None:
    fields = safe_log_fields(RuntimeError(f"secret {LEAK_MARKER} {API_KEY}"))
    assert fields == {
        "error_code": "unexpected_error",
        "error_type": "RuntimeError",
        "ambiguous": False,
    }
    assert LEAK_MARKER not in repr(fields)
    assert API_KEY not in repr(fields)


def test_unexpected_site_url_from_finalize_is_rejected(tmp_path: Path) -> None:
    site = _make_site(tmp_path)
    fake = FakeBeacon()
    # finalize response uses the fake's slug; make slug differ in the response URL
    # by pointing the fake at a different slug while the config keeps the old one.
    fake.slug = "other-site-02"
    with pytest.raises(BeaconResponseError):
        asyncio.run(publish_generated_site(site, config=_config(), transport=fake.transport))
