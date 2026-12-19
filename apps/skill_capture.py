"""Candidate skill capture from completed Hermes worker tasks.

Master Plan Stage B.4: learn candidate procedures from actual completed work
and validate their inputs, steps, outputs and allowed permissions before any
promotion. This module never promotes: it writes a deterministic candidate
pack under ``<results_dir>/skill-candidates/<slug>/`` — a directory the worker
skills-sync does not read — so nothing reaches a worker until an owner copies
a reviewed candidate into ``skills_repo/`` (the same path diagram-design and
the defensive cybersecurity packs took).

Safety properties (structural, not advisory):

* the candidate ``SKILL.md`` is generated from durable task data only — goal,
  delivery summary and artifact names — never from raw worker transcripts;
* :func:`validate_candidate` refuses credential-shaped content (reusing
  ``core.memory.facts.contains_secret``), oversized bodies and malformed
  frontmatter;
* :func:`save_candidate` never overwrites an existing candidate;
* capture runs only when ``SAHAYAK_SKILL_CAPTURE_ENABLED`` is set, and its
  failure is non-gating: the accepted task result stays authoritative.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path

from core.memory.facts import contains_secret

_CANDIDATES_DIRNAME = "skill-candidates"
_MAX_SKILL_CHARS = 100_000
_MAX_DESCRIPTION_CHARS = 400
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")


def candidate_name(task_slug: str) -> str:
    """Derive a kebab-case skill name from a task slug (deterministic)."""
    name = re.sub(r"[^a-z0-9-]+", "-", task_slug.lower()).strip("-")
    name = re.sub(r"-{2,}", "-", name)
    if not name:
        name = f"task-{uuid.uuid4().hex[:8]}"
    return name[:64].rstrip("-") or "captured-task"


def build_candidate_skill(
    *,
    name: str,
    goal: str,
    summary: str,
    artifact_names: list[str],
    toolsets: list[str] | tuple[str, ...] = (),
    source_task_id: str,
    created_at: str | None = None,
) -> str:
    """Render a candidate ``SKILL.md`` from durable task data."""
    stamp = created_at or datetime.now(UTC).strftime("%Y-%m-%d")
    goal_text = " ".join(str(goal or "").split())
    summary_text = " ".join(str(summary or "").split())
    outputs = "\n".join(f"- {name_}" for name_ in artifact_names[:20]) or "- (none recorded)"
    toolset_text = ", ".join(toolsets) if toolsets else "worker defaults"
    return (
        "---\n"
        f"name: {name}\n"
        "description: 'Candidate procedure captured from a completed Sahayak\n"
        "  agent task; owner review required before promotion.'\n"
        "version: 0.1.0\n"
        "origin: task-capture\n"
        f"source_task: {source_task_id}\n"
        f"created: {stamp}\n"
        "---\n\n"
        "# Captured procedure (candidate)\n\n"
        "## When to use\n\n"
        f"{goal_text}\n\n"
        "## Steps that produced the accepted result\n\n"
        f"{summary_text}\n\n"
        "## Outputs\n\n"
        f"{outputs}\n\n"
        "## Worker toolsets in use\n\n"
        f"{toolset_text}\n\n"
        "## Provenance\n\n"
        f"- Source task: {source_task_id}\n"
        f"- Captured: {stamp}\n"
        "- Status: candidate — requires owner review before promotion into\n"
        "  `skills_repo/` (never synced to workers automatically).\n"
    )


def validate_candidate(text: str, *, max_chars: int = _MAX_SKILL_CHARS) -> list[str]:
    """Return a list of violations; an empty list means the candidate is valid."""
    violations: list[str] = []
    if not text or not text.strip():
        return ["empty candidate"]
    if len(text) > max_chars:
        violations.append(f"body exceeds {max_chars} chars")
    if not text.startswith("---\n"):
        violations.append("missing frontmatter block")
        return violations
    block = text.split("---\n", 2)[1]
    fields: dict[str, str] = {}
    for line in block.splitlines():
        if ":" in line and not line.startswith((" ", "\t")):
            key, _, value = line.partition(":")
            fields[key.strip()] = value.strip().strip("'\"")
    name = fields.get("name", "")
    if not _NAME_RE.match(name):
        violations.append("frontmatter name must be kebab-case (a-z0-9, max 64)")
    description = fields.get("description", "")
    if not description:
        violations.append("frontmatter description is required")
    elif len(description) > _MAX_DESCRIPTION_CHARS:
        violations.append(f"description exceeds {_MAX_DESCRIPTION_CHARS} chars")
    if fields.get("origin") != "task-capture":
        violations.append("origin must be 'task-capture'")
    if contains_secret(text):
        violations.append("credential-shaped content refused")
    return violations


def save_candidate(
    results_dir: Path,
    *,
    task_slug: str,
    goal: str,
    summary: str,
    artifact_names: list[str],
    toolsets: list[str] | tuple[str, ...] = (),
    source_task_id: str | None = None,
) -> tuple[Path | None, list[str]]:
    """Build, validate and persist one candidate. Returns ``(path, violations)``.

    ``path`` is ``None`` when the candidate is invalid or already exists —
    candidates are immutable; a re-run of the same task never clobbers the
    first capture.
    """
    name = candidate_name(task_slug)
    text = build_candidate_skill(
        name=name,
        goal=goal,
        summary=summary,
        artifact_names=artifact_names,
        toolsets=toolsets,
        source_task_id=source_task_id or task_slug,
    )
    violations = validate_candidate(text)
    if violations:
        return None, violations
    target_dir = Path(results_dir) / _CANDIDATES_DIRNAME / name
    skill_path = target_dir / "SKILL.md"
    if skill_path.exists():
        return None, ["candidate already captured for this task slug"]
    target_dir.mkdir(parents=True, exist_ok=True)
    skill_path.write_text(text, encoding="utf-8")
    meta = {
        "schema": "sahayak.phase07.skill_candidate.v1",
        "task_slug": task_slug,
        "name": name,
        "captured_at": datetime.now(UTC).isoformat(),
        "source_task_id": source_task_id or task_slug,
        "artifact_count": len(artifact_names),
    }
    (target_dir / "candidate.json").write_text(json.dumps(meta, indent=2) + "\n", encoding="utf-8")
    return skill_path, []


def capture_completed_task(
    results_dir: Path,
    *,
    task_slug: str,
    goal: str,
    summary: str,
    artifact_names: list[str],
    toolsets: list[str] | tuple[str, ...] = (),
) -> tuple[Path | None, list[str]]:
    """Public entrypoint for the completion hook. Purely best-effort."""
    return save_candidate(
        results_dir,
        task_slug=task_slug,
        goal=goal,
        summary=summary,
        artifact_names=artifact_names,
        toolsets=toolsets,
        source_task_id=task_slug,
    )


__all__ = [
    "build_candidate_skill",
    "candidate_name",
    "capture_completed_task",
    "save_candidate",
    "validate_candidate",
]
