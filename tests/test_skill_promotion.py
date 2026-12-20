"""Owner-approved skill promotion tests (WS4, 2026-12-20)."""

from __future__ import annotations

from pathlib import Path

import pytest

from apps import skill_capture, skill_promotion


def _make_candidate(results_dir: Path) -> str:
    path, violations = skill_capture.save_candidate(
        results_dir,
        task_slug="task-demo-1",
        goal="Create a weekly expense summary report from a CSV file",
        summary="Parsed the CSV, aggregated by category and produced a summary.",
        artifact_names=["summary.md", "expenses.csv"],
        toolsets=["file", "terminal"],
    )
    assert violations == []
    assert path is not None
    return skill_capture.candidate_name("task-demo-1")


def test_list_candidates_finds_captured(tmp_path: Path) -> None:
    name = _make_candidate(tmp_path)
    found = skill_promotion.list_candidates(tmp_path)
    assert [item.name for item in found] == [name]
    assert found[0].task_slug == "task-demo-1"


def test_promotion_requires_explicit_approval(tmp_path: Path) -> None:
    results = tmp_path / "results"
    repo = tmp_path / "skills_repo"
    repo.mkdir()
    name = _make_candidate(results)
    with pytest.raises(skill_promotion.PromotionError, match="explicit owner approval"):
        skill_promotion.promote_candidate(results, repo, name, approved=False)
    assert not (repo / name).exists()


def test_promotion_copies_skill_and_writes_provenance(tmp_path: Path) -> None:
    results = tmp_path / "results"
    repo = tmp_path / "skills_repo"
    repo.mkdir()
    name = _make_candidate(results)
    target = skill_promotion.promote_candidate(results, repo, name, approved=True)
    assert target == repo / name
    assert (target / "SKILL.md").read_text(encoding="utf-8").startswith("---")
    provenance = (target / "PROVENANCE.md").read_text(encoding="utf-8")
    assert "task-demo-1" in provenance
    assert "Approved by:** owner" in provenance


def test_promotion_never_overwrites_existing_skill(tmp_path: Path) -> None:
    results = tmp_path / "results"
    repo = tmp_path / "skills_repo"
    repo.mkdir()
    name = _make_candidate(results)
    skill_promotion.promote_candidate(results, repo, name, approved=True)
    with pytest.raises(skill_promotion.PromotionError, match="refusing to overwrite"):
        skill_promotion.promote_candidate(results, repo, name, approved=True)


def test_promotion_refuses_invalid_name_and_missing_candidate(tmp_path: Path) -> None:
    results = tmp_path / "results"
    repo = tmp_path / "skills_repo"
    repo.mkdir()
    with pytest.raises(skill_promotion.PromotionError, match="invalid skill name"):
        skill_promotion.promote_candidate(results, repo, "../evil", approved=True)
    with pytest.raises(skill_promotion.PromotionError, match="does not exist"):
        skill_promotion.promote_candidate(results, repo, "missing-skill", approved=True)


def test_promotion_respects_worker_sync_bound(tmp_path: Path) -> None:
    results = tmp_path / "results"
    repo = tmp_path / "skills_repo"
    repo.mkdir()
    # Fill the repo close to the 2 MB bound with an unrelated blob.
    filler = repo / "existing" / "blob.bin"
    filler.parent.mkdir(parents=True)
    filler.write_bytes(b"0" * (skill_promotion.SYNC_BOUND_BYTES - 100))
    name = _make_candidate(results)
    with pytest.raises(skill_promotion.PromotionError, match="sync bound"):
        skill_promotion.promote_candidate(results, repo, name, approved=True)
