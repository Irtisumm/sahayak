"""Telegram-facing coding task with a persistent, versioned project.

The model generates a small static site as a JSON file map; the existing coding
pipeline validates the files, commits an immutable project version and produces
a static preview plan. The user receives the verified ZIP and the project id,
and can issue a follow-up edit against the same project.

This is intentionally a static-site path: no deployment is performed and no
public preview server is started. The ZIP is the viewable artifact; opening
``index.html`` renders the site locally.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import re
import zipfile
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog

from apps import task_records
from apps.agent_tasks import AgentTaskConfig, _enqueue_payloads
from apps.coding_pipeline import (
    CodingPipelineError,
    StaticSiteValidationError,
    build_preview_plan,
    commit_manifest_artifacts,
    validate_static_site,
)
from apps.project_workspace import (
    ProjectWorkspaceError,
    build_followup_prompt,
    create_project,
    load_project,
)

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.coding_task")

BUILD_ACK = "কোডিং প্রজেক্ট শুরু করেছি — ফাইল, যাচাই ও ZIP তৈরি হলে পাঠাব।"
BUILD_USAGE = (
    "ব্যবহার:\n"
    "/build new <কী বানাতে চান> — নতুন প্রজেক্ট\n"
    "/build <project_id> <পরিবর্তনের নির্দেশ> — একই প্রজেক্টে follow-up"
)
MAX_FILES = 20
MAX_TOTAL_BYTES = 300_000
_BUILD_TASKS: set[asyncio.Task[None]] = set()

_SYSTEM = (
    "You are a careful frontend engineer. Return ONLY a JSON object with this "
    'shape: {"files": {"index.html": "...", "styles.css": "...", "script.js": "..."}}. '
    "Create a compact, responsive static website. index.html must reference "
    "styles.css and script.js with relative paths. Use no external CDNs, fonts, "
    "images, analytics or network calls. No absolute local filesystem paths. "
    "Keep the total output under 2,500 characters; use plain semantic HTML, "
    "short CSS and minimal JavaScript; do not use SVG icons, long comments or "
    "decorative markup. Do not wrap the JSON in Markdown fences."
)


def _slug(chat_id: str, text: str) -> str:
    return "build-" + hashlib.sha256(f"{chat_id}\0{text}".encode()).hexdigest()[:16]


def _project_root(deps: Deps) -> Path:
    config = AgentTaskConfig.from_env(deps.settings)
    return config.results_dir.parent / "projects"


def _owner_key(chat_id: str) -> str:
    return re.sub(r"[^A-Za-z0-9_-]", "", chat_id)[:64] or "owner"


def _parse_files(raw: str) -> dict[str, str]:
    text = raw.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("model did not return a JSON object")
    data = json.loads(text[start : end + 1])
    files = data.get("files") if isinstance(data, dict) else None
    if not isinstance(files, dict) or not files:
        raise ValueError("model JSON has no files map")
    if len(files) > MAX_FILES:
        raise ValueError("too many generated files")
    cleaned: dict[str, str] = {}
    total = 0
    for name, content in files.items():
        if not isinstance(name, str) or not isinstance(content, str):
            raise ValueError("generated files must be string -> string")
        total += len(content.encode())
        if total > MAX_TOTAL_BYTES:
            raise ValueError("generated site is too large")
        cleaned[name] = content
    return cleaned


def _read_current_files(project: dict[str, Any]) -> dict[str, str]:
    current = project.get("current_path")
    if not current:
        return {}
    root = Path(str(current))
    files: dict[str, str] = {}
    if not root.is_dir():
        return files
    for path in sorted(root.rglob("*")):
        if path.is_file() and not path.is_symlink():
            relative = path.relative_to(root).as_posix()
            try:
                files[relative] = path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError):
                continue
    return files


def _zip_version(version_path: Path, destination: Path) -> Path:
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(version_path.rglob("*")):
            if path.is_file() and not path.is_symlink():
                archive.write(path, arcname=path.relative_to(version_path).as_posix())
    return destination


async def _generate(deps: Deps, messages: list[dict[str, str]]) -> dict[str, str]:
    result = await deps.llm.complete("smart", messages, max_tokens=5000)
    return _parse_files(result.text)


def _strip_fences(text: str) -> str:
    cleaned = text.strip()
    if cleaned.startswith("```"):
        cleaned = re.sub(r"^```[A-Za-z0-9_-]*\s*", "", cleaned)
        cleaned = re.sub(r"\s*```$", "", cleaned)
    return cleaned.strip()


async def _generate_file(
    deps: Deps,
    filename: str,
    instruction: str,
    prior: str = "",
) -> str:
    language = {
        "index.html": "HTML only. Start with <!DOCTYPE html> and reference styles.css and script.js with relative paths.",
        "styles.css": "CSS only. No <style> tags and no HTML.",
        "script.js": "JavaScript only. No <script> tags and no HTML.",
    }[filename]
    user = (
        f"Create or update the complete {filename} for this request:\n{instruction}\n\n"
        f"Rules: {language} Keep it compact, responsive, accessible and self-contained. "
        "No external assets, CDNs or network calls. No absolute local filesystem paths."
    )
    if prior:
        user += f"\n\nCurrent {filename} (preserve working parts unless the request changes them):\n{prior[:6000]}"
    result = await deps.llm.complete(
        "smart",
        [
            {"role": "system", "content": f"You are a careful frontend engineer. Return ONLY the complete {filename} content."},
            {"role": "user", "content": user},
        ],
        max_tokens=2000,
    )
    content = _strip_fences(result.text)
    if not content:
        raise ValueError(f"model returned empty {filename}")
    return content


async def _generate_individually(
    deps: Deps, instruction: str, prior: dict[str, str]
) -> dict[str, str]:
    """Fallback for providers that truncate a single large JSON file map."""
    return {
        filename: await _generate_file(
            deps, filename, instruction, prior.get(filename, "")
        )
        for filename in ("index.html", "styles.css", "script.js")
    }


async def _run_build(
    deps: Deps,
    chat_id: str,
    project_id: str | None,
    instruction: str,
    slug: str,
) -> None:
    config = AgentTaskConfig.from_env(deps.settings)
    if not config.enabled:
        await _enqueue_payloads(
            deps, chat_id, [({"text": "কোডিং রানার কনফিগার করা নেই।"}, f"build:{slug}:failed")]
        )
        return
    root = _project_root(deps)
    owner = _owner_key(chat_id)
    task_dir = config.results_dir / slug
    task_dir.mkdir(parents=True, exist_ok=True)
    await _enqueue_payloads(
        deps, chat_id, [({"text": BUILD_ACK}, f"build:{slug}:ack")]
    )
    await task_records.safe(
        "create",
        task_records.create_or_touch(deps, slug, chat_id, f"Build: {instruction}"),
    )
    try:
        if project_id:
            project = await asyncio.to_thread(load_project, owner, project_id, root=root)
            messages = [
                {"role": "system", "content": _SYSTEM},
                {
                    "role": "user",
                    "content": build_followup_prompt(project, instruction)
                    + "\nReturn the complete changed file map in the required JSON shape.",
                },
            ]
        else:
            project = await asyncio.to_thread(
                create_project, owner, instruction[:80] or "Sahayak project", root
            )
            messages = [
                {"role": "system", "content": _SYSTEM},
                {"role": "user", "content": instruction},
            ]
        prior = (
            await asyncio.to_thread(_read_current_files, project) if project_id else {}
        )
        try:
            files = await _generate(deps, messages)
        except (ValueError, json.JSONDecodeError):
            files = await _generate_individually(deps, instruction, prior)
        if prior:
            files = {**prior, **files}
        report = await asyncio.to_thread(validate_static_site, files)
        version = await asyncio.to_thread(
            commit_manifest_artifacts,
            project,
            files,
            message=instruction[:200],
            root=root,
        )
        plan = await asyncio.to_thread(build_preview_plan, project, root=root)
        zip_path = task_dir / f"{project['project_id']}-v{version['sequence']}.zip"
        await asyncio.to_thread(_zip_version, Path(version["path"]), zip_path)
    except (ProjectWorkspaceError, CodingPipelineError, StaticSiteValidationError, ValueError) as exc:
        log.warning("coding.build_failed", error=type(exc).__name__)
        await task_records.safe("failed", task_records.mark_failed(deps, slug, "coding_failed"))
        await _enqueue_payloads(
            deps,
            chat_id,
            [
                (
                    {
                        "text": "কোডিং প্রজেক্টটি তৈরি করা যায়নি। মডেলের আউটপুট বা ফাইল যাচাই ব্যর্থ হয়েছে; কিছুই প্রকাশ করা হয়নি।"
                    },
                    f"build:{slug}:failed",
                )
            ],
        )
        return

    summary = (
        f"প্রজেক্ট: {project['project_id']}\n"
        f"সংস্করণ: {version['sequence']}\n"
        f"ফাইল: {len(files)}\n"
        f"যাচাই: {(report['ok'] and 'সফল') or 'ব্যর্থ'}\n"
        f"প্রিভিউ: ZIP ডাউনলোড করে index.html খুলুন (localhost:8000 চাইলে: "
        f"{' '.join(plan.get('preview_command') or [])[:200]})\n"
        "কোনো public deployment করা হয়নি।"
    )
    entries: list[tuple[dict[str, Any], str]] = [
        ({"text": summary}, f"build:{slug}:summary")
    ]
    if zip_path.is_file():
        entries.append(
            (
                {"type": "document", "path": str(zip_path), "caption": f"প্রজেক্ট: {project['project_id']}"},
                f"build:{slug}:artifact",
            )
        )
    await _enqueue_payloads(deps, chat_id, entries)
    await task_records.safe(
        "succeeded",
        task_records.mark_succeeded(
            deps,
            slug,
            summary,
            [{"path": str(zip_path), "size": zip_path.stat().st_size, "sha256": hashlib.sha256(zip_path.read_bytes()).hexdigest()}]
            if zip_path.is_file()
            else [],
        ),
    )


def schedule_build(
    deps: Deps, chat_id: str, project_id: str | None, instruction: str
) -> asyncio.Task[None]:
    slug = _slug(chat_id, f"{project_id or 'new'}:{instruction}")
    task = asyncio.create_task(
        _run_build(deps, chat_id, project_id, instruction, slug),
        name=f"sahayak-build-{slug}",
    )
    _BUILD_TASKS.add(task)
    task.add_done_callback(_BUILD_TASKS.discard)
    return task


def parse_build_command(text: str) -> tuple[str | None, str]:
    body = text.strip()
    if body.startswith("/build"):
        body = body[len("/build") :].strip()
    if not body:
        return None, ""
    first, _, rest = body.partition(" ")
    if first == "new":
        return None, rest.strip()
    if first and rest.strip():
        return first, rest.strip()
    return None, body


__all__ = ["BUILD_ACK", "BUILD_USAGE", "parse_build_command", "schedule_build"]
