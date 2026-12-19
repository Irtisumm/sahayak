"""Phase 7B Anthropic-Cybersecurity-Skills defensive subset invariants.

The sandbox runner syncs the whole skills directory into each worker with a
2 MB uncompressed bound. These tests keep the adopted defensive packs inside
that bound and verify the provenance files an owner or auditor needs. All
checks are offline: no network, no production, no credential access.
"""

from __future__ import annotations

import py_compile
import subprocess
import sys
import tempfile
from pathlib import Path

SKILLS_REPO = Path(__file__).resolve().parents[1] / "skills_repo"
SYNC_BOUND = 2 * 1024 * 1024
PINNED_COMMIT = "87435c9b130524649ac81fbc06a886d074600ba5"

EXPECTED_VERSIONS: dict[str, str] = {
    "implementing-secrets-scanning-in-ci-cd": "1.0",
    "generating-and-analyzing-sboms": "1.0",
    "detecting-dependency-confusion": "1.0",
    "detecting-malicious-npm-packages": "1.0",
}

# Helper scripts the SKILL.md bodies call must ship with the pack.
EXPECTED_SCRIPTS: dict[str, tuple[str, ...]] = {
    "implementing-secrets-scanning-in-ci-cd": (),
    "generating-and-analyzing-sboms": (),
    "detecting-dependency-confusion": ("scripts/agent.py",),
    "detecting-malicious-npm-packages": ("scripts/agent.py",),
}


def _frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        return {}
    block = text.split("---\n", 2)[1]
    fields: dict[str, str] = {}
    for line in block.splitlines():
        if ":" in line and not line.startswith((" ", "\t", "-")):
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip().strip("'\"")
    return fields


def _skill(skill_name: str) -> Path:
    return SKILLS_REPO / skill_name


def test_frontmatter_name_version_and_license() -> None:
    for skill_name, version in EXPECTED_VERSIONS.items():
        meta = _frontmatter((_skill(skill_name) / "SKILL.md").read_text(encoding="utf-8"))
        assert meta.get("name") == skill_name, skill_name
        assert meta.get("version") == version, skill_name
        assert meta.get("license") == "Apache-2.0", skill_name
        assert meta.get("domain") == "cybersecurity", skill_name


def test_upstream_license_retained() -> None:
    for skill_name in EXPECTED_VERSIONS:
        license_text = (_skill(skill_name) / "LICENSE").read_text(encoding="utf-8")
        assert "Apache License" in license_text, skill_name
        assert "Version 2.0, January 2004" in license_text, skill_name


def test_provenance_pins_upstream_commit() -> None:
    for skill_name in EXPECTED_VERSIONS:
        provenance = (_skill(skill_name) / "PROVENANCE.md").read_text(encoding="utf-8")
        assert PINNED_COMMIT in provenance, skill_name
        assert "What was pruned" in provenance, skill_name


def test_no_symlinks_or_git_metadata() -> None:
    for skill_name in EXPECTED_VERSIONS:
        for path in _skill(skill_name).rglob("*"):
            assert not path.is_symlink(), path
            assert ".git" not in path.parts


def test_pack_shape_is_lean() -> None:
    """Only SKILL.md, LICENSE, PROVENANCE.md and referenced scripts ship."""
    for skill_name, scripts in EXPECTED_SCRIPTS.items():
        files = sorted(
            path.relative_to(_skill(skill_name)).as_posix()
            for path in _skill(skill_name).rglob("*")
            if path.is_file()
        )
        expected = sorted(["SKILL.md", "LICENSE", "PROVENANCE.md", *scripts])
        assert files == expected, f"{skill_name}: {files}"


def test_referenced_scripts_compile_and_show_help_offline() -> None:
    for skill_name, scripts in EXPECTED_SCRIPTS.items():
        for script in scripts:
            script_path = _skill(skill_name) / script
            # Compile to a temp file: an in-place compile would drop a
            # __pycache__ directory into the shipped pack.
            with tempfile.TemporaryDirectory() as scratch:
                py_compile.compile(
                    str(script_path), cfile=str(Path(scratch) / "agent.pyc"), doraise=True
                )
            result = subprocess.run(
                [sys.executable, str(script_path), "--help"],
                capture_output=True,
                text=True,
                timeout=60,
                check=False,
            )
            assert result.returncode == 0, f"{skill_name}/{script}: {result.stderr[-2000:]}"
            assert "usage" in result.stdout.lower(), skill_name


def test_whole_skills_repo_fits_worker_sync_bound() -> None:
    """The runner syncs every non-bundled file in the skills directory."""
    total = 0
    count = 0
    for path in SKILLS_REPO.rglob("*"):
        if path.is_file():
            total += path.stat().st_size
            count += 1
    assert total < SYNC_BOUND, f"{total} bytes exceeds {SYNC_BOUND}"
    assert count <= 200, count


def test_selection_document_records_the_review() -> None:
    doc = (
        Path(__file__).resolve().parents[1]
        / "docs"
        / "phase07"
        / "CYBERSECURITY_SKILLS_SELECTION.md"
    ).read_text(encoding="utf-8")
    assert PINNED_COMMIT in doc
    assert "Apache-2.0" in doc
    for skill_name in EXPECTED_VERSIONS:
        assert skill_name in doc, skill_name
    assert "Pending owner approval" in doc or "pending owner approval" in doc
