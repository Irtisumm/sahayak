"""Owner-requested file-producing tasks executed by the Hermes acceptance runner.

The runner is an explicit, disabled-by-default subprocess boundary. Its token
file is passed by path only: Sahayak never opens, prints, or logs that file.
Completed artifacts reuse the durable text/document outbox delivery path.
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import re
import shutil
import signal
import subprocess
import sys
import time
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

import structlog
from pydantic import BaseModel, ConfigDict, Field, field_validator
from sqlalchemy import select

from apps import (
    clarifications,
    skill_capture,
    task_control,
    task_records,
    task_recovery,
    website_publishing,
)
from apps.cloud_artifacts import config_from_settings, persist_task_artifacts
from core.cloud.errors import CloudArtifactError, safe_log_fields
from core.db.models import Outbox, Task
from core.hermes_runtime.railway_sandbox import SandboxError, validate_research_proxy_url
from core.memory.facts import contains_secret
from core.publishing.beacon import safe_log_fields as beacon_safe_log_fields

if TYPE_CHECKING:
    from core.config import Settings
    from core.deps import Deps

log = structlog.get_logger("apps.agent_tasks")

TASK_ACK = "কাজটি শুরু করেছি — তৈরি হলে ফাইল পাঠিয়ে দেব।"
TASK_MODEL = "sahayak-qwen37-flash"
TASK_RUNTIME_GUARD = (
    "\n\nRuntime rules for this task: work only inside /workspace. Never write to /tmp "
    "or any other path outside /workspace. For research, use the available web-search or "
    "research tools first; do not substitute ad-hoc scraping for a search tool unless no "
    "search tool is available. Never save an empty, blocked, or unrelated page as a source. "
    "Write the final report or deliverable under /workspace and include full https:// source "
    "URLs for every factual source you rely on.\n"
    "Egress fallback protocol (general, applies to every research task): if a page fails to "
    "load in the browser (chrome-error, blank, or timeout), do NOT conclude the site blocks "
    "you. Retry the same URL with a plain Python HTTP fetch (python3 urllib/urllib.request) — "
    "Python's HTTP stack usually succeeds where the browser engine cannot. Parse the fetched "
    "HTML for the facts you need. If python itself fails to resolve the hostname ('Name or "
    "service not known'), sleep a few seconds and retry once before giving up on that host, and "
    "look for the same facts on a different official host instead of declaring the topic "
    "blocked. Only after BOTH the browser and a python fetch fail may you "
    "record a source as inaccessible, and quote the actual HTTP status/error you received. "
    "Never present from-memory knowledge as verified; label every unverified item explicitly "
    "and say which sources could not be fetched.\n"
    "Deliverable rule (applies even when research is partly blocked): you MUST still write the "
    "requested deliverable files under /workspace before finishing. A clearly-labeled partial "
    "deliverable — verified rows with sources, unverified rows explicitly marked '[unverified]', "
    "plus a section listing every URL you attempted and the exact error each returned — is a "
    "success. Ending the task without the requested files is a failure. Prepare the PDF/Excel/"
    "report tooling early (python with the preinstalled libraries) and fill it with whatever you "
    "have verified, rather than abandoning the deliverables when live sources are blocked.\n"
    "Time budget rule: finish collecting data by roughly HALF of your available runtime, then "
    "stop collecting and write the deliverables with what you have. Do not let fetching consume "
    "the entire session - a complete deliverable built from partial verified data beats an "
    "exhausted session with no files.\n"
    "Large-write rule: never emit one enormous tool call. Create each deliverable with a short "
    "first write (a header or the generator script), then extend it with follow-up appends of a "
    "few thousand characters each. A single very large write can be cut off mid-action and the "
    "whole deliverable is lost; several small writes always land.\n"
    "Context budget rule: the conversation has a hard size limit, and every tool result counts "
    "against it - pages fetched one at a time through browser or shell tools exhaust the session "
    "before the deliverables exist. For multi-page research, write ONE python batch script that "
    "fetches every candidate URL, strips the HTML down to text, extracts only the fields you "
    "need (program, deadlines, tuition, language requirement, ...), and writes a compact JSON "
    "file (at most a few hundred characters per source). Run that script once and continue the "
    "task from the JSON only. browser_exec is the most context-expensive tool: use it only for "
    "pages that genuinely need JavaScript rendering, and even then save the page to a file and "
    "print only the extracted lines. Never let a terminal command dump a whole HTML page - "
    "redirect large output to a file and print just the counts and lines you need.\n"
    "PDF font rule: a Bengali-capable font may or may not be installed in this image. Check first: "
    "`fc-list | grep -i bengali` and look for /usr/local/share/fonts/sahayak-bengali/"
    "NotoSansBengali-Regular.ttf (plus -Bold.ttf). For Bengali text in a PDF use fpdf2 with "
    "HarfBuzz shaping (uharfbuzz is installed): pdf.add_font('NotoSansBengali', '', path); "
    "pdf.set_font('NotoSansBengali', size=...); pdf.set_text_shaping(True) - this shapes matras "
    "and conjuncts correctly. Do NOT render Bengali with ReportLab's TTFont (no complex-script "
    "shaping: vowel signs and conjuncts appear in the wrong order); ReportLab is fine for "
    "English-only PDFs. If no Bengali font is installed, write the PDF entirely in English "
    "(tables, headers, sources) and put any Bengali summary in the accompanying Markdown file "
    "instead. Never ship a PDF whose text renders as ■ characters.\n"
    "Process hygiene rule: never use pkill/killall with -f patterns, and never send "
    "signals by matching command lines - the worker's own process embeds the whole task "
    "text in its argv, so any pattern that appears in this prompt terminates the agent "
    "itself (production evidence: three coding tasks died with exit 143 this way). To "
    "stop a server you started, capture its PID when launching (echo $! right after the "
    "background start) and later `kill <pid>`; or find the PID with `ss -tlnp` / "
    "`lsof -t -i:PORT`, verify it with `ps -p <pid> -o cmd=`, and only then `kill <pid>`. "
    "Plain `pkill node` (no -f) is allowed only if no other node process matters."
)
# Railway injects RAILWAY_PRIVATE_DOMAIN for every service on private
# networking; the default bridge URL targets that stable private hostname so
# Sandbox workers reach the bridge-proxy without any per-deployment setting.
# (host.docker.internal is a Docker-ism that neither exists on Railway nor
# passes the sandbox validator's private-network check.)
TASK_DEFAULT_BRIDGE_URL = (
    f"http://{os.environ.get('RAILWAY_PRIVATE_DOMAIN', 'host.docker.internal')}:8791/v1"
)
TASK_INTERNAL_NETWORK = "sahayak-hermes-internal"
TASK_INTERNAL_BRIDGE_URL = "http://172.30.0.2:8791/v1"
TASK_INTERNAL_RESEARCH_PROXY = "http://172.30.0.3:3128"

# Hermes reports these phrases when the worker session hit its context window
# (accepted run task-47c1dd8ddc8f0d8b: "conversation ... has grown too large",
# "Session auto-reset"). Used to distinguish an ended-session from a broken one.
_CONTEXT_EXHAUSTED_MARKERS = (
    "grown too large",
    "exceeded the maximum context",
    "session auto-reset",
    "couldn't shrink it enough",
)


def _context_exhausted(manifest: RunnerManifest) -> bool:
    """True when the worker session ended because its context window filled."""

    hermes = getattr(manifest, "hermes", None) or {}
    final_text = str(hermes.get("final_text") or "")
    lowered = f"{getattr(manifest, 'error', None) or ''} {final_text}".lower()
    return any(marker in lowered for marker in _CONTEXT_EXHAUSTED_MARKERS)


def _deliverables_validated(
    manifest: RunnerManifest, *, ignore: frozenset[str] = frozenset()
) -> bool:
    """True when every recorded validation check except the rollup passed.

    ``ignore`` lists check names that are expected to fail for this attempt
    (an inherited, already-delivered deliverable on a resumed task — see
    ``_inherited_seed_exemptions``).
    """

    validation = getattr(manifest, "validation", None) or {}
    checks = validation.get("checks") or []
    meaningful = [
        c for c in checks if c.get("name") != "validation:all" and c.get("name") not in ignore
    ]
    return bool(meaningful) and all(c.get("ok") is True for c in meaningful)


_SEED_UPDATED_PREFIX = "custom:seed_updated:"


def _inherited_seed_exemptions(
    manifest: RunnerManifest,
    inherited_artifacts: list[dict[str, Any]] | None,
) -> frozenset[str]:
    """``seed_updated`` failures caused only by reusing already-delivered files.

    Incident 2026-12-22 (task-5fb700cedfd4dbd4): the automatic continuation
    reused the parent attempt's verified workbook unchanged — exactly what the
    resume contract asks — and the runner's ``custom:seed_updated:<file>``
    check then marked the whole continuation failed even though every other
    check (all requested deliverables, formats and formulas) passed. A failing
    check is exempted only when the unchanged file is in this attempt's
    inherited inventory (same name, size and sha256); a seeded deliverable
    that was not inherited keeps failing.
    """

    if not inherited_artifacts:
        return frozenset()
    inherited: dict[str, set[tuple[str, int]]] = {}
    for item in inherited_artifacts:
        if not isinstance(item, dict):
            continue
        digest = str(item.get("sha256") or "")
        name = Path(str(item.get("path") or "")).name
        if not digest or not name:
            continue
        inherited.setdefault(name, set()).add((digest, int(item.get("size") or 0)))
    produced: dict[str, set[tuple[str, int]]] = {}
    for artifact in manifest.artifacts:
        produced.setdefault(artifact.path.name, set()).add((artifact.sha256, artifact.size))
    validation = getattr(manifest, "validation", None) or {}
    exempted: set[str] = set()
    for check in validation.get("checks") or []:
        name = str(check.get("name") or "")
        if check.get("ok") is True or not name.startswith(_SEED_UPDATED_PREFIX):
            continue
        basename = Path(name[len(_SEED_UPDATED_PREFIX) :]).name
        expected = inherited.get(basename)
        actual = produced.get(basename)
        if expected and actual and (expected & actual):
            exempted.add(name)
    return frozenset(exempted)


def _session_clean(manifest: RunnerManifest) -> bool:
    """True when the worker session itself ended normally (exit 0, no error)."""

    hermes = getattr(manifest, "hermes", None) or {}
    return (
        hermes.get("exit_code") == 0
        and not hermes.get("error")
        and not getattr(manifest, "error", None)
    )


def _completion_record(
    manifest: RunnerManifest,
    *,
    delivered: list[str],
    inherited_artifacts: list[dict[str, Any]] | None,
    partial: bool = False,
) -> dict[str, Any]:
    """Durable record separating file delivery, execution and content checks.

    A task can deliver its files after a context reset (execution ended
    uncomfortably), or be delivered partially without validation. Keeping these
    dimensions explicit stops "files exist" from being reported as "complete
    clean run with validated content".
    """

    hermes = getattr(manifest, "hermes", None) or {}
    if _context_exhausted(manifest):
        execution = "context_reset"
    elif _session_clean(manifest):
        execution = "clean"
    elif hermes.get("exit_code") is None:
        execution = "unknown"
    else:
        execution = "error"
    validation = getattr(manifest, "validation", None) or {}
    checks = [c for c in (validation.get("checks") or []) if isinstance(c, dict)]
    failed = [
        str(c.get("name"))
        for c in checks
        if c.get("name") != "validation:all" and c.get("ok") is not True
    ]
    inherited_names = sorted(
        {
            Path(str(item.get("path") or "")).name
            for item in (inherited_artifacts or [])
            if isinstance(item, dict) and item.get("path")
        }
    )
    return {
        "deliverables_delivered": True,
        "partial": partial,
        "session_execution": execution,
        "validation_ok": not failed,
        "failed_checks": failed[:10],
        "content_verification": "validated" if not failed else "partial",
        "delivered_new": [str(name)[:160] for name in delivered[:20]],
        "reused_inherited": inherited_names[:20],
    }


# A clean worker run whose only output is clarifying questions is an
# awaiting-input outcome, not a failure. Production evidence
# (task-a3fd7b5158a900bd, 2026-12-22): the worker honoured the owner's
# ask-first instruction, asked its questions, exited 0 with zero artifacts —
# and the artifact-validation contract then failed the whole task and the
# questions were discarded.
_AWAITING_INPUT_MIN_QUESTION_MARKS = 2
_AWAITING_INPUT_MAX_QUESTIONS = 6
_WORKER_MD_NOISE = re.compile(r"^[\s*_>#•\-–*]+")
_WORKER_NUMBERED_LINE = re.compile(r"^[১-৯0-9]\s*[\.\)\:]")


def _extract_worker_questions(text: str) -> tuple[str, ...]:
    """Markdown-tolerant extraction of the worker's numbered questions.

    Worker output numbers questions like ``**১.**`` with sub-bullets under
    each group; every segment that actually asks something becomes one
    pending-clarification question.
    """

    segments: list[str] = []
    current: list[str] = []
    for raw_line in text.splitlines():
        line = _WORKER_MD_NOISE.sub("", raw_line.strip())
        if not line:
            continue
        if current and _WORKER_NUMBERED_LINE.match(line):
            segments.append(" ".join(current))
            current = [line]
        else:
            current.append(line)
    if current:
        segments.append(" ".join(current))
    questions = tuple(
        segment.strip()[:900]
        for segment in segments
        if ("?" in segment or "？" in segment or "নাকি" in segment)
    )
    if questions:
        return questions[:_AWAITING_INPUT_MAX_QUESTIONS]
    if text.count("?") + text.count("？") >= _AWAITING_INPUT_MIN_QUESTION_MARKS:
        return (" ".join(text.split())[:900],)
    return ()


def _awaiting_input_questions(manifest: RunnerManifest) -> tuple[str, ...]:
    """Questions from a clean completed run that ended by asking the owner.

    Conservative by design: only a worker run with exit code 0, no error, no
    partial declaration and zero artifacts, whose summary is dominated by
    questions, counts. A run that died mid-way, timed out or produced files
    is never reclassified — genuine failures stay failures.
    """

    hermes = getattr(manifest, "hermes", None) or {}
    if hermes.get("exit_code") != 0:
        return ()
    if hermes.get("error") or getattr(manifest, "error", None) or manifest.partial:
        return ()
    if manifest.artifacts:
        return ()
    summary = _safe_delivery_text(str(manifest.summary or ""), "")
    if not summary:
        return ()
    if summary.count("?") + summary.count("？") < _AWAITING_INPUT_MIN_QUESTION_MARKS:
        return ()
    return _extract_worker_questions(summary)


def _autocontinue_enabled() -> bool:
    return (os.environ.get("SAHAYAK_TASK_AUTOCONTINUE", "1").strip().lower()) not in {
        "0",
        "false",
        "no",
        "off",
    }


def _max_continuations() -> int:
    """Bounded automatic-continuation budget for one logical task chain.

    Production incident 2026-12-22: a context-exhausted attempt delivered a
    verified partial and auto-continued; nothing bounded the chain, so a
    continuation that produced no new verified work could restart again
    indefinitely. Default 1 (one continuation, at most two attempts);
    ``SAHAYAK_TASK_MAX_CONTINUATIONS`` may lower or raise it within 0..3.
    """

    raw = os.environ.get("SAHAYAK_TASK_MAX_CONTINUATIONS", "1").strip()
    try:
        value = int(raw)
    except ValueError:
        return 1
    return min(max(value, 0), 3)


def _env_task_timeout_seconds() -> float:
    """Worker wall-clock budget, owner-configurable and bounded.

    Live evidence (research run r6): a genuine 15-university research task
    collected its source data but exceeded the legacy 900 s ceiling while
    writing deliverables. Research/coding workloads need more headroom; the
    bound stays explicit (300..3600 s) so a stuck worker cannot run forever.
    """
    raw = os.environ.get("SAHAYAK_TASK_TIMEOUT_SECONDS", "1800").strip()
    try:
        value = float(raw)
    except ValueError:
        return 1800.0
    return min(max(value, 300.0), 3600.0)


TASK_TIMEOUT_SECONDS = _env_task_timeout_seconds()
_FAILURE_REPLY = "দুঃখিত, কাজটি সম্পন্ন করা যায়নি। পরে আবার চেষ্টা করুন।"
_TIMEOUT_REPLY = "কাজটি নির্ধারিত সময়ের মধ্যে শেষ হয়নি, তাই থামিয়ে দেওয়া হয়েছে।"
# Honest owner-facing failure explanations (incident 2026-12-22: the owner got
# a bare "try again later" with no reason, no state and no resume path).
_FAILURE_REASON_DETAILS = {
    "manifest_not_ok": ("কাজটি চালানো শেষ হয়েছিল, কিন্তু চাহিদাপূর্ণ ফাইলগুলো তৈরি বা যাচাই করা যায়নি।"),
    "agent_task_error": "অভ্যন্তরীণ ত্রুটির কারণে কাজটি থেমে গেছে।",
    "provider_selection_rejected": "নির্বাচিত প্রোভাইডারটি আর বৈধ নয়, তাই কাজটি শুরু করা হয়নি।",
}


def _detailed_failure_reply(reason: str) -> str:
    detail = _FAILURE_REASON_DETAILS.get(reason)
    lines = ["কাজটি সম্পূর্ণ করা যায়নি।"]
    if detail:
        lines.append(f"কারণ: {detail}")
    else:
        lines.append("পরে আবার চেষ্টা করুন।")
    lines.append("কোনো ফাইল তৈরি হয়নি।")
    lines.append(
        "'চালিয়ে যাও' বা 'আবার চেষ্টা করো' লিখলে কাজটি সংরক্ষিত অবস্থা থেকে আবার চালাব; "
        "নতুন কোনো তথ্য বা পরিবর্তন যোগ করতে চাইলে সরাসরি লিখুন।"
    )
    return "\n".join(lines)


_MANIFEST_REPLY = "কাজটি শেষ হয়েছে, কিন্তু ফলাফলের ফাইল পাওয়া যায়নি।"
_PARTIAL_REPLY = (
    "কাজটি সম্পূর্ণ হয়নি, তবে যেসব যাচাইকৃত অংশ তৈরি হয়েছে সেগুলো পাঠাচ্ছি। "
    "এটি চূড়ান্ত বা সম্পূর্ণ রিপোর্ট নয়; বাকি অংশ পরে আবার চেষ্টা করা যাবে।"
)
_BUSY_REPLY = "এই মুহূর্তে সর্বোচ্চ দুইটি কাজ চলছে। একটি শেষ হলে আবার পাঠান, অথবা /tasks দিয়ে চলমান কাজ দেখুন।"
_CONTROL_REGISTRY = task_control.ActiveTaskRegistry(max_concurrent=2)
_REPO = Path(__file__).resolve().parents[1]
_BACKGROUND_TASKS: set[asyncio.Task[None]] = set()
_RUNNING_PROCESSES: dict[str, asyncio.subprocess.Process] = {}
_PAUSED_TASKS: set[str] = set()
_PAUSED_PIDS: dict[str, tuple[int, ...]] = {}
_RESUME_INFLIGHT: dict[str, str] = {}
_PROVIDER_SELECTION_SCHEMA = "sahayak.task-provider-selection.v1"
RESUME_ACK = "আগের কাজের সংরক্ষিত অবস্থা থেকে আবার শুরু করেছি।"
RESUME_USAGE = "ব্যবহার: /taskresume <slug>"


@dataclass(frozen=True, slots=True)
class ResumeResult:
    """Outcome of a live or checkpoint-based resume request."""

    status: str
    slug: str | None = None
    reason: str = ""


class AgentTaskAcknowledgement(str):
    """A reply persisted by the background task, not the normal event reply path."""


class AgentTaskError(Exception):
    """A runner failure whose details are safe to report without subprocess output."""


class AgentTaskTimeout(AgentTaskError):
    """The runner exceeded its bounded execution time."""


class ProviderSelectionRejected(AgentTaskError):
    """A pinned provider route is stale, revoked or not authorized."""


class ManifestArtifact(BaseModel):
    """One absolute host-path artifact declared by the external runner."""

    path: Path
    size: int = Field(ge=0)
    sha256: str = Field(pattern=r"^[0-9a-f]{64}$")

    @field_validator("path")
    @classmethod
    def _absolute_path(cls, value: Path) -> Path:
        if not value.is_absolute():
            raise ValueError("artifact path must be absolute")
        return value


class RunnerManifest(BaseModel):
    """The external runner's stable result contract."""

    # Extra keys (hermes frames, validation checks) are runner diagnostics; the
    # contract stays additive so older manifests keep their existing meaning.
    model_config = ConfigDict(extra="allow")

    ok: bool
    summary: str
    artifacts: list[ManifestArtifact]
    spend: dict[str, Any]
    # Optional fields let a runner declare an honest partial result. Older
    # manifests without them keep their existing meaning.
    status: str | None = None
    partial: bool = False
    partial_reason: str | None = None
    sources: list[str] = Field(default_factory=list)


