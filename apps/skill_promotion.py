"""Owner-approved promotion of captured skill candidates into ``skills_repo/``.

Candidates live under ``<results_dir>/skill-candidates/<name>/`` (immutable,
written by :mod:`apps.skill_capture`). This module is the ONLY promotion path:
it requires an explicit ``approved=True`` decision, refuses to overwrite an
existing skill, refuses credential-shaped content, and keeps the whole
``skills_repo/`` inside the 2 MB worker skills-sync bound. Nothing here is
automatic — promotion is always an owner action.
"""

from __future__ import annotations

import json
import re
import shutil
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

from apps.skill_capture import validate_candidate

_CANDIDATES_DIRNAME = "skill-candidates"
SYNC_BOUND_BYTES = 2 * 1024 * 1024
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


class PromotionError(ValueError):
    """A candidate cannot be promoted; the message says why."""


@dataclass(frozen=True)
class CandidateInfo:
    name: str
    path: Path
    task_slug: str
    captured_at: str


def list_candidates(results_dir: Path) -> list[CandidateInfo]:
    """Return every captured candidate, oldest name order, for owner review."""

    root = Path(results_dir) / _CANDIDATES_DIRNAME
    if not root.is_dir():
        return []
    found: list[CandidateInfo] = []
    for child in sorted(root.iterdir()):
        skill = child / "SKILL.md"
        meta_file = child / "candidate.json"
        if not skill.is_file() or not meta_file.is_file():
            continue
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        found.append(
            CandidateInfo(
                name=str(meta.get("name") or child.name),
                path=skill,
                task_slug=str(meta.get("task_slug") or ""),
                captured_at=str(meta.get("captured_at") or ""),
            )
        )
    return found


def _repo_size(root: Path) -> int:
    return sum(path.stat().st_size for path in root.rglob("*") if path.is_file())


def promote_candidate(
    results_dir: Path,
    skills_repo: Path,
    name: str,
    *,
    approved: bool,
    reviewer: str = "owner",
) -> Path:
    """Copy one reviewed candidate into ``skills_repo/<name>/`` with provenance.

    ``approved`` must be literally ``True`` — there is no default or implicit
    approval path. Raises :class:`PromotionError` with a precise reason.
    """

    if approved is not True:
        raise PromotionError("promotion requires explicit owner approval")
    if not _NAME_RE.fullmatch(name):
        raise PromotionError("invalid skill name")
    source_dir = Path(results_dir) / _CANDIDATES_DIRNAME / name
    source_skill = source_dir / "SKILL.md"
    if not source_skill.is_file():
        raise PromotionError("candidate does not exist")
    text = source_skill.read_text(encoding="utf-8")
    violations = validate_candidate(text)
    if violations:
        raise PromotionError("candidate failed validation: " + "; ".join(violations))
    target_dir = Path(skills_repo) / name
    if target_dir.exists():
        raise PromotionError("skill already exists in skills_repo; refusing to overwrite")
    projected = _repo_size(Path(skills_repo)) + len(text.encode("utf-8")) + 2048
    if projected > SYNC_BOUND_BYTES:
        raise PromotionError(
            f"skills_repo would exceed the {SYNC_BOUND_BYTES} byte worker sync bound"
        )
    target_dir.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source_skill, target_dir / "SKILL.md")
    meta: dict[str, object] = {}
    meta_file = source_dir / "candidate.json"
    if meta_file.is_file():
        try:
            meta = json.loads(meta_file.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            meta = {}
    provenance = [
        f"# Provenance — {name}",
        "",
        "- **Origin:** captured from a completed Sahayak task (internal procedure)",
        f"- **Source task:** {meta.get('task_slug') or 'unknown'}",
        f"- **Candidate captured:** {meta.get('captured_at') or 'unknown'}",
        f"- **Promoted:** {datetime.now(UTC).isoformat()}",
        f"- **Approved by:** {reviewer}",
        "- **License:** internal procedure written by the owner's agent — no third-party text",
        "",
        "Promotion is always an explicit owner action (`promote_candidate(... approved=True)`).",
        "",
    ]
    (target_dir / "PROVENANCE.md").write_text("\n".join(provenance), encoding="utf-8")
    return target_dir


__all__ = [
    "SYNC_BOUND_BYTES",
    "CandidateInfo",
    "PromotionError",
    "list_candidates",
    "promote_candidate",
]
