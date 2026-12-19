"""Focused tests for the owner-scoped persistent project workspace."""

from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from apps.project_workspace import (
    PROJECT_SCHEMA,
    ProjectNotFoundError,
    ProjectPathError,
    VersionExistsError,
    begin_version,
    build_followup_prompt,
    commit_version,
    create_project,
    list_versions,
    load_project,
    project_dir,
)


def _write_tree(base: Path, files: dict[str, str]) -> Path:
    base.mkdir(parents=True, exist_ok=True)
    for rel, content in files.items():
        target = base / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")
    return base


def _temp_dirs(versions_dir: Path) -> list[Path]:
    if not versions_dir.is_dir():
        return []
    return [child for child in versions_dir.iterdir() if child.name.startswith(".tmp-")]


def test_create_project_commit_and_followup_prompt(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Demo Site", root=root)

    assert created["project_id"] == "demo-site"
    assert created["owner_key"] == "12345"
    assert created["title"] == "Demo Site"
    assert created["schema"] == PROJECT_SCHEMA
    assert created["versions"] == []
    assert created["current_version"] is None

    path = project_dir("12345", "demo-site", root=root)
    assert Path(created["path"]) == path
    assert path.is_dir()
    assert (path / "project.json").is_file()
    assert (path / "versions").is_dir()
    assert (path / "current").read_text(encoding="utf-8").strip() == "0"

    meta = json.loads((path / "project.json").read_text(encoding="utf-8"))
    assert meta["schema"] == PROJECT_SCHEMA
    assert meta["project_id"] == "demo-site"
    assert meta["owner_key"] == "12345"
    assert meta["title"] == "Demo Site"
    assert meta["versions"] == []
    assert meta["created_at"] and meta["updated_at"]

    loaded = load_project("12345", "demo-site", root=root)
    assert loaded["current_version"] is None
    assert list_versions("12345", "demo-site", root=root) == []

    source = _write_tree(
        tmp_path / "source-v1",
        {
            "index.html": "<h1>Hello</h1>",
            "assets/app.js": "console.log('v1');\n",
        },
    )
    v1 = commit_version(
        "12345", "demo-site", source, root=root, message="initial site"
    )

    assert v1["sequence"] == 1
    assert v1["version"] == 1
    assert v1["files"] == 2
    assert v1["message"] == "initial site"
    v1_dir = path / "versions" / "1"
    assert Path(v1["path"]) == v1_dir
    assert (v1_dir / "index.html").read_text(encoding="utf-8") == "<h1>Hello</h1>"
    assert (v1_dir / "assets" / "app.js").read_text(encoding="utf-8") == "console.log('v1');\n"
    assert (source / "index.html").read_text(encoding="utf-8") == "<h1>Hello</h1>"

    assert (path / "current").read_text(encoding="utf-8").strip() == "1"
    loaded = load_project("12345", "demo-site", root=root)
    assert loaded["current_version"] == 1
    assert Path(loaded["current_path"]) == v1_dir
    versions = list_versions("12345", "demo-site", root=root)
    assert [entry["sequence"] for entry in versions] == [1]
    assert Path(versions[0]["path"]) == v1_dir

    prompt = build_followup_prompt(loaded, "Make the heading responsive and add a footer.")
    assert "demo-site" in prompt
    assert "Demo Site" in prompt
    assert str(path) in prompt
    assert "Current committed version: 1" in prompt
    assert str(v1_dir) in prompt
    assert "edit the existing files in place" in prompt
    assert "do not create a new project" in prompt
    assert "Make the heading responsive and add a footer." in prompt
    assert "versions/" in prompt
    assert "preserve" in prompt.lower() or "Preserve" in prompt

    # Same title in the same owner gets a unique slug; another owner is isolated.
    second = create_project("12345", "Demo Site", root=root)
    assert second["project_id"] == "demo-site-2"
    other = create_project("99999", "Demo Site", root=root)
    assert other["project_id"] == "demo-site"
    assert Path(other["path"]) != path
    with pytest.raises(ProjectNotFoundError):
        load_project("99999", "demo-site-2", root=root)


def test_followup_version_preserves_history_and_uses_staging(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("owner-1", "Landing Page", root=root)
    project_id = created["project_id"]
    path = project_dir("owner-1", project_id, root=root)

    src1 = _write_tree(
        tmp_path / "src1",
        {"index.html": "<h1>Version one</h1>", "styles.css": "body{color:black}"},
    )
    v1 = commit_version("owner-1", project_id, src1, root=root, message="v1")
    assert v1["sequence"] == 1

    src2 = _write_tree(
        tmp_path / "src2",
        {
            "index.html": "<h1>Version two</h1>",
            "styles.css": "body{color:navy}",
            "footer.js": "document.body.append('footer');",
        },
    )
    v2 = commit_version("owner-1", project_id, src2, root=root, message="follow-up")
    assert v2["sequence"] == 2
    assert v2["files"] == 3

    v1_dir = path / "versions" / "1"
    v2_dir = path / "versions" / "2"
    assert (v1_dir / "index.html").read_text(encoding="utf-8") == "<h1>Version one</h1>"
    assert (v2_dir / "index.html").read_text(encoding="utf-8") == "<h1>Version two</h1>"
    assert not (v1_dir / "footer.js").exists()

    loaded = load_project("owner-1", project_id, root=root)
    assert loaded["current_version"] == 2
    assert Path(loaded["current_path"]) == v2_dir
    assert (path / "current").read_text(encoding="utf-8").strip() == "2"
    assert [entry["sequence"] for entry in list_versions("owner-1", project_id, root=root)] == [
        1,
        2,
    ]

    prompt = build_followup_prompt(loaded, "Change the footer colour.")
    assert "Current committed version: 2" in prompt
    assert "Committed versions: 1, 2" in prompt
    assert "Change the footer colour." in prompt

    # begin_version allocates the next sequence and a staging directory that can
    # be edited in place and then committed.
    draft = begin_version("owner-1", project_id, root=root)
    assert draft["sequence"] == 3
    staging = Path(draft["staging_path"])
    assert staging.is_dir()
    assert staging.is_relative_to(path)
    _write_tree(staging, {"index.html": "<h1>Version three</h1>", "footer.js": "ok"})
    v3 = commit_version("owner-1", project_id, staging, root=root, message="staged edit")
    assert v3["sequence"] == 3
    assert (path / "versions" / "3" / "index.html").read_text(encoding="utf-8") == (
        "<h1>Version three</h1>"
    )
    assert not staging.exists()
    assert (path / "versions" / "1" / "index.html").read_text(encoding="utf-8") == (
        "<h1>Version one</h1>"
    )
    assert (path / "versions" / "2" / "index.html").read_text(encoding="utf-8") == (
        "<h1>Version two</h1>"
    )

    # Follow-up prompt also accepts the project directory path directly.
    prompt_from_path = build_followup_prompt(path, "Add a contact section.")
    assert "Add a contact section." in prompt_from_path
    assert "Current committed version: 3" in prompt_from_path


@pytest.mark.parametrize(
    "bad_owner",
    [
        "",
        " ",
        ".",
        "..",
        "../evil",
        "a/b",
        "a\\b",
        "/absolute",
        "C:\\absolute",
        "12345\x00",
        ".hidden",
        "credentials",
        "token-owner",
        "has space",
        "x" * 65,
    ],
)
def test_owner_key_traversal_and_credential_names_rejected(
    tmp_path: Path, bad_owner: str
) -> None:
    root = tmp_path / "projects"
    with pytest.raises(ProjectPathError):
        create_project(bad_owner, "Safe title", root=root)
    with pytest.raises(ProjectPathError):
        project_dir(bad_owner, "demo-site", root=root)
    with pytest.raises(ProjectPathError):
        load_project(bad_owner, "demo-site", root=root)
    assert not root.exists()


@pytest.mark.parametrize(
    "bad_project",
    [
        "",
        " ",
        ".",
        "..",
        "../escape",
        "..\\escape",
        "a/b",
        "a\\b",
        "/etc/passwd",
        "C:\\evil",
        "demo\x00site",
        ".hidden",
        ".env",
        "credentials",
        "secrets",
        "id_rsa",
        "api_key",
        "BadUpper",
        "ab",
        "a" * 49,
        "bad_slug",
        "bad slug",
        "demo--",
        "-demo",
        "con",
    ],
)
def test_project_id_traversal_absolute_and_credential_names_rejected(
    tmp_path: Path, bad_project: str
) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Safe title", root=root)
    assert created["project_id"] == "safe-title"
    with pytest.raises(ProjectPathError):
        project_dir("12345", bad_project, root=root)
    with pytest.raises(ProjectPathError):
        load_project("12345", bad_project, root=root)
    with pytest.raises(ProjectPathError):
        list_versions("12345", bad_project, root=root)
    with pytest.raises(ProjectPathError):
        commit_version("12345", bad_project, tmp_path, root=root)
    assert project_dir("12345", "safe-title", root=root).is_relative_to(root)


def test_credential_like_source_entries_rejected_without_partial_version(
    tmp_path: Path,
) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Site", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)

    src = _write_tree(
        tmp_path / "leaky",
        {"a.txt": "ok", "zz/.env": "SECRET=1"},
    )
    with pytest.raises(ProjectPathError):
        commit_version("12345", project_id, src, root=root)

    assert list_versions("12345", project_id, root=root) == []
    assert load_project("12345", project_id, root=root)["current_version"] is None
    assert (path / "current").read_text(encoding="utf-8").strip() == "0"
    assert not (path / "versions" / "1").exists()
    assert _temp_dirs(path / "versions") == []

    for bad_file in (".env", "id_rsa", "credentials.json", "secret.txt", "server.pem"):
        bad_src = _write_tree(tmp_path / f"bad-{bad_file}", {bad_file: "x"})
        with pytest.raises(ProjectPathError):
            commit_version("12345", project_id, bad_src, root=root)
    assert list_versions("12345", project_id, root=root) == []
    assert _temp_dirs(path / "versions") == []


def _make_dir_link(target: Path, link: Path) -> bool:
    """Create a directory symlink, falling back to a Windows junction."""
    try:
        os.symlink(target, link, target_is_directory=True)
        return True
    except (OSError, NotImplementedError):
        pass
    if os.name == "nt":
        result = subprocess.run(
            ["cmd", "/c", "mklink", "/J", str(link), str(target)],
            capture_output=True,
            check=False,
        )
        return result.returncode == 0 and link.exists()
    return False


def test_symlink_root_escape_and_source_symlink_rejected(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Site", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)
    owner_dir = path.parent

    outside = _write_tree(tmp_path / "outside", {"index.html": "outside"})
    escape_link = owner_dir / "escape"
    if not _make_dir_link(outside, escape_link):
        pytest.skip("link creation is not available in this environment")

    with pytest.raises(ProjectPathError):
        project_dir("12345", "escape", root=root)
    with pytest.raises(ProjectPathError):
        load_project("12345", "escape", root=root)

    src = _write_tree(tmp_path / "src-link", {"index.html": "safe"})
    if not _make_dir_link(outside, src / "linked-dir"):
        pytest.skip("link creation is not available in this environment")
    with pytest.raises(ProjectPathError):
        commit_version("12345", project_id, src, root=root)
    assert list_versions("12345", project_id, root=root) == []
    assert _temp_dirs(path / "versions") == []


def test_atomic_commit_never_overwrites_existing_version(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Atomic", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)

    src1 = _write_tree(tmp_path / "src1", {"index.html": "original"})
    src2 = _write_tree(tmp_path / "src2", {"index.html": "replacement"})

    commit_version("12345", project_id, src1, root=root, sequence=1)
    with pytest.raises(VersionExistsError):
        commit_version("12345", project_id, src2, root=root, sequence=1)
    assert (path / "versions" / "1" / "index.html").read_text(encoding="utf-8") == "original"
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [1]
    assert load_project("12345", project_id, root=root)["current_version"] == 1
    assert _temp_dirs(path / "versions") == []

    # An orphan version directory is never overwritten by an auto-numbered commit.
    orphan = path / "versions" / "2"
    orphan.mkdir()
    (orphan / "sentinel.txt").write_text("keep", encoding="utf-8")

    with pytest.raises(VersionExistsError):
        commit_version("12345", project_id, src2, root=root, sequence=2)
    assert (orphan / "sentinel.txt").read_text(encoding="utf-8") == "keep"
    assert not (orphan / "index.html").exists()

    v3 = commit_version("12345", project_id, src2, root=root)
    assert v3["sequence"] == 3
    assert (orphan / "sentinel.txt").read_text(encoding="utf-8") == "keep"
    assert (path / "versions" / "3" / "index.html").read_text(encoding="utf-8") == "replacement"
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [
        1,
        3,
    ]
    assert load_project("12345", project_id, root=root)["current_version"] == 3
    assert (path / "current").read_text(encoding="utf-8").strip() == "3"
    assert _temp_dirs(path / "versions") == []


def test_source_must_not_be_project_or_versions(tmp_path: Path) -> None:
    root = tmp_path / "projects"
    created = create_project("12345", "Guard", root=root)
    project_id = created["project_id"]
    path = project_dir("12345", project_id, root=root)
    src = _write_tree(tmp_path / "src", {"index.html": "ok"})
    commit_version("12345", project_id, src, root=root)

    with pytest.raises(ProjectPathError):
        commit_version("12345", project_id, path, root=root)
    with pytest.raises(ProjectPathError):
        commit_version("12345", project_id, path / "versions", root=root)
    with pytest.raises(ProjectPathError):
        commit_version("12345", project_id, path / "versions" / "1", root=root)
    with pytest.raises(ProjectPathError):
        commit_version("12345", project_id, root, root=root)
    assert [entry["sequence"] for entry in list_versions("12345", project_id, root=root)] == [1]
