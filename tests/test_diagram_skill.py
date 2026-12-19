"""Phase 7B diagram-design skill pack invariants.

The sandbox runner syncs the whole skills directory into each worker with a
2 MB uncompressed bound. These tests keep the adopted pack inside that bound
and verify the provenance files an owner or auditor needs.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

SKILL = Path(__file__).resolve().parents[1] / "skills_repo" / "diagram-design"
SYNC_BOUND = 2 * 1024 * 1024


def _frontmatter(text: str) -> dict[str, str]:
    if not text.startswith("---\n"):
        return {}
    block = text.split("---\n", 2)[1]
    fields: dict[str, str] = {}
    for line in block.splitlines():
        if ":" in line:
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip().strip('"')
    return fields


def test_skill_frontmatter_and_license() -> None:
    skill_md = (SKILL / "SKILL.md").read_text(encoding="utf-8")
    meta = _frontmatter(skill_md)
    assert meta.get("name") == "diagram-design"
    assert meta.get("license") == "MIT"
    license_text = (SKILL / "LICENSE").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    provenance = (SKILL / "PROVENANCE.md").read_text(encoding="utf-8")
    assert "ff5f21a83c6d9376c111024d0fa8f375c01627fd" in provenance


def test_skill_fits_worker_sync_bound() -> None:
    files = [path for path in SKILL.rglob("*") if path.is_file()]
    total = sum(path.stat().st_size for path in files)
    assert total < SYNC_BOUND, f"{total} bytes exceeds {SYNC_BOUND}"
    assert len(files) <= 120


def test_no_symlinks_or_git_metadata() -> None:
    for path in SKILL.rglob("*"):
        assert not path.is_symlink(), path
        assert ".git" not in path.parts


def test_references_and_self_check_present() -> None:
    assert (SKILL / "references" / "style-guide.md").is_file()
    assert (SKILL / "references" / "type-architecture.md").is_file()
    assert (SKILL / "scripts" / "self_check.py").is_file()
    assert (SKILL / "assets" / "template.html").is_file()


def test_self_check_runs_offline() -> None:
    result = subprocess.run(
        [sys.executable, str(SKILL / "scripts" / "self_check.py"), "--help"],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stderr[-2000:]
    assert "usage" in result.stdout.lower()
