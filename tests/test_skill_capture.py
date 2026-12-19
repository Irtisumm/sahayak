"""Candidate skill capture invariants (Master Plan Stage B.4).

Capture is candidate-only: packs land under ``skill-candidates/`` (never read
by the worker skills-sync), validation refuses credential-shaped content, and
re-runs never overwrite an existing capture. Offline only.
"""

from __future__ import annotations

from pathlib import Path

from apps import skill_capture
from core.config import Settings


def _sample(**overrides: object) -> dict[str, object]:
    kwargs: dict[str, object] = dict(
        task_slug="task-research-mangrove-abc123",
        goal="Research Sundarbans mangrove loss with sources",
        summary="Collected 5 sources, wrote report.md, delivered via Telegram.",
        artifact_names=["report.md", "sources.csv"],
        toolsets=("hermes-skills",),
    )
    kwargs.update(overrides)
    return kwargs


def test_candidate_roundtrip_is_valid(tmp_path: Path) -> None:
    path, violations = skill_capture.capture_completed_task(tmp_path, **_sample())
    assert path is not None
    assert violations == []
    text = path.read_text(encoding="utf-8")
    assert text.startswith("---\n")
    assert "name: task-research-mangrove-abc123" in text
    assert "origin: task-capture" in text
    assert "Sundarbans" in text
    assert "report.md" in text
    assert "owner review" in text
    meta = (path.parent / "candidate.json").read_text(encoding="utf-8")
    assert "sahayak.phase07.skill_candidate.v1" in meta


def test_candidate_never_overwrites(tmp_path: Path) -> None:
    first, _ = skill_capture.capture_completed_task(tmp_path, **_sample())
    assert first is not None
    before = first.read_text(encoding="utf-8")
    second, violations = skill_capture.capture_completed_task(tmp_path, **_sample())
    assert second is None
    assert violations == ["candidate already captured for this task slug"]
    assert first.read_text(encoding="utf-8") == before


def test_credential_shaped_content_is_refused(tmp_path: Path) -> None:
    path, violations = skill_capture.capture_completed_task(
        tmp_path,
        **_sample(summary="configured with sk-QAONLYNOTAREALKEY1234567890 and done"),
    )
    assert path is None
    assert any("credential-shaped" in v for v in violations)
    # Nothing was written for the refused candidate.
    assert not (tmp_path / "skill-candidates").exists() or not any(
        (tmp_path / "skill-candidates").iterdir()
    )


def test_name_sanitized_and_bounded(tmp_path: Path) -> None:
    path, violations = skill_capture.capture_completed_task(
        tmp_path,
        **_sample(task_slug="Task With Spaces!! AND বাংলা-text__x"),
    )
    assert path is not None and violations == []
    assert "name: task-with-spaces-and-text-x" in path.read_text(encoding="utf-8")


def test_validate_rejects_wrong_origin_and_missing_name() -> None:
    bad = "---\nname: Bad_Name\ndescription: ok\norigin: manual\n---\nbody"
    violations = skill_capture.validate_candidate(bad)
    assert any("kebab-case" in v for v in violations)
    assert any("origin" in v for v in violations)


def test_capture_flag_defaults_enabled() -> None:
    settings = Settings(database_url="sqlite+aiosqlite:///./test.db", _env_file=None)
    assert settings.sahayak_skill_capture_enabled is True