_CODE_REQUEST_MARKERS = (
    "code",
    "python",
    "script",
    "cli",
    "software",
    "program",
    "api",
    "function",
    "কোড",
    "স্ক্রিপ্ট",
    "সফটওয়্যার",
    "প্রোগ্রাম",
    "কমান্ড",
)
_HELPER_SCRIPT_SUFFIXES = frozenset({".py", ".sh", ".bash", ".ps1", ".bat", ".cmd", ".rb"})
_HELPER_SCRIPT_PREFIXES = (
    "verify",
    "check",
    "chk",
    "create",
    "generate",
    "build",
    "fetch",
    "download",
    "inspect",
)
_TEMP_SUFFIXES = frozenset({".tmp", ".temp", ".bak", ".swp", ".part", ".pyc", ".lock", ".log"})
_INTERNAL_BASENAMES = frozenset({"manifest.json"})
_SECRET_BASENAMES = frozenset({".env", "credentials.json"})
_SECRET_SUFFIXES = frozenset({".key", ".pem", ".token", ".p12", ".pfx"})
_PARTIAL_DOCUMENT_SUFFIXES = frozenset(
    {".pdf", ".md", ".docx", ".txt", ".csv", ".xlsx", ".pptx", ".odt", ".rtf"}
)


def _prompt_requests_code(prompt: str) -> bool:
    folded = prompt.casefold()
    return any(marker in folded for marker in _CODE_REQUEST_MARKERS)


TASK_STATE_DIRNAME = "state"
_STATE_REQUIREMENTS_NAME = "requirements.json"
_STATE_CARRY_FILES = (
    "requirements.json",
    "progress.json",
    "sources.jsonl",
    "failed_sources.jsonl",
    "coverage.json",
    "workbook_spec.json",
    "workbook_result.json",
    "research_data.json",
    "research_raw.json",
    "research_v2.json",
    "research_evidence.json",
)
_INTERNAL_STATE_BASENAMES = frozenset(_STATE_CARRY_FILES) | {"progress.json"}
_MAX_STATE_FILE_BYTES = 2 * 1024 * 1024


def _is_internal_state_path(path: Path) -> bool:
    """True for Sahayak internal working-memory files (never delivered)."""

    parts = tuple(part.casefold() for part in path.parts)
    if TASK_STATE_DIRNAME in parts:
        return True
    return path.name.casefold() in _INTERNAL_STATE_BASENAMES


def _write_state_requirements(seed_dir: Path, goal: str) -> None:
    """Seed the verbatim owner request so the worker never works from a summary."""

    state_dir = seed_dir / TASK_STATE_DIRNAME
    state_dir.mkdir(parents=True, exist_ok=True)
    target = state_dir / _STATE_REQUIREMENTS_NAME
    if target.is_file():
        return
    payload = {
        "schema": "sahayak.task.requirements.v1",
        "original_request": goal,
    }
    target.write_text(json.dumps(payload, ensure_ascii=False), encoding="utf-8")


def _carry_state_files(results_dir: Path, source_task_id: str, seed: Path) -> None:
    """Copy the parent attempt's internal state/ working memory into the seed."""

    source_state = results_dir / source_task_id / TASK_STATE_DIRNAME
    target_state = seed / TASK_STATE_DIRNAME
    target_state.mkdir(parents=True, exist_ok=True)
    if not source_state.is_dir():
        return
    for name in _STATE_CARRY_FILES:
        source = source_state / name
        if not source.is_file() or source.is_symlink():
            continue
        try:
            if source.stat().st_size > _MAX_STATE_FILE_BYTES:
                continue
            shutil.copy2(source, target_state / name)
        except OSError:
            continue


