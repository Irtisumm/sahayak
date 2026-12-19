"""Focused tests for the coding pipeline around the project workspace."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Any

import pytest

from apps.coding_pipeline import (
    CodingPipelineError,
    ManifestError,
    StaticSiteValidationError,
    UnsafeArtifactError,
    build_preview_plan,
    build_project_prompt,
    commit_manifest_artifacts,
    validate_static_site,
)
from apps.project_workspace import (
    ProjectPathError,
    create_project,
    list_versions,
    load_project,
    project_dir,
)


def _write_file(base: Path, relative: str, content: str | bytes) -> Path:
    target = base / relative
    target.parent.mkdir(parents=True, exist_ok=True)
    if isinstance(content, str):
        target.write_text(content, encoding="utf-8")
    else:
        target.write_bytes(content)
    return target


def _artifact(
    source: Path,
    relative_path: str | None = None,
    *,
    declared_size: int | None = None,
    declared_sha256: str | None = None,
) -> dict[str, Any]:
    data = source.read_bytes()
    artifact: dict[str, Any] = {
        "path": str(source.resolve()),
        "size": len(data) if declared_size is None else declared_size,
        "sha256": (
            hashlib.sha256(data).hexdigest()
            if declared_sha256 is None
            else declared_sha256
        ),
    }
    if relative_path is not None:
        artifact["relative_path"] = relative_path
    return artifact


def _site_files(base: Path) -> list[dict[str, Any]]:
    return [
        _artifact(base / "index.html", "index.html"),
        _artifact(base / "assets" / "style.css", "assets/style.css"),
        _artifact(base / "assets" / "app.js", "assets/app.js"),
    ]


def test_first_project_commit_records_immutable_version(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Portfolio Site", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)

    worker = tmp_path / "worker-v1"
    _write_file(
        worker,
        "index.html",
        '<!doctype html><link rel="stylesheet" href="assets/style.css">'
        '<h1>Hello</h1><script src="assets/app.js"></script>',
    )
    _write_file(worker, "assets/style.css", "body { color: navy; }")
    _write_file(worker, "assets/app.js", "console.log('v1');")

    result = commit_manifest_artifacts(
        created,
        _site_files(worker),
        message="initial site",
    )

    assert result["sequence"] == 1
    assert result["version"] == 1
    assert result["files"] == 3
    assert result["message"] == "initial site"
    version_dir = path / "versions" / "1"
    assert Path(result["path"]) == version_dir
    assert [entry["relative_path"] for entry in result["artifacts"]] == [
        "assets/app.js",
        "assets/style.css",
        "index.html",
    ]
    assert all(entry["verified"] is True for entry in result["artifacts"])
    assert "Hello" in (version_dir / "index.html").read_text(encoding="utf-8")
    assert (version_dir / "assets" / "style.css").read_text(encoding="utf-8") == (
        "body { color: navy; }"
    )

    loaded = load_project("12345", project_id, root=root)
    assert loaded["current_version"] == 1
    assert Path(loaded["current_path"]) == version_dir
    assert (path / "current").read_text(encoding="utf-8").strip() == "1"
    versions = list_versions("12345", project_id, root=root)
    assert [entry["sequence"] for entry in versions] == [1]
    assert versions[0]["files"] == 3


def test_followup_prompt_and_second_version_keep_history(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Portfolio Site", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)

    worker_v1 = tmp_path / "worker-v1"
    _write_file(
        worker_v1,
        "index.html",
        '<link rel="stylesheet" href="assets/style.css"><h1>Hello</h1>',
    )
    _write_file(worker_v1, "assets/style.css", "body { color: navy; }")
    _write_file(worker_v1, "assets/app.js", "console.log('v1');")
    commit_manifest_artifacts(created, _site_files(worker_v1), message="v1")

    loaded = load_project("12345", project_id, root=root)
    prompt = build_project_prompt(
        loaded,
        "Make the heading responsive and add a footer.",
        ["index.html", "assets/style.css"],
    )
    assert "edit the existing files in place" in prompt
    assert "do not create a new project" in prompt
    assert "Make the heading responsive and add a footer." in prompt
    assert "Existing project files" in prompt
    assert "- index.html" in prompt
    assert "- assets/style.css" in prompt
    assert "manifest" in prompt.casefold()
    assert "relative_path" in prompt
    assert "sha256" in prompt
    assert "do not deploy" in prompt.casefold()
    assert "Current committed version: 1" in prompt

    worker_v2 = tmp_path / "worker-v2"
    _write_file(
        worker_v2,
        "index.html",
        '<link rel="stylesheet" href="assets/style.css">'
        "<h1>Hello again</h1><script src=\"assets/app.js\"></script><footer>Footer</footer>",
    )
    _write_file(worker_v2, "assets/style.css", "body { color: navy; } h1 { font-size: 2rem; }")
    _write_file(worker_v2, "assets/app.js", "document.body.append('footer');")
    v2 = commit_manifest_artifacts(
        loaded,
        _site_files(worker_v2),
        message="follow-up",
    )
    assert v2["sequence"] == 2
    assert v2["files"] == 3

    v1_dir = path / "versions" / "1"
    v2_dir = path / "versions" / "2"
    assert "Hello" in (v1_dir / "index.html").read_text(encoding="utf-8")
    assert "Footer" not in (v1_dir / "index.html").read_text(encoding="utf-8")
    assert (v1_dir / "assets" / "app.js").read_text(encoding="utf-8") == "console.log('v1');"
    assert "Hello again" in (v2_dir / "index.html").read_text(encoding="utf-8")
    assert (v2_dir / "assets" / "app.js").read_text(encoding="utf-8") == (
        "document.body.append('footer');"
    )
    loaded_after = load_project("12345", project_id, root=root)
    assert loaded_after["current_version"] == 2
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [
        1,
        2,
    ]
    assert "Footer" not in (v1_dir / "index.html").read_text(encoding="utf-8")


@pytest.mark.parametrize(
    ("relative_path", "content"),
    [
        ("../escape.txt", "nope"),
        ("/absolute.txt", "nope"),
        ("assets/.env", "SECRET=1"),
        ("id_rsa", "not-a-key"),
        ("assets/credentials.json", "{}"),
    ],
)
def test_unsafe_artifact_paths_and_names_rejected_without_version(
    tmp_path: Path,
    relative_path: str,
    content: str,
) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Safe Project", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)
    source = _write_file(tmp_path / "worker", "payload.txt", content)
    with pytest.raises((UnsafeArtifactError, ProjectPathError, CodingPipelineError)):
        commit_manifest_artifacts(
            created,
            [_artifact(source, relative_path)],
        )
    assert list_versions("12345", project_id, root=root) == []
    assert load_project("12345", project_id, root=root)["current_version"] is None
    assert (path / "current").read_text(encoding="utf-8").strip() == "0"
    assert not (path / "versions" / "1").exists()


def test_empty_and_mismatched_artifacts_are_rejected(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Safe Project", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)

    empty = _write_file(tmp_path / "worker", "empty.txt", b"")
    with pytest.raises(UnsafeArtifactError):
        commit_manifest_artifacts(created, [_artifact(empty, "empty.txt")])

    good = _write_file(tmp_path / "worker", "index.html", "<h1>ok</h1>")
    with pytest.raises(ManifestError):
        commit_manifest_artifacts(
            created,
            [_artifact(good, "index.html", declared_size=999)],
        )
    with pytest.raises(ManifestError):
        commit_manifest_artifacts(
            created,
            [_artifact(good, "index.html", declared_sha256="0" * 64)],
        )
    with pytest.raises(ManifestError):
        commit_manifest_artifacts(created, [])

    assert list_versions("12345", project_id, root=root) == []
    assert not (path / "versions" / "1").exists()


def test_commit_derives_relative_paths_from_manifest_artifacts(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Derived Paths", root=root)
    worker = tmp_path / "worker"
    _write_file(worker, "index.html", "<h1>Derived</h1>")
    _write_file(worker, "assets/style.css", "h1 { color: red; }")
    # No explicit relative_path: derive from the common artifact directory.
    artifacts = [
        _artifact(worker / "index.html"),
        _artifact(worker / "assets/style.css"),
    ]
    result = commit_manifest_artifacts(created, {"artifacts": artifacts})
    assert result["sequence"] == 1
    assert [entry["relative_path"] for entry in result["artifacts"]] == [
        "assets/style.css",
        "index.html",
    ]


def test_validate_static_site_accepts_linked_non_empty_assets() -> None:
    files = {
        "index.html": (
            '<!doctype html><link rel="stylesheet" href="assets/style.css">'
            '<h1>Hello</h1><script src="/assets/app.js"></script>'
        ),
        "assets/style.css": "body { margin: 0; }",
        "assets/app.js": "console.log('ok');",
    }
    report = validate_static_site(files)
    assert report["ok"] is True
    assert report["index"] == "index.html"
    assert report["files"] == ["assets/app.js", "assets/style.css", "index.html"]
    assert report["assets"] == ["assets/app.js", "assets/style.css"]
    assert {entry["path"] for entry in report["references"]} == {
        "assets/app.js",
        "assets/style.css",
    }


def test_validate_static_site_accepts_directory_input(tmp_path: Path) -> None:
    site = tmp_path / "site"
    _write_file(
        site,
        "index.html",
        '<link rel="stylesheet" href="style.css"><script src="app.js"></script><h1>Hi</h1>',
    )
    _write_file(site, "style.css", "h1 { color: blue; }")
    _write_file(site, "app.js", "console.log('hi');")
    report = validate_static_site(site)
    assert report["ok"] is True
    assert report["assets"] == ["app.js", "style.css"]


@pytest.mark.parametrize(
    "files",
    [
        {"style.css": "body{}"},  # missing index.html
        {"index.html": "   \n", "style.css": "body{}"},  # empty HTML
        {
            "index.html": '<link rel="stylesheet" href="missing.css"><h1>Hi</h1>'
        },  # missing local CSS
        {
            "index.html": '<script src="app.js"></script><h1>Hi</h1>',
            "app.js": "",
        },  # empty referenced JS
        {
            "index.html": (
                '<img src="C:\\Users\\owner\\site\\logo.png"><h1>Hi</h1>'
            )
        },  # Windows absolute local path
        {
            "index.html": (
                '<img src="file:///C:/Users/owner/site/logo.png"><h1>Hi</h1>'
            )
        },  # file URL
        {
            "index.html": (
                '<img src="/home/owner/site/logo.png"><h1>Hi</h1>'
            )
        },  # POSIX absolute local path
        {
            "index.html": '<link rel="stylesheet" href="../outside.css"><h1>Hi</h1>'
        },  # reference escapes the site root
        {
            "index.html": (
                '<link rel="stylesheet" href="style.css"><h1>Hi</h1>'
            ),
            "style.css": "body { color: red; }",
            "assets/logo.png": b"",
        },  # empty asset
    ],
)
def test_validate_static_site_rejects_invalid_sites(files: dict[str, Any]) -> None:
    with pytest.raises(StaticSiteValidationError) as excinfo:
        validate_static_site(files)
    assert excinfo.value.errors
    assert excinfo.value.report["ok"] is False


def test_build_preview_plan_is_local_only_and_writes_nothing(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Portfolio Site", root=root)
    project_id = created["project_id"]
    project_path = project_dir("12345", project_id, root=root)

    worker = tmp_path / "worker"
    _write_file(
        worker,
        "index.html",
        '<link rel="stylesheet" href="assets/style.css"><h1>Hello</h1>',
    )
    _write_file(worker, "assets/style.css", "body { color: navy; }")
    _write_file(worker, "assets/app.js", "console.log('ok');")
    commit_manifest_artifacts(created, _site_files(worker), message="v1")

    loaded = load_project("12345", project_id, root=root)
    plan = build_preview_plan(loaded)

    assert plan["schema"] == "sahayak.phase07.preview_plan.v1"
    assert plan["project_id"] == project_id
    assert plan["version"] == 1
    assert plan["local_only"] is True
    assert plan["public_deployment"] is False
    assert plan["approval_required_for_public_deployment"] is True
    version_dir = project_path / "versions" / "1"
    assert plan["source_path"] == str(version_dir)
    assert plan["file_count"] == 3
    assert plan["preview"]["mode"] == "local_static"
    assert plan["preview"]["available"] is True
    assert plan["preview"]["root"] == str(version_dir)
    assert plan["preview"]["entry"] == "index.html"
    assert plan["preview"]["host"] == "127.0.0.1"
    assert plan["preview"]["loopback_only"] is True
    assert plan["preview"]["validation"]["ok"] is True
    assert plan["zip"]["filename"] == f"{project_id}-v1.zip"
    assert Path(plan["zip"]["destination"]) == project_path / "previews" / f"{project_id}-v1.zip"
    assert plan["zip"]["write_now"] is False
    assert plan["deployment"]["public"] is False
    assert plan["deployment"]["performed"] is False
    assert plan["deployment"]["requires_owner_approval"] is True
    assert not (project_path / "previews").exists()

    empty = create_project("12345", "Empty Project", root=root)
    with pytest.raises(CodingPipelineError):
        build_preview_plan(empty)


def test_code_path_checks_reuse_workspace_and_work_from_paths(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Path Input", root=root)
    path = project_dir("12345", created["project_id"], root=root)
    worker = tmp_path / "worker"
    _write_file(worker, "index.html", "<h1>Path input</h1>")
    result = commit_manifest_artifacts(path, [_artifact(worker / "index.html")])
    assert result["sequence"] == 1
    prompt = build_project_prompt(path, "Update the heading.")
    assert "Current committed version: 1" in prompt
    assert "Update the heading." in prompt
    plan = build_preview_plan(path)
    assert plan["version"] == 1
    assert "index.html" in plan["zip"]["entries"]


def test_symlink_source_artifact_is_rejected_when_links_available(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Link Project", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)
    target = _write_file(tmp_path / "worker", "real.txt", "safe")
    link = tmp_path / "worker" / "link.txt"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation is not available in this environment")
    with pytest.raises(UnsafeArtifactError):
        commit_manifest_artifacts(created, [_artifact(link, "link.txt")])
    assert list_versions("12345", project_id, root=root) == []
    assert not (path / "versions" / "1").exists()
