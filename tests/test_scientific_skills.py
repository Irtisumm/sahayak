"""Scientific Agent Skills adoption invariants (Sahayak sprint 2026-12-20).

Two research-workflow packs adopted from K-Dense-AI/scientific-agent-skills
(MIT, pinned 157fc7b). These tests keep the packs inside the worker
skills-sync bound, verify provenance, and prove the scripts are stdlib-only
(they must run offline inside the worker Sandbox).
"""

from __future__ import annotations

import ast
import py_compile
import tempfile
from pathlib import Path

SKILLS_REPO = Path(__file__).resolve().parents[1] / "skills_repo"
SYNC_BOUND = 2 * 1024 * 1024
PINNED_COMMIT = "157fc7b"

EXPECTED: dict[str, tuple[str, ...]] = {
    "scientific-writing": (
        "audit_claims.py",
        "check_consistency.py",
        "check_references.py",
        "lint_manuscript.py",
        "scaffold_manuscript.py",
        "select_reporting_guidelines.py",
        "validate_authorship.py",
        "validate_manifest.py",
        "_common.py",
    ),
    "citation-management": (
        "_common.py",
        "format_bibtex.py",
    ),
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


def test_frontmatter_and_license() -> None:
    for name in EXPECTED:
        root = SKILLS_REPO / name
        meta = _frontmatter((root / "SKILL.md").read_text(encoding="utf-8"))
        assert meta.get("name") == name, name
        assert "MIT" in meta.get("license", "").upper(), name
        license_text = (root / "LICENSE").read_text(encoding="utf-8")
        assert "MIT License" in license_text, name


def test_provenance_pins_upstream() -> None:
    for name in EXPECTED:
        text = (SKILLS_REPO / name / "PROVENANCE.md").read_text(encoding="utf-8")
        assert PINNED_COMMIT in text, name
        assert "scientific-agent-skills" in text, name


def test_scripts_are_stdlib_only_and_compile() -> None:
    allowed = {
        "__future__", "argparse", "collections", "csv", "dataclasses",
        "datetime", "hashlib", "io", "itertools", "json", "math", "os",
        "pathlib", "random", "re", "shutil", "subprocess", "sys",
        "tempfile", "time", "typing", "unicodedata", "urllib",
        "_common", "validate_manifest",
    }
    for name, scripts in EXPECTED.items():
        for script in scripts:
            path = SKILLS_REPO / name / "scripts" / script
            assert path.is_file(), path
            tree = ast.parse(path.read_text(encoding="utf-8"))
            imports: set[str] = set()
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        imports.add(alias.name.split(".")[0])
                elif isinstance(node, ast.ImportFrom) and node.module:
                    imports.add(node.module.split(".")[0])
            unexpected = {m for m in imports if m not in allowed}
            assert not unexpected, f"{name}/{script} imports {unexpected}"
            with tempfile.TemporaryDirectory() as scratch:
                py_compile.compile(
                    str(path), cfile=str(Path(scratch) / "x.pyc"), doraise=True
                )


def test_whole_skills_repo_fits_worker_sync_bound() -> None:
    total = sum(
        p.stat().st_size for p in SKILLS_REPO.rglob("*") if p.is_file()
    )
    assert total < SYNC_BOUND, f"{total} bytes exceeds {SYNC_BOUND}"