def _manifest_state_summary(manifest: RunnerManifest) -> dict[str, Any] | None:
    raw = getattr(manifest, "state", None)
    if not isinstance(raw, dict):
        extra = getattr(manifest, "model_extra", None) or {}
        raw = extra.get("state") if isinstance(extra, dict) else None
    return raw if isinstance(raw, dict) and raw else None


def _resume_ack_text(snapshot: task_records.TaskSnapshot | None) -> str:
    """Resume acknowledgement that names completed and pending stages."""

    if snapshot is None:
        return RESUME_ACK
    done = [str(item) for item in snapshot.stages_done if str(item).strip()]
    pending = [str(item) for item in snapshot.stages_pending if str(item).strip()]
    if not done and not pending:
        return RESUME_ACK
    lines = [RESUME_ACK]
    if done:
        lines.append("সম্পন্ন ধাপ: " + ", ".join(done[:6]))
    if pending:
        lines.append("বাকি ধাপ: " + ", ".join(pending[:6]))
    return chr(10).join(lines)


def _telegram_delivery_artifacts(
    artifacts: list[ManifestArtifact], prompt: str
) -> list[ManifestArtifact]:
    """Exclude internal helper scripts/temporary files from normal Telegram delivery.

    Artifact files stay in the task directory and manifest for archival; only the
    user-facing Telegram documents are filtered. A file explicitly named by the
    owner is always kept, and if filtering would remove everything the original
    list is returned so a valid task never becomes an empty delivery.
    """
    prompt_folded = prompt.casefold()
    code_requested = _prompt_requests_code(prompt_folded)
    delivered: list[ManifestArtifact] = []
    for artifact in artifacts:
        name = artifact.path.name
        lowered = name.casefold()
        # The full path and the basename can both carry a credential-shaped
        # token (e.g. a temp directory named after an API key). Never send
        # such a path to Telegram, even when the owner named the file.
        if contains_secret(str(artifact.path)) or contains_secret(name):
            continue
        # Internal working memory (state/progress, requirements, workbook
        # spec/result JSON) is never a deliverable, even if the owner text
        # happens to mention its name.
        if _is_internal_state_path(artifact.path):
            continue
        explicit = lowered in prompt_folded or artifact.path.as_posix().casefold() in prompt_folded
        if explicit:
            delivered.append(artifact)
            continue
        parts = tuple(part.casefold() for part in artifact.path.parts)
        if (
            lowered.startswith(".")
            or lowered in _INTERNAL_BASENAMES
            or lowered in _SECRET_BASENAMES
            or artifact.path.suffix.casefold() in _TEMP_SUFFIXES
            or artifact.path.suffix.casefold() in _SECRET_SUFFIXES
            or "__pycache__" in parts
            or ".pytest_cache" in parts
            or lowered.endswith("~")
        ):
            continue
        if artifact.path.suffix.casefold() == ".json" and artifact.path.stem.casefold().endswith(
            "_spec"
        ):
            if "json" not in prompt_folded:
                continue
        if artifact.path.suffix.casefold() in _HELPER_SCRIPT_SUFFIXES:
            stem = artifact.path.stem.casefold()
            if stem.startswith(_HELPER_SCRIPT_PREFIXES):
                continue
            if not code_requested and artifact.path.suffix.casefold() == ".py":
                continue
        delivered.append(artifact)
    # Do not fall back to the original unfiltered list: that would re-introduce
    # helper scripts or a secret-shaped path when every item was filtered.
    return delivered


def _safe_delivery_text(text: str, fallback: str) -> str:
    """Never echo a credential-shaped model summary into Telegram."""
    return fallback if contains_secret(text) else text


def _partial_delivery_artifacts(
    artifacts: list[ManifestArtifact], prompt: str, *, declared_partial: bool
) -> list[ManifestArtifact]:
    """Keep only non-empty, user-facing files from an incomplete task.

    A runner that explicitly declares ``partial=True`` may send any non-empty
    user-facing artifact. Without that declaration, only report/document formats
    are eligible, so a failed scraping run cannot pass off stray HTML or a helper
    script as the requested deliverable.
    """
    nonempty = [artifact for artifact in artifacts if artifact.size > 0]
    delivered = _telegram_delivery_artifacts(nonempty, prompt)
    if declared_partial:
        return delivered
    return [
        artifact
        for artifact in delivered
        if artifact.path.suffix.casefold() in _PARTIAL_DOCUMENT_SUFFIXES
    ]


@dataclass(frozen=True)
class AgentTaskConfig:
    """Resolved subprocess configuration; a missing/invalid runner disables the feature."""

    runner: Path | None
    token_file: Path
    results_dir: Path
    timeout_seconds: float = TASK_TIMEOUT_SECONDS
    ledger: Path | None = None
    network: str = "bridge"
    bridge_url: str = TASK_DEFAULT_BRIDGE_URL
    research_proxy: str = ""
    skills_dir: Path | None = None

    @property
    def enabled(self) -> bool:
        # ``from_env`` also clears runner for invalid explicit paths. Rechecking
        # here keeps directly constructed configs from bypassing the same gate.
        return (
            self.runner is not None
            and self.token_file.is_absolute()
            and self.token_file.is_file()
            and (self.ledger is None or (self.ledger.is_absolute() and self.ledger.is_file()))
            and _valid_worker_configuration(
                self.network, self.bridge_url, self.research_proxy, self.skills_dir
            )
        )

    @classmethod
    def from_env(cls, settings: Settings | None = None) -> AgentTaskConfig:
        """Read explicit environment overrides, then the application's settings."""

        def configured(name: str, fallback: str = "") -> str:
            value = os.environ.get(name)
            if value is not None:
                return value.strip()
            if settings is None:
                return fallback
            return str(getattr(settings, name.lower(), fallback)).strip()

        raw_runner = configured("SAHAYAK_ACCEPTANCE_RUNNER")
        runner: Path | None = None
        if raw_runner:
            candidate = Path(raw_runner).expanduser()
            if candidate.is_absolute() and candidate.is_file():
                runner = candidate.resolve()

        raw_results = configured("SAHAYAK_TASK_RESULTS_DIR", "data/agent-tasks")
        results_dir = _absolute(Path(raw_results or "data/agent-tasks").expanduser())
        raw_token_file = configured("SAHAYAK_BRIDGE_TOKEN_FILE")
        token_file = Path("")
        token_valid = False
        if raw_token_file:
            candidate = Path(raw_token_file).expanduser()
            if candidate.is_absolute() and candidate.is_file():
                token_file = candidate.resolve()
                token_valid = True

        raw_ledger = configured("SAHAYAK_TASK_LEDGER")
        ledger: Path | None = None
        ledger_valid = True
        if raw_ledger:
            ledger_valid = False
            candidate = Path(raw_ledger).expanduser()
            if (
                candidate.is_absolute()
                and candidate.suffix.lower() == ".json"
                and candidate.is_file()
            ):
                ledger = candidate.resolve()
                ledger_valid = True
        network = configured("SAHAYAK_TASK_NETWORK", "bridge")
        bridge_url = configured("SAHAYAK_TASK_BRIDGE_URL", TASK_DEFAULT_BRIDGE_URL).rstrip("/")
        if bridge_url and not bridge_url.endswith("/v1"):
            bridge_url += "/v1"
        research_proxy = configured("SAHAYAK_TASK_RESEARCH_PROXY")
        raw_skills = configured("SAHAYAK_TASK_SKILLS_DIR")
        skills_dir: Path | None = None
        skills_valid = True
        if raw_skills:
            candidate = Path(raw_skills).expanduser()
            if candidate.is_absolute() and candidate.is_dir() and not candidate.is_symlink():
                skills_dir = candidate.resolve()
            else:
                skills_valid = False
        if not token_valid or not ledger_valid or not skills_valid:
            runner = None
        config = cls(
            runner=runner,
            token_file=token_file,
            results_dir=results_dir,
            ledger=ledger,
            network=network,
            bridge_url=bridge_url,
            research_proxy=research_proxy,
            skills_dir=skills_dir,
        )
        if not _valid_worker_configuration(network, bridge_url, research_proxy, skills_dir):
            return cls(
                runner=None,
                token_file=token_file,
                results_dir=results_dir,
                ledger=ledger,
                network=network,
                bridge_url=bridge_url,
                research_proxy=research_proxy,
                skills_dir=skills_dir,
            )
        return config


def _valid_worker_configuration(
    network: str, bridge_url: str, research_proxy: str, skills_dir: Path | None
) -> bool:
    """Validate the actual runner boundary, not merely the presence of env values."""
    skills_valid = skills_dir is None or (
        skills_dir.is_absolute() and skills_dir.is_dir() and not skills_dir.is_symlink()
    )
    if network == "bridge":
        # The Sandbox bridge profile may route public research through the
        # Railway-private research proxy (validated exact endpoint) or leave
        # the proxy off; nothing else is accepted.
        proxy_valid = True
        if research_proxy:
            try:
                validate_research_proxy_url(research_proxy)
            except SandboxError:
                proxy_valid = False
        return bool(bridge_url) and proxy_valid and skills_valid
    return (
        network == TASK_INTERNAL_NETWORK
        and bridge_url == TASK_INTERNAL_BRIDGE_URL
        and research_proxy == TASK_INTERNAL_RESEARCH_PROXY
        and skills_dir is not None
        and skills_valid
    )


def _absolute(path: Path) -> Path:
    return (path if path.is_absolute() else _REPO / path).resolve()


def agent_task_enabled(deps: Deps) -> bool:
    """Return whether the explicitly configured runner is an existing absolute file."""

    return AgentTaskConfig.from_env(deps.settings).enabled


def _task_slug(chat_id: str, user_text: str, *, timestamp: float | None = None) -> str:
    """Build a stable short task slug from the owner, prompt, and one-minute bucket."""

    now = time.time() if timestamp is None else timestamp
    bucket = int(now // 60)
    digest = hashlib.sha256(f"{chat_id}\0{user_text}\0{bucket}".encode()).hexdigest()[:16]
    return f"task-{digest}"


def _provider_snapshot(selection_id: str, provider: Any) -> dict[str, Any]:
    """Build the credential-free provider identity persisted with an accepted task."""

    provider_id = getattr(provider, "id", None)
    version = getattr(provider, "version", None)
    config_hash = getattr(provider, "config_hash", None)
    if (
        not isinstance(selection_id, str)
        or not selection_id.strip()
        or not isinstance(provider_id, str)
        or not provider_id.strip()
        or selection_id != provider_id
        or not isinstance(version, int)
        or isinstance(version, bool)
        or version < 1
        or not isinstance(config_hash, str)
        or re.fullmatch(r"[0-9a-f]{64}", config_hash) is None
    ):
        raise ProviderSelectionRejected("provider selection is not authorized")
    return {
        "schema": _PROVIDER_SELECTION_SCHEMA,
        "selection_id": selection_id,
        "provider_id": provider_id,
        "version": version,
        "config_hash": config_hash,
    }


async def _capture_provider_selection(
    deps: Deps, selection_id: str | None
) -> dict[str, Any] | None:
    """Freeze the selected provider identity without copying credentials."""

    selector = getattr(deps, "provider_selector", None)
    if selection_id is None:
        if selector is None:
            return None
        try:
            selection_id = await selector.load_active_selection()
        except Exception:
            raise ProviderSelectionRejected("provider selection is not authorized") from None
        if selection_id is None:
            return None
    if not isinstance(selection_id, str) or not selection_id.strip() or selector is None:
        raise ProviderSelectionRejected("provider selection is not authorized")
    try:
        provider = await selector.select_active(selection_id.strip())
    except Exception:
        raise ProviderSelectionRejected("provider selection is not authorized") from None
    if provider is None:
        raise ProviderSelectionRejected("provider selection is not authorized")
    _validate_provider_for_task(provider)
    return _provider_snapshot(selection_id.strip(), provider)


def _validate_provider_for_task(provider: Any, *, allow_fallback: bool = False) -> None:
    """Reject stale, inactive, or non-LLM records before they reach a worker."""

    from core.models.provider_registry import canonical_config_hash

    if (
        getattr(provider, "status", None)
        not in ({"active", "fallback"} if allow_fallback else {"active"})
        or getattr(provider, "validated_at", None) is None
        or getattr(provider, "provider_type", None) not in {"llm", "custom"}
        or not isinstance(getattr(provider, "version", None), int)
        or isinstance(getattr(provider, "version", None), bool)
        or getattr(provider, "version", 0) < 1
    ):
        raise ProviderSelectionRejected("provider selection is not authorized")
    digest = getattr(provider, "config_hash", None)
    try:
        actual = canonical_config_hash(provider)
    except Exception:
        raise ProviderSelectionRejected("provider selection is not authorized") from None
    if not isinstance(digest, str) or not hmac.compare_digest(digest, actual):
        raise ProviderSelectionRejected("provider selection is not authorized")


async def _persist_provider_selection(
    deps: Deps, task_id: str, selection: dict[str, Any] | None
) -> dict[str, Any] | None:
    """Persist once; never replace an accepted task's provider fingerprint."""

    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        if task is None:
            raise AgentTaskError("task record is unavailable")
        existing = task.provider_selection
        if existing is not None:
            if not isinstance(existing, dict) or existing != selection:
                raise AgentTaskError("provider selection snapshot changed")
            return dict(existing)
        if selection is not None:
            task.provider_selection = dict(selection)
            await session.commit()
        return dict(selection) if selection is not None else None


async def _load_provider_selection(deps: Deps, task_id: str) -> dict[str, Any] | None:
    """Read the durable provider snapshot for recovery after process restart."""

    async with deps.session_factory() as session:
        task = await session.get(Task, task_id)
        raw = task.provider_selection if task is not None else None
    if raw is None:
        return None
    if (
        not isinstance(raw, dict)
        or raw.get("schema") != _PROVIDER_SELECTION_SCHEMA
        or not isinstance(raw.get("selection_id"), str)
        or not isinstance(raw.get("provider_id"), str)
        or raw.get("selection_id") != raw.get("provider_id")
        or not isinstance(raw.get("version"), int)
        or isinstance(raw.get("version"), bool)
        or raw.get("version", 0) < 1
        or not isinstance(raw.get("config_hash"), str)
        or re.fullmatch(r"[0-9a-f]{64}", raw.get("config_hash", "")) is None
    ):
        raise ProviderSelectionRejected("provider selection snapshot is invalid")
    # Enforce a strict allowlist so future resolver fields cannot persist keys.
    allowed = {"schema", "selection_id", "provider_id", "version", "config_hash"}
    if set(raw) != allowed:
        raise ProviderSelectionRejected("provider selection snapshot is invalid")
    return dict(raw)


async def _resolve_provider_snapshot(deps: Deps, snapshot: dict[str, Any] | None) -> None:
    """Resolve and reauthorize the frozen provider before any worker execution.

    A resolver may implement ``select_snapshot`` or ``resolve_task_snapshot`` to
    restore an approved historical config. Older selectors are accepted only
    when their current active provider exactly matches the saved version/hash.
    """

    if snapshot is None:
        return
    selector = getattr(deps, "provider_selector", None)
    if selector is None:
        raise ProviderSelectionRejected("provider snapshot resolver is unavailable")
    resolver = getattr(selector, "select_snapshot", None) or getattr(
        selector, "resolve_task_snapshot", None
    )
    try:
        if callable(resolver):
            provider = await resolver(
                provider_id=snapshot["provider_id"],
                version=snapshot["version"],
                config_hash=snapshot["config_hash"],
            )
        else:
            provider = await selector.select_active(snapshot["provider_id"])
    except Exception:
        raise ProviderSelectionRejected("provider snapshot is not authorized") from None
    if provider is None:
        raise ProviderSelectionRejected("provider snapshot is not authorized")
    _validate_provider_for_task(provider, allow_fallback=callable(resolver))
    if (
        getattr(provider, "id", None) != snapshot["provider_id"]
        or getattr(provider, "version", None) != snapshot["version"]
        or not hmac.compare_digest(
            str(getattr(provider, "config_hash", "")), snapshot["config_hash"]
        )
    ):
        raise ProviderSelectionRejected("provider snapshot is stale or unauthorized")


# Resumed prompts carry the owner's answers (apps.clarifications.
# compose_resumed_prompt); re-interviewing them would loop forever.
_RESUMED_PROMPT_MARKER_RE = re.compile(r"Owner's answers:|clarifying questions", re.IGNORECASE)
_CLARIFY_HEADER = "শুরু করার আগে কয়েকটি জিজ্ঞাসা:"
_CLARIFY_FOOTER = "উত্তর দিলেই কাজ শুরু করব (আংশিক উত্তরেও চলবে); 'বাতিল' লিখলে কাজটি বাতিল হবে।"
_CLARIFY_NUMERALS = ("১", "২", "৩", "৪")


def _format_clarify_reply(questions: tuple[str, ...]) -> str:
    lines = [_CLARIFY_HEADER, ""]
    for index, question in enumerate(questions[: len(_CLARIFY_NUMERALS)]):
        numeral = _CLARIFY_NUMERALS[index] if index < len(_CLARIFY_NUMERALS) else str(index + 1)
        lines.append(f"{numeral}. {question}")
    lines.append("")
    lines.append(_CLARIFY_FOOTER)
    return "\n".join(lines)


async def maybe_clarify_before_launch(deps: Deps, chat_id: str, user_text: str) -> str | None:
    """Ask the owner 3-4 questions before Sandbox execution when they are needed.

    One bounded semantic decision (``apps.task_clarify`` through the bridge)
    honours an explicit ask-first instruction in any language and pauses
    execution when essential parameters the owner must supply are missing —
    regardless of which entry point selected the task (keyword intent, Hermes
    route, or an explicit /task command) and regardless of subject. Durable
    pending state (``apps.clarifications``) makes the owner's next natural
    answer resume the original request. Fail-open: any error returns ``None``
    and the task launches exactly as before.
    """

    try:
        text = (user_text or "").strip()
        if not text or _RESUMED_PROMPT_MARKER_RE.search(text):
            return None
        if not agent_task_enabled(deps):
            return None
        if await clarifications.load_pending(deps, chat_id) is not None:
            # Questions are already pending; never stack a second interview.
            return None
        from apps import hermes_integration

        config_cls = getattr(hermes_integration, "HermesBridgeConfig", None)
        integration_cls = getattr(hermes_integration, "HermesIntegration", None)
        if config_cls is None or integration_cls is None:
            return None
        bridge = config_cls.from_env()
        if not bridge.token or not bridge.url:
            return None
        integration = integration_cls(deps, bridge)
        context = await integration.routing_context_text(text)
        questions = await integration.clarify_questions(text, context)
        if not questions:
            return None
        await clarifications.save_pending(deps, chat_id, text, questions)
        log.info(
            "agent_task.clarify_before_launch",
            chat_id=str(chat_id),
            questions=len(questions),
        )
        return _format_clarify_reply(questions)
    except Exception:
        log.warning("agent_task.clarify_gate_failed", error="clarification_error")
        return None


def schedule_agent_task(
    deps: Deps,
    chat_id: str,
    user_text: str,
    *,
    selection_id: str | None = None,
) -> asyncio.Task[None]:
    """Keep a strong reference to background work so the poller can return immediately."""

    task = asyncio.create_task(
        run_agent_task(deps, chat_id, user_text, selection_id=selection_id),
        name=f"sahayak-agent-{_task_slug(chat_id, user_text)}",
    )
    _BACKGROUND_TASKS.add(task)
    task.add_done_callback(_task_done)
    return task


def _task_done(task: asyncio.Task[None]) -> None:
    _BACKGROUND_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        log.error("agent_task.background_failed", error=type(exc).__name__)


_TASK_LOCKS: dict[str, asyncio.Lock] = {}


async def _task_ack_exists(deps: Deps, slug: str) -> bool:
    async with deps.session_factory() as session:
        row = await session.scalar(
            select(Outbox.id).where(Outbox.dedupe_key == f"agent-task:{slug}:ack")
        )
    return row is not None


async def run_agent_task(
    deps: Deps,
    chat_id: str,
    user_text: str,
    *,
    selection_id: str | None = None,
) -> None:
    """Run one owner task with per-slug serialization and durable duplicate suppression."""

    config = AgentTaskConfig.from_env(deps.settings)
    if not config.enabled:
        log.info("agent_task.disabled", reason="configuration_unavailable")
        return
    slug = _task_slug(chat_id, user_text)
    try:
        _CONTROL_REGISTRY.register(
            slug,
            chat_id,
            handle=asyncio.current_task(),
            goal=user_text,
        )
    except task_control.ConcurrencyLimitError:
        await _enqueue_payloads(
            deps,
            chat_id,
            [({"text": _BUSY_REPLY}, f"agent-task:{slug}:busy")],
        )
        log.info("agent_task.concurrency_limited", task_slug=slug)
        return
    except task_control.DuplicateTaskError:
        log.info("agent_task.duplicate_ignored", task_slug=slug)
        return
    final_status = "failed"
    try:
        lock = _TASK_LOCKS.setdefault(slug, asyncio.Lock())
        async with lock:
            if await _task_ack_exists(deps, slug):
                log.info("agent_task.duplicate_ignored", task_slug=slug)
                final_status = "completed"
                return
            # Bounded autonomous recovery (Master Plan B.5/7C behavior): one
            # automatic retry when the first attempt fails with a transient
            # execution error. Timeouts and configuration problems are never
            # retried; the owner-facing failure reply stays honest either way.
            for attempt in (1, 2):
                try:
                    await _run_agent_task_locked(
                        deps,
                        chat_id,
                        user_text,
                        config,
                        slug,
                        selection_id=selection_id,
                    )
                    break
                except AgentTaskTimeout:
                    raise
                except AgentTaskError as exc:
                    if attempt == 2 or "configuration is unavailable" in str(exc):
                        raise
                    log.warning(
                        "agent_task.auto_retry",
                        task_slug=slug,
                        attempt=attempt,
                        error=type(exc).__name__,
                    )
                    await asyncio.sleep(5)
        snapshot = await task_records.snapshot(deps, slug, chat_id)
        if snapshot is not None and snapshot.status == "succeeded":
            final_status = "completed"
        elif snapshot is not None and snapshot.status == "cancelled":
            final_status = "cancelled"
        elif snapshot is not None and snapshot.status == "awaiting_input":
            # Registry-side the task is suspended (awaiting owner answers); the
            # durable record keeps the precise awaiting_input status.
            final_status = "paused"
    except asyncio.CancelledError:
        final_status = "cancelled"
        raise
    finally:
        _CONTROL_REGISTRY.unregister(slug, chat_id, final_status=final_status)


def active_agent_tasks(chat_id: str) -> tuple[task_control.TaskControlSnapshot, ...]:
    """Owner-scoped snapshots of currently active tasks."""
    return _CONTROL_REGISTRY.snapshot_all(chat_id)


async def agent_task_status(
    deps: Deps, chat_id: str, slug: str
) -> task_control.TaskControlSnapshot | task_records.TaskSnapshot | None:
    """Return the live control snapshot, or the durable record after completion."""
    live = _CONTROL_REGISTRY.snapshot(slug, chat_id)
    if live is not None:
        return live
    return await task_records.snapshot(deps, slug, chat_id)


async def cancel_agent_task(deps: Deps, chat_id: str, slug: str) -> bool:
    """Request cancellation and interrupt a running asyncio task if present."""
    if not _CONTROL_REGISTRY.request_cancel(slug, chat_id):
        return False
    await task_records.safe(
        "cancel_requested",
        task_records.request_cancel(deps, slug, chat_id),
    )
    config = AgentTaskConfig.from_env(deps.settings)
    if _remote_worker_expected(config):
        sandbox_id = await _wait_for_sandbox_control(config, slug, timeout=5.0)
        if sandbox_id is not None and not await _run_railway_control("destroy", sandbox_id):
            log.warning("agent_task.remote_cancel_failed", task_slug=slug)
    handle = _CONTROL_REGISTRY.get_handle(slug, chat_id)
    if isinstance(handle, asyncio.Task) and not handle.done():
        handle.cancel()
    return True


def _windows_process_order(pid: int) -> list[int]:
    """Return the process tree deepest-first using the Windows toolhelp API."""
    import ctypes

    class PROCESSENTRY32W(ctypes.Structure):
        _fields_ = [
            ("dwSize", ctypes.c_ulong),
            ("cntUsage", ctypes.c_ulong),
            ("th32ProcessID", ctypes.c_ulong),
            ("th32DefaultHeapID", ctypes.c_void_p),
            ("th32ModuleID", ctypes.c_ulong),
            ("cntThreads", ctypes.c_ulong),
            ("th32ParentProcessID", ctypes.c_ulong),
            ("pcPriClassBase", ctypes.c_long),
            ("dwFlags", ctypes.c_ulong),
            ("szExeFile", ctypes.c_wchar * 260),
        ]

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.CreateToolhelp32Snapshot.restype = ctypes.c_void_p
    snapshot = kernel32.CreateToolhelp32Snapshot(0x00000002, 0)
    invalid = ctypes.c_void_p(-1).value
    if snapshot in (None, invalid):
        return [pid]
    children: dict[int, list[int]] = {}
    try:
        entry = PROCESSENTRY32W()
        entry.dwSize = ctypes.sizeof(PROCESSENTRY32W)
        if not kernel32.Process32FirstW(snapshot, ctypes.byref(entry)):
            return [pid]
        while True:
            children.setdefault(int(entry.th32ParentProcessID), []).append(int(entry.th32ProcessID))
            if not kernel32.Process32NextW(snapshot, ctypes.byref(entry)):
                break
    finally:
        kernel32.CloseHandle(ctypes.c_void_p(snapshot))

    order: list[int] = []

    def visit(current: int) -> None:
        for child in children.get(current, ()):
            visit(child)
        order.append(current)

    visit(pid)
    return order


def _windows_set_suspended(pid: int, suspend: bool) -> bool:
    import ctypes

    ntdll = ctypes.WinDLL("ntdll")
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    handle = kernel32.OpenProcess(0x0800, False, pid)  # PROCESS_SUSPEND_RESUME
    if not handle:
        return False
    try:
        fn = ntdll.NtSuspendProcess if suspend else ntdll.NtResumeProcess
        return int(fn(handle)) == 0
    finally:
        kernel32.CloseHandle(handle)


def _suspend_process_tree(process: asyncio.subprocess.Process) -> tuple[int, ...]:
    """Suspend the runner and all descendants; return the affected pids."""
    if os.name == "nt":
        order = _windows_process_order(process.pid)
        suspended = tuple(pid for pid in order if _windows_set_suspended(pid, True))
        if len(suspended) != len(order):
            for pid in reversed(suspended):
                _windows_set_suspended(pid, False)
            return ()
        return suspended
    killpg = getattr(os, "killpg", None)
    sigstop = getattr(signal, "SIGSTOP", None)
    if killpg is None or sigstop is None:
        return ()
    try:
        killpg(process.pid, sigstop)
        return (process.pid,)
    except OSError:
        return ()


def _resume_process_tree(pids: tuple[int, ...]) -> None:
    if os.name == "nt":
        # Resume the launcher/root first so it cannot observe suspended children.
        for pid in reversed(pids):
            _windows_set_suspended(pid, False)
        return
    sigcont = getattr(signal, "SIGCONT", None)
    killpg = getattr(os, "killpg", None)
    if sigcont is None or killpg is None:
        return
    for pid in pids:
        try:
            killpg(pid, sigcont)
        except OSError:
            continue


def _sandbox_control_path(config: AgentTaskConfig, slug: str) -> Path:
    return config.results_dir / slug / ".sandbox-control.json"


def _remote_worker_expected(config: AgentTaskConfig) -> bool:
    return config.runner is not None and "railway_sandbox_task_runner" in config.runner.name


def _read_sandbox_id(path: Path) -> str | None:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    value = payload.get("sandbox_id") if isinstance(payload, dict) else None
    if isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,128}", value):
        return value
    return None


async def _run_railway_control(action: str, sandbox_id: str) -> bool:
    """Pause/resume containers or destroy the remote Sandbox itself."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", sandbox_id):
        return False
    executable = os.environ.get("RAILWAY_CLI", "railway")
    scope: list[str] = []
    project = (
        os.environ.get("SAHAYAK_RAILWAY_PROJECT_ID") or os.environ.get("RAILWAY_PROJECT_ID") or ""
    ).strip()
    environment = (
        os.environ.get("SAHAYAK_RAILWAY_ENVIRONMENT_ID")
        or os.environ.get("RAILWAY_ENVIRONMENT_ID")
        or ""
    ).strip()
    if project:
        scope.extend(("--project", project))
    if environment:
        scope.extend(("--environment", environment))
    if action == "destroy":
        argv = [executable, "sandbox", "destroy", "--id", sandbox_id, *scope]
    else:
        verb = "pause" if action == "pause" else "unpause"
        argv = [
            executable,
            "sandbox",
            "exec",
            "--id",
            sandbox_id,
            *scope,
            "--timeout",
            "30",
            "--",
            "sh",
            "-c",
            f"docker {verb} $(docker ps -q)",
        ]
    try:
        process = await asyncio.create_subprocess_exec(
            *argv,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        await asyncio.wait_for(process.wait(), timeout=45.0)
        return process.returncode == 0
    except (OSError, TimeoutError):
        return False


async def _wait_for_sandbox_control(
    # Wall-clock budget for polling, not an awaitable timeout (ruff ASYNC109).
    config: AgentTaskConfig,
    slug: str,
    timeout: float = 30.0,  # noqa: ASYNC109
) -> str | None:
    path = _sandbox_control_path(config, slug)
    deadline = asyncio.get_running_loop().time() + timeout
    while asyncio.get_running_loop().time() < deadline:
        sandbox_id = await asyncio.to_thread(_read_sandbox_id, path)
        if sandbox_id:
            return sandbox_id
        await asyncio.sleep(0.2)
    return None


async def pause_agent_task(deps: Deps, chat_id: str, slug: str) -> bool:
    """Pause a live task by suspending its actual runner process tree."""
    live = _CONTROL_REGISTRY.snapshot(slug, chat_id)
    if live is None:
        return False
    if live.status in {"paused", "pausing"}:
        return True
    if not _CONTROL_REGISTRY.request_pause(slug, chat_id):
        return False
    process: asyncio.subprocess.Process | None = None
    for _ in range(30):
        process = _RUNNING_PROCESSES.get(slug)
        if process is not None and process.returncode is None:
            break
        await asyncio.sleep(0.1)
    if process is None or process.returncode is not None:
        _CONTROL_REGISTRY.request_resume(slug, chat_id)
        return False
    suspended = _suspend_process_tree(process)
    if not suspended:
        _CONTROL_REGISTRY.request_resume(slug, chat_id)
        return False
    _PAUSED_TASKS.add(slug)
    _PAUSED_PIDS[slug] = suspended
    config = AgentTaskConfig.from_env(deps.settings)
    if _remote_worker_expected(config):
        sandbox_id = await _wait_for_sandbox_control(config, slug, timeout=20.0)
        if sandbox_id is None or not await _run_railway_control("pause", sandbox_id):
            _resume_process_tree(suspended)
            _PAUSED_TASKS.discard(slug)
            _PAUSED_PIDS.pop(slug, None)
            _CONTROL_REGISTRY.request_resume(slug, chat_id)
            log.warning("agent_task.remote_pause_failed", task_slug=slug)
            return False
    if not _CONTROL_REGISTRY.acknowledge_pause(slug, chat_id):
        _resume_process_tree(suspended)
        _PAUSED_TASKS.discard(slug)
        _PAUSED_PIDS.pop(slug, None)
        return False
    await task_records.safe(
        "pause",
        task_records.set_pause_state(deps, slug, paused=True),
    )
    log.info("agent_task.paused", task_slug=slug, processes=len(suspended))
    return True


async def resume_agent_task(deps: Deps, chat_id: str, slug: str) -> ResumeResult:
    """Resume a suspended task, or rebuild a new task from a saved checkpoint."""
    live = _CONTROL_REGISTRY.snapshot(slug, chat_id)
    if live is not None:
        if live.status not in {"paused", "pausing"}:
            return ResumeResult("already_running", slug)
        config = AgentTaskConfig.from_env(deps.settings)
        if _remote_worker_expected(config):
            sandbox_id = await _wait_for_sandbox_control(config, slug, timeout=10.0)
            if sandbox_id is None or not await _run_railway_control("resume", sandbox_id):
                log.warning("agent_task.remote_resume_failed", task_slug=slug)
                return ResumeResult("not_resumable", slug, "remote Sandbox did not resume")
        pids = _PAUSED_PIDS.pop(slug, None)
        if pids:
            _resume_process_tree(pids)
        _PAUSED_TASKS.discard(slug)
        if not _CONTROL_REGISTRY.request_resume(slug, chat_id):
            return ResumeResult("not_resumable", slug, "task is cancelling")
        await task_records.safe(
            "resume",
            task_records.set_pause_state(deps, slug, paused=False),
        )
        log.info("agent_task.resumed", task_slug=slug)
        return ResumeResult("resumed", slug)

    snapshot = await task_records.snapshot(deps, slug, chat_id)
    if snapshot is None:
        return ResumeResult("not_found", slug)
    return await _resume_from_checkpoint(deps, chat_id, snapshot)


async def _resume_from_checkpoint(
    deps: Deps, chat_id: str, snapshot: task_records.TaskSnapshot
) -> ResumeResult:
    if snapshot.cancel_requested or snapshot.status == "cancelled":
        return ResumeResult("not_resumable", snapshot.task_id, "task was cancelled")
    if snapshot.status == "running":
        # The process is gone (no live handle); the restart left a stale record.
        await task_recovery.mark_interrupted(deps, snapshot.task_id)
        refreshed = await task_records.snapshot(deps, snapshot.task_id, chat_id)
        if refreshed is None:
            return ResumeResult("not_found", snapshot.task_id)
        snapshot = refreshed
    if snapshot.status != "failed":
        return ResumeResult("not_resumable", snapshot.task_id, f"status is {snapshot.status}")
    if "interrupted" not in (snapshot.error or "").lower():
        return ResumeResult(
            "not_resumable", snapshot.task_id, "task did not stop at an interrupted checkpoint"
        )
    has_checkpoint = bool(snapshot.checkpoint)
    has_work = any(text.strip() for text in snapshot.progress) or any(
        artifact.get("verified") is True for artifact in snapshot.artifacts
    )
    if not has_work and not has_checkpoint:
        return ResumeResult(
            "not_resumable", snapshot.task_id, "no checkpoint or verified work to reuse"
        )
    existing = _RESUME_INFLIGHT.get(snapshot.task_id)
    if existing:
        return ResumeResult("scheduled", existing)
    config = AgentTaskConfig.from_env(deps.settings)
    if not config.enabled:
        return ResumeResult("disabled", snapshot.task_id, "agent task runtime is disabled")
    new_slug = _resume_slug(chat_id, snapshot.task_id)
    seed_dir, inherited, checkpoint_path = await asyncio.to_thread(
        _stage_resume_seed, config.results_dir, new_slug, snapshot
    )
    prompt = task_recovery.build_resume_prompt(
        snapshot,
        artifacts=inherited,
        checkpoint_path=checkpoint_path,
    )
    background = asyncio.create_task(
        run_resumed_agent_task(
            deps,
            chat_id,
            snapshot,
            new_slug=new_slug,
            seed_dir=seed_dir,
            prompt=prompt,
            inherited_artifacts=inherited,
        ),
        name=f"sahayak-resume-{new_slug}",
    )
    _BACKGROUND_TASKS.add(background)
    _RESUME_INFLIGHT[snapshot.task_id] = new_slug
    background.add_done_callback(_task_done)

    def _clear(_task: asyncio.Task[None], source_id: str = snapshot.task_id) -> None:
        _RESUME_INFLIGHT.pop(source_id, None)

    background.add_done_callback(_clear)
    log.info("agent_task.resume_scheduled", source=snapshot.task_id, task_slug=new_slug)
    return ResumeResult("scheduled", new_slug)


async def _maybe_autocontinue(
    deps: Deps,
    chat_id: str,
    slug: str,
    config: AgentTaskConfig,
    manifest: RunnerManifest,
) -> None:
    """Schedule ONE bounded continuation when a context-exhausted session progressed.

    The worker's context window (not the wall clock, not a crash) is the only
    trigger. Each source task may schedule at most one continuation, and the
    durable chain depth caps the whole logical task (``SAHAYAK_TASK_MAX_CONTINUATIONS``,
    default 1). A continuation is only scheduled when the attempt produced at
    least one verified artifact that was *not* inherited from its parent — no
    automatic restart without strict progress (incident 2026-12-22).
    """

    if not _autocontinue_enabled() or not _context_exhausted(manifest):
        return
    snapshot = await task_records.snapshot(deps, slug, chat_id)
    if snapshot is None:
        return
    skip_reason = _continuation_skip_reason(snapshot, manifest)
    if skip_reason is not None:
        log.info(
            "agent_task.autocontinue_skipped",
            task_slug=slug,
            reason=skip_reason,
        )
        return
    if _RESUME_INFLIGHT.get(slug):
        return
    new_slug = _resume_slug(chat_id, slug)
    # Atomic durable claim BEFORE any staging work: two concurrent workers (or
    # a restart racing the first claim) can never schedule two continuations.
    try:
        started = await task_records.autocontinue_started(deps, slug, new_slug)
    except Exception as exc:
        log.warning("agent_task.autocontinue_mark_failed", task_slug=slug, error=type(exc).__name__)
        return
    if started is not True:
        log.info("agent_task.autocontinue_skipped", task_slug=slug, reason="already_marked")
        return
    try:
        seed_dir, inherited, checkpoint_path = await asyncio.to_thread(
            _stage_resume_seed, config.results_dir, new_slug, snapshot
        )
    except Exception as exc:
        log.warning(
            "agent_task.autocontinue_stage_failed", task_slug=slug, error=type(exc).__name__
        )
        await task_records.safe(
            "autocontinue_release",
            task_records.release_autocontinue(deps, slug),
        )
        return
    prompt = task_recovery.build_resume_prompt(
        snapshot,
        artifacts=inherited,
        checkpoint_path=checkpoint_path,
    )
    prompt += (
        "\n\nNote: the previous session ended because its context window filled, "
        "not because the work was impossible. Continue from the seeded files and "
        "produce the deliverables that are still missing; verify every file you "
        "produce before finishing."
    )
    background = asyncio.create_task(
        run_resumed_agent_task(
            deps,
            chat_id,
            snapshot,
            new_slug=new_slug,
            seed_dir=seed_dir,
            prompt=prompt,
            inherited_artifacts=inherited,
        ),
        name=f"sahayak-autocontinue-{new_slug}",
    )
    _BACKGROUND_TASKS.add(background)
    _RESUME_INFLIGHT[slug] = new_slug
    background.add_done_callback(_task_done)

    def _clear(_task: asyncio.Task[None], source_id: str = slug) -> None:
        _RESUME_INFLIGHT.pop(source_id, None)

    background.add_done_callback(_clear)
    log.info("agent_task.autocontinue_scheduled", source=slug, task_slug=new_slug)


def _resume_slug(chat_id: str, source_task_id: str) -> str:
    digest = hashlib.sha256(
        f"{chat_id}\0resume\0{source_task_id}\0{time.time_ns()}".encode()
    ).hexdigest()[:16]
    return f"task-{digest}"


def _continuation_skip_reason(
    snapshot: task_records.TaskSnapshot, manifest: RunnerManifest
) -> str | None:
    """Why a context-exhausted attempt must not auto-continue (None = allowed).

    General recovery bounds from the 2026-12-22 acceptance contract:
    a continuation needs durable strict progress — a verified artifact the
    parent did not already produce, OR a genuinely advanced checkpoint (the
    worker's saved stage progress moved past what the parent already had) —
    and must stay inside the chain budget.
    """

    if not _context_exhausted(manifest):
        return "not_context_exhausted"
    if snapshot.status != "failed":
        return "not_failed"
    if snapshot.continuation_depth >= _max_continuations():
        return "continuation_bound_reached"
    inherited = snapshot.inherited_hashes
    fresh = [
        artifact
        for artifact in snapshot.artifacts
        if artifact.get("verified") is True and str(artifact.get("sha256") or "") not in inherited
    ]
    if fresh:
        return None
    checkpoint_advanced = (
        bool(snapshot.stage_signature)
        and snapshot.stage_signature != snapshot.inherited_stage_signature
        and bool(set(snapshot.stages_done) - set(snapshot.inherited_stages_done))
    )
    if checkpoint_advanced:
        return None
    return "no_verified_new_progress"


def _new_artifacts_only(
    artifacts: list[ManifestArtifact],
    inherited_artifacts: list[dict[str, Any]] | None,
) -> list[ManifestArtifact]:
    """Drop artifacts inherited from the parent attempt (already delivered).

    Incident 2026-12-22: the automatic continuation re-declared the seeded
    ``usa_wholesale_business_plan.md`` and the owner received the same file
    twice. Identity is the verified (sha256, size) pair, never the name.
    """

    if not inherited_artifacts:
        return list(artifacts)
    delivered = {
        (str(item.get("sha256") or ""), int(item.get("size") or 0))
        for item in inherited_artifacts
        if isinstance(item, dict) and item.get("sha256")
    }
    if not delivered:
        return list(artifacts)
    return [artifact for artifact in artifacts if (artifact.sha256, artifact.size) not in delivered]


def _within(path: Path, root: Path) -> bool:
    try:
        path.resolve(strict=True).relative_to(root.resolve(strict=True))
        return True
    except (OSError, ValueError):
        return False


def _seed_name(name: str, used: set[str], index: int) -> str:
    candidate = str(Path(name)).lstrip("/")
    if not candidate or ".." in Path(candidate).parts:
        candidate = f"artifact-{index}"
    if candidate in used:
        path = Path(candidate)
        candidate = str(path.with_name(f"{path.stem}-{index}{path.suffix}"))
    used.add(candidate)
    return candidate


def _stage_resume_seed(
    results_dir: Path, new_slug: str, snapshot: task_records.TaskSnapshot
) -> tuple[Path, list[dict[str, Any]], str | None]:
    """Copy only verified artifacts/checkpoint into a fresh seed workspace."""
    root = results_dir.resolve()
    task_dir = results_dir / new_slug
    seed = task_dir / "seed"
    seed.mkdir(parents=True, exist_ok=True)
    used: set[str] = set()
    inherited: list[dict[str, Any]] = []
    for index, artifact in enumerate(snapshot.artifacts, 1):
        if artifact.get("verified") is not True:
            continue
        raw = str(artifact.get("path") or "").strip()
        if not raw:
            continue
        source = Path(raw)
        if not source.is_file() or not _within(source, root):
            continue
        task_root = root / snapshot.task_id
        try:
            relative = source.resolve().relative_to(task_root.resolve())
        except ValueError:
            relative = Path(source.name)
        name = _seed_name(relative.as_posix(), used, index)
        target = seed / name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(source, target)
        digest = _sha256_file(target)
        if artifact.get("sha256") and digest != artifact.get("sha256"):
            target.unlink(missing_ok=True)
            continue
        inherited.append(
            {
                "path": f"/workspace/{name}",
                "size": target.stat().st_size,
                "sha256": digest,
                "verified": True,
            }
        )
    # Cumulative chain inventory: files delivered by *earlier* attempts
    # (grandparent continuations) live in the parent's task directory too.
    # Seed them as well so a depth-N continuation starts with every verified
    # deliverable of the chain and validation evaluates the whole chain.
    carried = {item["sha256"] for item in inherited}
    for item in getattr(snapshot, "chain_inventory", ()):
        sha = str(item.get("sha256") or "")
        rel_name = str(item.get("name") or "")
        if not sha or not rel_name or sha in carried:
            continue
        parts = Path(rel_name).parts
        if not parts or any(part in {"..", ""} for part in parts) or Path(rel_name).is_absolute():
            continue
        candidate = results_dir / snapshot.task_id / rel_name
        if not candidate.is_file() or not _within(candidate, root):
            continue
        target = seed / rel_name
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(candidate, target)
        if _sha256_file(target) != sha:
            target.unlink(missing_ok=True)
            continue
        inherited.append(
            {
                "path": f"/workspace/{rel_name}",
                "size": int(item.get("size") or target.stat().st_size),
                "sha256": sha,
                "verified": True,
            }
        )
        carried.add(sha)
    checkpoint_path: str | None = None
    if snapshot.checkpoint:
        source = Path(snapshot.checkpoint)
        if source.is_file() and _within(source, root):
            name = _seed_name(f"checkpoint-{source.name}", used, 999)
            target = seed / name
            shutil.copy2(source, target)
            checkpoint_path = f"/workspace/{name}"
        elif source.is_dir() and _within(source, root):
            target = seed / "checkpoint"
            shutil.copytree(source, target, dirs_exist_ok=True)
            checkpoint_path = "/workspace/checkpoint"
    # Carry the worker's internal working memory (requirements, progress
    # checkpoint, source summaries, workbook spec) into the fresh workspace so
    # the continuation resumes at the first unfinished stage and can render a
    # missing workbook deterministically without repeating research.
    _carry_state_files(results_dir, snapshot.task_id, seed)
    _write_state_requirements(seed, snapshot.goal)
    return seed, inherited, checkpoint_path


async def run_resumed_agent_task(
    deps: Deps,
    chat_id: str,
    source: task_records.TaskSnapshot,
    *,
    new_slug: str,
    seed_dir: Path,
    prompt: str,
    inherited_artifacts: list[dict[str, Any]],
) -> None:
    """Run a checkpoint-resumed task with the same delivery/approval boundaries."""
    config = AgentTaskConfig.from_env(deps.settings)
    if not config.enabled:
        return
    try:
        _CONTROL_REGISTRY.register(
            new_slug,
            chat_id,
            handle=asyncio.current_task(),
            goal=source.goal,
        )
    except task_control.ConcurrencyLimitError:
        await _enqueue_payloads(
            deps,
            chat_id,
            [({"text": _BUSY_REPLY}, f"agent-task:{new_slug}:busy")],
        )
        return
    except task_control.DuplicateTaskError:
        return
    final_status = "failed"
    try:
        lock = _TASK_LOCKS.setdefault(new_slug, asyncio.Lock())
        async with lock:
            await _run_agent_task_locked(
                deps,
                chat_id,
                source.goal,
                config,
                new_slug,
                prompt=prompt,
                resume_from=source,
                seed_dir=seed_dir,
                inherited_artifacts=inherited_artifacts,
            )
        snapshot = await task_records.snapshot(deps, new_slug, chat_id)
        if snapshot is not None and snapshot.status == "succeeded":
            final_status = "completed"
        elif snapshot is not None and snapshot.status == "cancelled":
            final_status = "cancelled"
    except asyncio.CancelledError:
        final_status = "cancelled"
        raise
    finally:
        _CONTROL_REGISTRY.unregister(new_slug, chat_id, final_status=final_status)


async def _run_agent_task_locked(
    deps: Deps,
    chat_id: str,
    user_text: str,
    config: AgentTaskConfig,
    slug: str,
    *,
    prompt: str | None = None,
    resume_from: task_records.TaskSnapshot | None = None,
    seed_dir: Path | None = None,
    inherited_artifacts: list[dict[str, Any]] | None = None,
    selection_id: str | None = None,
) -> None:
    goal = resume_from.goal if resume_from is not None else user_text
    ack = TASK_ACK if resume_from is None else _resume_ack_text(resume_from)
    try:
        await task_records.safe(
            "create",
            task_records.create_or_touch(deps, slug, chat_id, goal),
        )
        persisted_selection = await _load_provider_selection(deps, slug)
        if persisted_selection is None and resume_from is not None:
            persisted_selection = await _load_provider_selection(deps, resume_from.task_id)
        if persisted_selection is None:
            persisted_selection = await _capture_provider_selection(deps, selection_id)
        if selection_id is not None and (
            persisted_selection is None
            or selection_id.strip() != persisted_selection["selection_id"]
        ):
            raise ProviderSelectionRejected("provider selection snapshot does not match task route")
        persisted_selection = await _persist_provider_selection(deps, slug, persisted_selection)
        await _resolve_provider_snapshot(deps, persisted_selection)

        # The durable selection snapshot precedes acknowledgement and all worker
        # activity. A crash after acceptance therefore cannot silently re-route.
        await _enqueue_payloads(
            deps,
            chat_id,
            [({"text": ack}, f"agent-task:{slug}:ack")],
        )
        if resume_from is not None:
            await task_records.safe(
                "seed_resume",
                task_records.seed_resumed_state(
                    deps,
                    slug,
                    resume_from,
                    artifacts=inherited_artifacts or (),
                    checkpoint=(Path(resume_from.checkpoint) if resume_from.checkpoint else None),
                ),
            )
        effective_seed = seed_dir
        if effective_seed is None:
            # Seed the verbatim original requirements into state/ so the worker
            # can always re-read the complete owner request (2026-12-22).
            prepared = config.results_dir / slug / "seed"
            try:
                await asyncio.to_thread(_write_state_requirements, prepared, goal)
            except OSError:
                log.warning("agent_task.state_seed_failed", task_slug=slug)
            else:
                effective_seed = prepared
        progress_task = asyncio.create_task(
            _send_progress_updates(deps, chat_id, slug, config.timeout_seconds)
        )
        try:
            await _run_subprocess(
                config,
                slug,
                prompt or user_text,
                chat_id=chat_id,
                seed_dir=effective_seed,
                selection_id=(persisted_selection["selection_id"] if persisted_selection else None),
                provider_snapshot=persisted_selection,
            )
        finally:
            progress_task.cancel()
            try:
                await progress_task
            except asyncio.CancelledError:
                pass
            except Exception:
                # Progress is non-gating: a durable-outbox failure during a
                # progress tick must never turn a successful Hermes task into
                # a false failure notice.
                log.warning("agent_task.progress_failed", task_slug=slug)
        manifest_path = config.results_dir / slug / "manifest.json"
        try:
            manifest = await asyncio.to_thread(_read_manifest, manifest_path)
        except (OSError, ValueError) as exc:
            log.warning(
                "agent_task.manifest_unavailable",
                task_slug=slug,
                error=type(exc).__name__,
            )
            await task_records.safe(
                "failed_manifest",
                task_records.mark_failed(deps, slug, "manifest_unavailable"),
            )
            await _enqueue_failure(deps, chat_id, slug, _MANIFEST_REPLY)
            return
        manifest_state = _manifest_state_summary(manifest)
        if manifest_state is not None:
            await task_records.safe(
                "state",
                task_records.record_task_state(deps, slug, manifest_state),
            )
        if not manifest.ok:
            # A session that produced every requested, validated deliverable
            # is complete even when the session ended on its context window —
            # or when a resumed continuation reused an inherited, already
            # delivered deliverable unchanged (its seed_updated check is then
            # expected to fail; incident 2026-12-22 task-5fb700cedfd4dbd4).
            inherited_exemptions = _inherited_seed_exemptions(manifest, inherited_artifacts)
            validated = _deliverables_validated(manifest, ignore=inherited_exemptions)
            recoverable = _context_exhausted(manifest) or (
                bool(inherited_exemptions) and _session_clean(manifest)
            )
            if validated and recoverable:
                notes: list[str] = []
                if inherited_exemptions:
                    reused = sorted(
                        name[len(_SEED_UPDATED_PREFIX) :] for name in inherited_exemptions
                    )
                    log.info(
                        "agent_task.validated_with_inherited_deliverables",
                        task_slug=slug,
                        reused=len(reused),
                    )
                    notes.append(
                        "আগের দফায় তৈরি ও পাঠানো ফাইল অপরিবর্তিত রাখা হয়েছে ("
                        + ", ".join(reused)
                        + "); বাকি চাহিদামতো ফাইলগুলো এই দফায় তৈরি ও যাচাই হয়েছে।"
                    )
                if _context_exhausted(manifest):
                    log.info(
                        "agent_task.validated_despite_context_reset",
                        task_slug=slug,
                    )
                    notes.append(
                        "সেশনের একেবারে শেষে কর্মীর কনটেক্সট সীমা পূর্ণ হয়েছে; "
                        "চাহিদামতো প্রতিটি ফাইল তৈরি হয়ে যাচাই হয়েছে।"
                    )
                # Fall through to the normal success path with explicit notes;
                # the cumulative deliverables themselves are validated.
                note_text = "\n".join(f"({note})" for note in notes)
                manifest = manifest.model_copy(
                    update={
                        "ok": True,
                        "summary": f"{manifest.summary.strip()}\n\n{note_text}".strip(),
                    }
                )
            else:
                questions = _awaiting_input_questions(manifest)
                if questions:
                    # The worker completed cleanly and asked the owner
                    # questions instead of producing deliverables: deliver
                    # those questions, persist durable pending state, and let
                    # the owner's next natural answer resume the task. The
                    # task record honestly reflects "awaiting_input" — this
                    # is not a success and not a failure.
                    await task_records.safe(
                        "awaiting_input",
                        task_records.mark_awaiting_input(deps, slug, questions),
                    )
                    clarify_text = _safe_delivery_text(
                        manifest.summary.strip() or _format_clarify_reply(questions),
                        _format_clarify_reply(questions),
                    )
                    await _enqueue_payloads(
                        deps,
                        chat_id,
                        [({"text": clarify_text}, f"agent-task:{slug}:clarify")],
                    )
                    await clarifications.save_pending(deps, chat_id, goal, questions)
                    log.info(
                        "agent_task.awaiting_input",
                        task_slug=slug,
                        questions=len(questions),
                    )
                    return
                partial_artifacts = _partial_delivery_artifacts(
                    _new_artifacts_only(manifest.artifacts, inherited_artifacts),
                    user_text,
                    declared_partial=manifest.partial or manifest.status == "partial",
                )
                if partial_artifacts:
                    partial_completion = _completion_record(
                        manifest,
                        delivered=[artifact.path.name for artifact in partial_artifacts],
                        inherited_artifacts=inherited_artifacts,
                        partial=True,
                    )
                    await task_records.safe(
                        "partial",
                        task_records.mark_partial(
                            deps,
                            slug,
                            partial_artifacts,
                            "Hermes returned a non-complete manifest with verified artifacts",
                            completion=partial_completion,
                        ),
                    )
                    await _enqueue_partial(deps, chat_id, slug, partial_artifacts)
                    log.info(
                        "agent_task.partial_delivered",
                        task_slug=slug,
                        artifacts=len(partial_artifacts),
                    )
                    await _maybe_autocontinue(
                        deps,
                        chat_id,
                        slug,
                        config,
                        manifest,
                    )
                    return
                log.warning("agent_task.manifest_not_ok", task_slug=slug)
                await task_records.safe(
                    "failed_manifest",
                    task_records.mark_failed(deps, slug, "manifest_not_ok"),
                )
                await _enqueue_failure(
                    deps, chat_id, slug, _detailed_failure_reply("manifest_not_ok")
                )
                return

        summary = _safe_delivery_text(
            manifest.summary.strip() or "কাজটি সম্পন্ন হয়েছে।",
            "কাজটি সম্পন্ন হয়েছে।",
        )
        # Optional autonomous website publishing is strictly non-gating: when
        # disabled it performs no site reads/network and leaves behavior intact.
        try:
            published = await website_publishing.publish_task_site(
                task_dir=config.results_dir / slug,
                artifacts=manifest.artifacts,
                task_slug=slug,
            )
        except Exception as exc:
            log.warning(
                "agent_task.beacon_publish_failed",
                task_slug=slug,
                **beacon_safe_log_fields(exc),
            )
            published = None
        if published is not None:
            summary = f"{summary}\n\nলাইভ ওয়েবসাইট: {published.url}"
        entries: list[tuple[dict[str, Any], str]] = [
            ({"text": summary}, f"agent-task:{slug}:summary")
        ]
        delivery_artifacts = _telegram_delivery_artifacts(
            _new_artifacts_only(manifest.artifacts, inherited_artifacts),
            user_text,
        )
        for index, artifact in enumerate(delivery_artifacts):
            caption = f"আপনার তৈরি ফাইল: {artifact.path.name[:120]}"
            entries.append(
                (
                    {"type": "document", "path": str(artifact.path), "caption": caption},
                    f"agent-task:{slug}:artifact:{index}",
                )
            )
        await _enqueue_payloads(deps, chat_id, entries)
        completion = _completion_record(
            manifest,
            delivered=[artifact.path.name for artifact in delivery_artifacts],
            inherited_artifacts=inherited_artifacts,
        )
        await task_records.safe(
            "succeeded",
            task_records.mark_succeeded(
                deps, slug, summary, delivery_artifacts, completion=completion
            ),
        )
        # Archival is deliberately non-gating: the accepted local files and
        # durable Telegram outbox remain authoritative if optional R2 fails.
        try:
            await persist_task_artifacts(
                config.results_dir / slug,
                config=config_from_settings(deps.settings),
            )
        except CloudArtifactError as exc:
            log.warning(
                "agent_task.r2_archive_failed",
                task_slug=slug,
                **safe_log_fields(exc),
            )
        except Exception as exc:
            log.warning(
                "agent_task.r2_archive_failed",
                task_slug=slug,
                error_code="unexpected_error",
                error_type=type(exc).__name__,
            )
        log.info(
            "agent_task.completed",
            task_slug=slug,
            artifacts=len(delivery_artifacts),
            internal_files_excluded=max(0, len(manifest.artifacts) - len(delivery_artifacts)),
        )
        # Candidate skill capture (Master Plan B.4): immutable candidate pack
        # under <results_dir>/skill-candidates/ — never synced to workers;
        # promotion is an owner-reviewed copy into skills_repo/. Non-gating.
        if getattr(deps.settings, "sahayak_skill_capture_enabled", False):
            try:
                await asyncio.to_thread(
                    skill_capture.capture_completed_task,
                    config.results_dir,
                    task_slug=slug,
                    goal=goal,
                    summary=summary,
                    artifact_names=[item.path.name for item in manifest.artifacts],
                    toolsets=((str(config.skills_dir.name),) if config.skills_dir else ()),
                )
            except Exception as exc:
                log.warning(
                    "agent_task.skill_capture_failed",
                    task_slug=slug,
                    **safe_log_fields(exc),
                )
    except AgentTaskTimeout:
        log.warning("agent_task.timeout", task_slug=slug)
        await task_records.safe(
            "timeout",
            task_records.mark_failed(deps, slug, "timeout"),
        )
        await _enqueue_failure(deps, chat_id, slug, _TIMEOUT_REPLY)
    except asyncio.CancelledError:
        await task_records.safe(
            "cancelled",
            task_records.mark_cancelled(deps, slug),
        )
        raise
    except AgentTaskError as exc:
        if isinstance(exc, ProviderSelectionRejected):
            log.warning("agent_task.provider_selection_rejected", task_slug=slug)
            await task_records.safe(
                "provider_selection_rejected",
                task_records.mark_failed(deps, slug, "provider_selection_rejected"),
            )
            await _enqueue_failure(
                deps,
                chat_id,
                slug,
                _detailed_failure_reply("provider_selection_rejected"),
            )
            return
        # Subprocess stdout/stderr may contain sensitive material and is never logged.
        log.warning("agent_task.failed", task_slug=slug, error=type(exc).__name__)
        await task_records.safe(
            "failed",
            task_records.mark_failed(deps, slug, f"agent_task_error:{type(exc).__name__}"),
        )
        await _enqueue_failure(deps, chat_id, slug, _detailed_failure_reply("agent_task_error"))


async def _send_progress_updates(
    deps: Deps, chat_id: str, slug: str, timeout_seconds: float
) -> None:
    """One bounded 'still running' notice per attempt — no timer spam.

    Incident 2026-12-22: the old timer sent a message every 60 s (8-11
    messages per task) that reported only elapsed seconds. Notifications are
    now stage-based: the launcher announces completed/remaining stages when a
    continuation starts, and while a single attempt runs the owner receives at
    most ONE informative notice after
    ``SAHAYAK_TASK_LONG_RUNNING_NOTICE_SECONDS`` (default 900 s; 0 disables).
    Durable task-status tracking (/taskstatus, progress entries) is unchanged.
    """

    raw = os.environ.get("SAHAYAK_TASK_LONG_RUNNING_NOTICE_SECONDS", "900").strip()
    try:
        notice_after = float(raw)
    except ValueError:
        notice_after = 900.0
    timeout = max(0.0, float(timeout_seconds or 0.0))
    if notice_after <= 0 or timeout <= notice_after:
        return
    elapsed = 0.0
    step = 30.0
    while elapsed < notice_after:
        chunk = min(step, notice_after - elapsed)
        await asyncio.sleep(chunk)
        elapsed += chunk
    if slug in _PAUSED_TASKS:
        # A suspended runner is not making progress; no notice, no spam.
        return
    minutes = max(1, round(notice_after / 60.0))
    text = (
        f"কাজটি এখনো চলছে ({minutes} মিনিট)। মাঝপথের অগ্রগতি সংরক্ষিত হচ্ছে; "
        "পরের ধাপে পৌঁছালে বা কাজ শেষ হলে জানাব।"
    )
    await _enqueue_payloads(
        deps,
        chat_id,
        [({"text": text}, f"agent-task:{slug}:progress:long")],
    )
    await task_records.safe(
        "progress",
        task_records.append_progress(deps, slug, text),
    )


_RUNNER_ENV_EXACT_BLOCKLIST = frozenset(
    {
        "SAHAYAK_BRIDGE_TOKEN",
        "MASTER_ENCRYPTION_KEY",
        "JWT_SECRET",
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
    }
)
_RUNNER_ENV_PREFIX_BLOCKLIST = (
    "TOKEN_HARBOR_",
    "LLM_CLOUD_",
    "OPENAI_",
    "GEMINI_",
    "OPENROUTER_",
    "ANTHROPIC_",
    "SAHAYAK_R2_",
)
_RUNNER_ENV_SUFFIX_BLOCKLIST = (
    "_API_KEY",
    "_SECRET",
    "_SECRET_KEY",
    "_TOKEN",
    "_PASSWORD",
    "_PASSWD",
)


def _runner_environment() -> dict[str, str]:
    """Host process env minus upstream/provider credentials.

    The Sahayak Lite process may hold ``LLM_CLOUD_API_KEY`` for normal chat, but
    the Hermes acceptance runner (and therefore the worker boundary) must only
    receive the scoped bridge token file path — never an upstream provider key.
    """
    clean: dict[str, str] = {}
    for name, value in os.environ.items():
        upper = name.upper()
        # The trusted local Sandbox runner uses the Railway CLI, which requires
        # project authentication. These tokens stay in the main container; they
        # are stripped from the Railway CLI Sandbox bootstrap env by
        # core.hermes_runtime.railway_sandbox.sanitized_cli_env and never enter
        # the worker container.
        if upper in {"RAILWAY_TOKEN", "RAILWAY_API_TOKEN"}:
            clean[name] = value
            continue
        if upper in _RUNNER_ENV_EXACT_BLOCKLIST:
            continue
        if upper.startswith(_RUNNER_ENV_PREFIX_BLOCKLIST):
            continue
        if upper.endswith(_RUNNER_ENV_SUFFIX_BLOCKLIST):
            continue
        clean[name] = value
    return clean


async def _communicate_with_pause(
    # Wall-clock budget for the runner wait, not an awaitable timeout (ASYNC109).
    process: asyncio.subprocess.Process,
    slug: str,
    timeout: float,  # noqa: ASYNC109
) -> None:
    """Wait for the runner, extending the deadline by time spent paused."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    communicate = asyncio.create_task(process.communicate())
    paused_since: float | None = None
    try:
        while True:
            now = loop.time()
            paused = slug in _PAUSED_TASKS
            if paused:
                paused_since = now if paused_since is None else paused_since
                await asyncio.sleep(0.2)
                continue
            if paused_since is not None:
                deadline += now - paused_since
                paused_since = None
            remaining = deadline - now
            if remaining <= 0:
                raise TimeoutError
            done, _ = await asyncio.wait({communicate}, timeout=min(0.5, max(0.05, remaining)))
            if communicate in done:
                communicate.result()
                return
    finally:
        if not communicate.done():
            communicate.cancel()
            with suppress(asyncio.CancelledError):
                await communicate


def time_budget_note(timeout_seconds: float) -> str:
    """The concrete wall-clock line appended to every task prompt."""

    return (
        f"\nConcrete time budget for THIS session: about {int(timeout_seconds)} seconds "
        "of wall-clock in total. Plan backwards from it: finish data collection by roughly 40% "
        "of that time, and reserve the remaining 60% for writing, running and verifying the "
        "deliverable files. When in doubt, stop researching and start writing."
    )


async def _run_subprocess(
    config: AgentTaskConfig,
    slug: str,
    user_text: str,
    *,
    chat_id: str = "",
    seed_dir: Path | None = None,
    selection_id: str | None = None,
    provider_snapshot: dict[str, Any] | None = None,
) -> None:
    """Invoke the platform Python launcher with bounded runtime and no inherited input."""

    if not config.enabled:
        raise AgentTaskError("agent task configuration is unavailable")
    assert config.runner is not None  # narrowed by config.enabled
    task_prompt = user_text if TASK_RUNTIME_GUARD in user_text else user_text + TASK_RUNTIME_GUARD
    # Workers cannot know their own wall-clock; give them the concrete number so
    # "stop collecting at half of your runtime" is actionable instead of vague.
    task_prompt += time_budget_note(config.timeout_seconds)
    args = [
        str(config.runner),
        "--custom-prompt",
        task_prompt,
        "--task-slug",
        slug,
        "--results-dir",
        str(config.results_dir),
        "--token-file",
        str(config.token_file),
        "--model",
        TASK_MODEL,
        "--timeout",
        str(int(config.timeout_seconds)),
    ]
    if config.ledger is not None:
        args.extend(("--ledger", str(config.ledger)))
    # Always pass the resolved endpoint: the Sandbox runner refuses to invent a
    # bridge URL, and omitting it when it matches the default made every live
    # task fail its preflight ("private bridge URL is invalid").
    args.extend(("--network", config.network, "--bridge-url", config.bridge_url))
    if config.research_proxy:
        args.extend(("--research-proxy", config.research_proxy))
    if config.skills_dir is not None:
        args.extend(("--skills-dir", str(config.skills_dir)))
    if seed_dir is not None:
        args.extend(("--seed-dir", str(seed_dir)))
    control_path = _sandbox_control_path(config, slug)
    control_path.parent.mkdir(parents=True, exist_ok=True)
    control_path.unlink(missing_ok=True)
    runner_env = _runner_environment()
    if selection_id is not None:
        if provider_snapshot is None or provider_snapshot.get("selection_id") != selection_id:
            raise ProviderSelectionRejected("provider selection snapshot is unavailable")
        runner_env["SAHAYAK_TASK_SELECTION_ID"] = selection_id
        runner_env["SAHAYAK_TASK_PROVIDER_VERSION"] = str(provider_snapshot["version"])
        runner_env["SAHAYAK_TASK_PROVIDER_CONFIG_HASH"] = str(provider_snapshot["config_hash"])
    runner_env["SAHAYAK_TASK_CONTROL_FILE"] = str(control_path)
    options: dict[str, Any] = {
        "cwd": str(config.runner.parent),
        "env": runner_env,
        "stdin": subprocess.DEVNULL,
        "stdout": asyncio.subprocess.PIPE,
        "stderr": asyncio.subprocess.PIPE,
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    launcher = "py" if os.name == "nt" else sys.executable
    process = await asyncio.create_subprocess_exec(launcher, *args, **options)
    _RUNNING_PROCESSES[slug] = process
    try:
        # Output is intentionally discarded, not logged: the runner owns its own
        # diagnostics and could otherwise expose sensitive provider responses.
        # Allow the runner to finish bounded archive extraction / cleanup after
        # the worker's own deadline; keep the grace proportional for tiny task
        # timeouts (and tests).
        cleanup_grace = min(180.0, config.timeout_seconds * 0.25)
        await _communicate_with_pause(process, slug, config.timeout_seconds + cleanup_grace)
    except TimeoutError as exc:
        await _kill_process_tree(process)
        raise AgentTaskTimeout("acceptance runner timed out") from exc
    except asyncio.CancelledError:
        await _kill_process_tree(process)
        raise
    except Exception:
        await _kill_process_tree(process)
        raise
    finally:
        _RUNNING_PROCESSES.pop(slug, None)
        _PAUSED_TASKS.discard(slug)
        _PAUSED_PIDS.pop(slug, None)
        control_path.unlink(missing_ok=True)
    if process.returncode != 0:
        # A failed Hermes session may still leave a verified manifest and
        # artifacts (partial research, a report plus a failed helper script).
        # Let the caller decide between honest partial delivery and failure;
        # only a genuinely missing manifest becomes a hard runner failure.
        manifest_path = config.results_dir / slug / "manifest.json"
        if not manifest_path.is_file():
            raise AgentTaskError(f"acceptance runner exited with status {process.returncode}")
        log.warning(
            "agent_task.runner_nonzero_with_manifest",
            task_slug=slug,
            returncode=process.returncode,
        )


async def _kill_process_tree(
    process: asyncio.subprocess.Process, *, graceful_seconds: float = 15.0
) -> None:
    """Terminate the runner tree, allowing Sandbox/token cleanup before SIGKILL."""

    if process.returncode is not None:
        return
    try:
        if os.name == "nt":
            killer = await asyncio.create_subprocess_exec(
                "taskkill",
                "/F",
                "/T",
                "/PID",
                str(process.pid),
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            await asyncio.wait_for(killer.wait(), timeout=10.0)
        else:
            killpg = getattr(os, "killpg", None)
            sigterm = getattr(signal, "SIGTERM", None)
            sigcont = getattr(signal, "SIGCONT", None)
            try:
                if killpg is not None and sigcont is not None:
                    # A stopped process may not act on SIGTERM until continued.
                    killpg(process.pid, sigcont)
                if killpg is not None and sigterm is not None:
                    killpg(process.pid, sigterm)
                else:
                    process.terminate()
            except OSError:
                process.terminate()
            try:
                await asyncio.wait_for(process.wait(), timeout=graceful_seconds)
                return
            except TimeoutError:
                pass
            sigkill = getattr(signal, "SIGKILL", None)
            try:
                if killpg is not None and sigkill is not None:
                    killpg(process.pid, sigkill)
                else:
                    process.kill()
            except OSError:
                process.kill()
    except Exception as exc:
        log.warning("agent_task.tree_kill_failed", error=type(exc).__name__)
        process.kill()
    try:
        await asyncio.wait_for(process.wait(), timeout=10.0)
    except TimeoutError:
        process.kill()
        await process.wait()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while chunk := handle.read(65536):
            digest.update(chunk)
    return digest.hexdigest()


def _read_manifest(path: Path) -> RunnerManifest:
    """Read and verify a manifest off the event loop (never the token file)."""

    manifest = RunnerManifest.model_validate(json.loads(path.read_text(encoding="utf-8")))
    for artifact in manifest.artifacts:
        try:
            resolved = artifact.path.resolve(strict=True)
        except OSError as exc:
            raise ValueError("manifest artifact is unavailable") from exc
        if not resolved.is_file():
            raise ValueError("manifest artifact is not a regular file")
        if resolved.stat().st_size != artifact.size:
            raise ValueError("manifest artifact size does not match")
        if _sha256_file(resolved) != artifact.sha256:
            raise ValueError("manifest artifact sha256 does not match")
    return manifest


async def _enqueue_partial(
    deps: Deps, chat_id: str, slug: str, artifacts: list[ManifestArtifact]
) -> None:
    """Deliver a verified partial result without ever calling it complete."""
    lines = [_PARTIAL_REPLY, "", "সংরক্ষিত অংশ:"]
    lines.extend(f"- {artifact.path.name[:120]} ({artifact.size} bytes)" for artifact in artifacts)
    entries: list[tuple[dict[str, Any], str]] = [
        ({"text": "\n".join(lines)}, f"agent-task:{slug}:partial:summary")
    ]
    for index, artifact in enumerate(artifacts):
        entries.append(
            (
                {
                    "type": "document",
                    "path": str(artifact.path),
                    "caption": f"অসম্পূর্ণ কাজের যাচাইকৃত ফাইল: {artifact.path.name[:120]}",
                },
                f"agent-task:{slug}:partial:artifact:{index}",
            )
        )
    await _enqueue_payloads(deps, chat_id, entries)


async def _enqueue_failure(deps: Deps, chat_id: str, slug: str, text: str) -> None:
    try:
        await _enqueue_payloads(
            deps,
            chat_id,
            [({"text": text}, f"agent-task:{slug}:failure")],
        )
    except Exception as exc:
        log.error("agent_task.failure_notice_failed", task_slug=slug, error=type(exc).__name__)


async def _enqueue_payloads(
    deps: Deps,
    chat_id: str,
    entries: list[tuple[dict[str, Any], str]],
) -> None:
    """Commit durable outbox rows before asking the normal dispatcher to send them."""

    async with deps.session_factory() as session:
        for payload, dedupe_key in entries:
            session.add(
                Outbox(
                    channel="telegram",
                    chat_id=chat_id,
                    payload=payload,
                    dedupe_key=dedupe_key,
                )
            )
        await session.commit()
    await deps.queue.enqueue("dispatch_outbox")
