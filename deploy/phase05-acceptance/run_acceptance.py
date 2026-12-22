#!/usr/bin/env python3
"""Acceptance runner for the 7 owner-listed Hermes worker capabilities.

For each acceptance task this runner:
  1. launches a disposable container from the extended worker image
     (hermes-worker:zk4417-acceptance): non-root uid 10001, HERMES_HOME on a
     tmpfs (mode=0755,uid=10001,gid=10001), default docker bridge network with
     host.docker.internal mapped;
  2. runs ONE `hermes chat` session per task with:
       --provider sahayak-bridge
       --base-url http://host.docker.internal:8791/v1
     stdin=DEVNULL and a wall-clock timeout. The container starts WITHOUT any
     token env; after start the proven step runs
     `docker exec -e X_SCOPED_TOKEN <c> /bin/sh -c 'hermes auth add ...'` with
     the value supplied only through the docker CLI subprocess environment
     (never argv, never printed, redacted in artifacts) and SAHAYAK_BRIDGE_TOKEN
     absent so the credential pool gets exactly one manual api_key row;
  3. copies produced artifacts out of the container sandbox (/workspace, on the
     container layer so `docker cp` can read it) into a per-task results
     subfolder, plus evidence captured from the tmpfs HERMES_HOME via
     `docker exec tar` (for native skills / cron jobs);
  4. writes a per-task manifest.json listing every file with path, size and
     sha256, plus validation checks and the bridge-ledger request delta;
  5. always removes the container (`docker rm -f`) — even on failure/timeout.

Offline mode:
  --dry-run    no docker, no model, no credential needed. Generates placeholder
               artifacts (structurally valid PDF/XLSX, HTML/CSS/JS, etc.) and
               runs the SAME collection + validation + manifest pipeline so the
               plumbing is deterministically testable.
  --build-image  build the extended worker image from this directory.

Live mode (ledgered inference — needs an explicit authorization/bridge):
  python run_acceptance.py --model sahayak-qwen37-flash
  python run_acceptance.py --model sahayak-qwen37-flash --tasks 1,3,5 --timeout 300

Generic single-task mode for the Telegram runtime:
  python run_acceptance.py --custom-prompt "<text>" --task-slug <slug> \
      --results-dir <dir> --token-file <file> --model sahayak-qwen37-flash [--timeout 600]
  -> <results-dir>/<slug>/manifest.json with top-level ok/summary/artifacts/spend;
     exit 0 iff ok.
"""

from __future__ import annotations

import argparse
import hashlib
import html
import io
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import zipfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any

# --------------------------------------------------------------------------------------
# Constants
# --------------------------------------------------------------------------------------

SCRIPT_DIR = Path(__file__).resolve().parent
PROJECTS_DIR = SCRIPT_DIR.parents[1]

DEFAULT_CONTEXT_DIR = SCRIPT_DIR
DEFAULT_IMAGE = "hermes-worker:zk4417-browser"
BASE_IMAGE = "hermes-worker:zk4417"
DEFAULT_BRIDGE_URL = "http://host.docker.internal:8791/v1"
DEFAULT_NETWORK = "bridge"
INTERNAL_NETWORK = "sahayak-hermes-internal"
INTERNAL_BRIDGE_URL = "http://172.30.0.2:8791/v1"
INTERNAL_RESEARCH_PROXY = "http://172.30.0.3:3128"
DEFAULT_MODEL = ""
DEFAULT_TOKEN_FILE = SCRIPT_DIR.parent / "sprint" / "bridge_token_v7.txt"
DEFAULT_LEDGER = Path("/workspace/ledger.json")
DEFAULT_RESULTS_ROOT = SCRIPT_DIR / "results"

DEFAULT_TIMEOUT = 420
# A real document task can need dependency probing, generation, repair and
# verification. At 12 turns Hermes' extra summary call is forced to exit 1 even
# when the artifact validates; 20 keeps complex document work bounded while
# leaving headroom for one summary after generation and verification.
# Research workloads (browse N sources, extract, cross-check, then write
# deliverables) legitimately need dozens of tool calls: the limit is now
# owner-configurable via SAHAYAK_WORKER_MAX_TURNS (bounded 16..240) with a
# research-capable default.
DEFAULT_MAX_TURNS = 20  # kept for callers constructing Config() directly


def worker_max_turns() -> int:
    """Tool-call budget for one worker session (env-configurable, bounded)."""
    raw = os.environ.get("SAHAYAK_WORKER_MAX_TURNS", "80").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"SAHAYAK_WORKER_MAX_TURNS must be an integer: {raw!r}") from exc
    if not 16 <= value <= 240:
        raise ValueError("SAHAYAK_WORKER_MAX_TURNS must be 16..240")
    return value


DEFAULT_REASONING = "none"
DEFAULT_TOOLSETS = "file,terminal,skills"
BROWSER_TOOLSETS = "file,terminal,skills,browser"
DEFAULT_CRON_TOOLSETS = "file,terminal,skills,cronjob"

HERMES_HOME = "/opt/data"
ARTIFACT_ROOT = "/workspace"
READY_MARKER = "/opt/data/.acceptance-ready"
TMPFS_OPTION = f"{HERMES_HOME}:rw,mode=0755,uid=10001,gid=10001"
CONTAINER_USER = "10001:10001"
KEEPALIVE_CMD = (
    "sh /opt/hermes-worker-entrypoint.sh --version >/dev/null 2>&1 || true; "
    f"touch {READY_MARKER}; exec sleep infinity"
)

STARTUP_TIMEOUT = 30.0
DOCKER_CMD_TIMEOUT = 60
COPY_TIMEOUT = 120
BUILD_TIMEOUT = 600

SESSION_DIR_NAME = "_sessions"
EVIDENCE_DIR_NAME = "evidence"
MANIFEST_NAME = "manifest.json"
SUMMARY_NAME = "summary.json"

# Internal worker working-memory directory (2026-12-22 context architecture):
# `/workspace/state/` holds requirements, progress checkpoints, source
# summaries and the deterministic workbook spec. It is preserved across
# attempts via the seed dir and NEVER listed as an artifact or delivered.
STATE_DIR_NAME = "state"
STATE_PROGRESS_NAME = "progress.json"
STATE_SOURCES_NAME = "sources.jsonl"
STATE_REQUIREMENTS_NAME = "requirements.json"
STATE_WORKBOOK_SPEC_NAME = "workbook_spec.json"
STATE_WORKBOOK_RESULT_NAME = "workbook_result.json"
STATE_COVERAGE_NAME = "coverage.json"
STATE_FAILED_SOURCES_NAME = "failed_sources.jsonl"
WORKBOOK_GENERATOR = "/opt/sahayak/sahayak_workbook.py"
WORKER_WORKBOOK_GENERATOR = "/workspace/state/sahayak_workbook.py"
WORKER_WORKBOOK_GENERATOR_DIR = "/workspace/state"
WORKBOOK_SHEETCALC = "/opt/sahayak/sahayak_sheetcalc.py"
WORKER_WORKBOOK_SHEETCALC = "/workspace/state/sahayak_sheetcalc.py"
WORKBOOK_RENDER_TIMEOUT = 120

STAGE_STATE_PROTOCOL = (
    "STAGE AND CONTEXT PROTOCOL (mandatory for multi-step work):\n"
    "- /workspace/state/ is Sahayak's internal working memory; it is preserved between "
    "attempts and NEVER sent to the owner.\n"
    "- If /workspace/state/requirements.json exists, read it first: it is the owner's "
    "complete, unchanged request (with any clarification answers). Never shorten or drop "
    "those requirements.\n"
    "- Work in bounded stages and keep /workspace/state/progress.json current. Schema: "
    '{"stages": [{"id": "research", "status": "done|in_progress|pending", '
    '"summary": "short description"}], "remaining": ["next concrete step"], '
    '"completed_outputs": ["filename"], "updated_at": "ISO-8601 time"}. Use stages '
    "requirements -> research -> synthesis -> artifacts, skipping stages the request "
    "does not need.\n"
    "- RESEARCH COVERAGE: write /workspace/state/coverage.json mapping every research "
    "requirement or deliverable the owner asked for: "
    '{"requirements": [{"id": "short id", "status": "covered|partial|unavailable", '
    '"evidence": ["url", ...]}]}. Update it as evidence arrives; finish only when each '
    "requirement is covered or honestly marked unavailable.\n"
    "- SOURCES: append ONE compact JSON object per line to /workspace/state/sources.jsonl "
    '(never a single wrapped object): {"url", "title", "summary" (<= 600 chars), '
    '"source_type": "official|primary|secondary|community", "verified": true|false, '
    '"evidence_quote" (<= 300 chars)}. Prefer primary/official sources first; verify '
    "important claims against the retrieved text and never invent suppliers, prices, "
    "demand figures or profitability data. URL-check sources before citing them; replace "
    "404/blocked links with reliable alternatives. Append failed URLs to "
    '/workspace/state/failed_sources.jsonl ({"url", "status"}) and do NOT retry them in '
    "this or later attempts.\n"
    "- FACTS vs ESTIMATES: label every figure in deliverables as verified (from a cited "
    "retrieved source), estimate (assumption), or unavailable — e.g. [Verified], "
    "[Estimate], [Unavailable] (or [নিশ্চিত]/[অনুমান]/[অনুপলব্ধ]). Never present an "
    "estimate as verified.\n"
    "- Checkpoint proactively, not at the end: after every batch of at most 3-4 sources "
    "(or about every 10 tool calls) update sources.jsonl, coverage.json and progress.json. "
    "If your context is getting long, checkpoint immediately before continuing.\n"
    "- Keep context small (input tokens are expensive): never paste, cat or re-read whole "
    "web pages, full reports or long tool outputs. Fetch/print at most the first ~2,000 "
    "characters you need, redirect long command output to a file and read only short line "
    "ranges (<= 100 lines), summarise into state files, and reuse those summaries.\n"
    "- If a new attempt starts from saved /workspace/state files, continue from the first "
    "unfinished stage; do NOT repeat completed research or re-fetch URLs already listed "
    "in sources.jsonl or failed_sources.jsonl.\n"
    "- Spreadsheet deliverables: store money, quantities and percentages as REAL NUMERIC "
    'values (numbers, not "$1,800" strings) and declare number formats; in '
    "workbook_spec.json use the sheet 'numeric' map (range -> currency|percent|quantity|"
    "number) for textual amounts and a top-level 'verification' list "
    '[{"sheet", "cell", "expected", "tolerance"}] with the expected totals/percentages/'
    "profit/ROI so the generator's independent calculation engine proves the formulas. "
    "Editable inputs must be referenced by the dependent formulas. Record data in "
    "/workspace/state/workbook_spec.json and render with: python3 "
    "/workspace/state/sahayak_workbook.py /workspace/state/workbook_spec.json . Use "
    "direct openpyxl code only when the request needs features the generator cannot "
    "express, and then still verify calculations.\n"
    "- PDF documents: keep correct Bengali rendering (fpdf2 set_text_shaping(True)) and "
    "also add an invisible unshaped text layer (same text drawn with set_text_shaping("
    "False) in the background colour) so Bengali text stays searchable/copyable; verify "
    "pagination (no near-empty pages) and reopen the file before finishing.\n"
)

BRIDGE_TOKEN_ENV = "SAHAYAK_BRIDGE_TOKEN"
AUTH_TOKEN_ENV = "X_SCOPED_TOKEN"
AUTH_LABEL = "sahayak-bridge-scoped"
SECRET_PLACEHOLDER = "<SAHAYAK_BRIDGE_TOKEN_REDACTED>"

# --------------------------------------------------------------------------------------
# Process runner (injectable for deterministic tests)
# --------------------------------------------------------------------------------------

ProcessRunner = Callable[..., subprocess.CompletedProcess[Any]]


def run_process(
    argv: Sequence[str],
    *,
    timeout: float | None = None,
    env: dict[str, str] | None = None,
    binary: bool = False,
) -> subprocess.CompletedProcess[Any]:
    """Run one subprocess with stdin closed (DEVNULL) and captured output."""
    if binary:
        return subprocess.run(
            list(argv),
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=timeout,
            env=env,
        )
    return subprocess.run(
        list(argv),
        stdin=subprocess.DEVNULL,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        env=env,
    )


def _as_text(value: Any) -> str:
    if value is None:
        return ""
    if isinstance(value, bytes):
        return value.decode("utf-8", errors="replace")
    return str(value)


def _as_bytes(value: Any) -> bytes:
    if value is None:
        return b""
    if isinstance(value, bytes):
        return value
    return str(value).encode("utf-8", errors="replace")


def _host_path(path: Path) -> str:
    """Docker Desktop on Windows accepts forward-slash absolute host paths."""
    s = str(path.resolve())
    if os.name == "nt":
        s = s.replace("\\", "/")
    return s


# --------------------------------------------------------------------------------------
# Tasks: the 7 owner-listed acceptance capabilities, prompts in Bengali
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class AcceptanceTask:
    number: int
    key: str
    title: str
    prompt: str
    toolsets: str = DEFAULT_TOOLSETS
    evidence_paths: tuple[str, ...] = ()
    folder_name: str = ""
    is_custom: bool = False

    @property
    def folder(self) -> str:
        return self.folder_name or f"task_{self.number:02d}_{self.key}"


PROMPT_1 = """আমার জন্য একটি সহজ, কার্যকরী পোর্টফোলিও ওয়েবসাইট বানাও। বর্তমান ডিরেক্টরি /workspace-এ ঠিক এই তিনটি ফাইল তৈরি করো: index.html, style.css, script.js।

- index.html: একটি self-contained পৃষ্ঠা যাতে থাকবে: হেডারে "Sahayak Portfolio" শিরোনাম ও নেভিগেশন লিঙ্ক (About, Projects, Contact); About সেকশনে ২টি বাক্য; Projects সেকশনে কমপক্ষে ৩টি কার্ড, প্রতিটিতে data-category অ্যাট্রিবিউট (যেমন web বা ai); Contact সেকশনে একটি যোগাযোগের ইমেইল বা ছোট ফর্ম। ফাইলটিতে style.css ও script.js অবশ্যই যুক্ত করবে (<link rel="stylesheet" href="style.css"> এবং <script src="script.js"></script>)।
- style.css: পরিষ্কার রঙ, কার্ডের layout, spacing এবং মোবাইলে ঠিকভাবে দেখানোর জন্য responsive নিয়ম (media query) থাকবে।
- script.js: পেজে একটি কার্যকরী ইন্টারঅ্যাকশন থাকবে — যেমন "All"/"Web"/"AI" ফিল্টার বাটন ক্লিক করলে সেই category-র প্রজেক্ট কার্ডগুলো দেখানো/লুকানো, অথবা theme toggle। পেজ লোডে কোনো JavaScript error হওয়া যাবে না।

কোনো external library/CDN বা বাইরের ছবি ব্যবহার করবে না। কাজ শেষে /workspace-এ তিনটি ফাইল আছে কিনা যাচাই করো এবং সংক্ষেপে কী তৈরি করলে বলো।"""

PROMPT_2 = """একটি ছোট গবেষণা করো: "বাংলাদেশে বিদ্যুৎ সুবিধা প্রাপ্তির (access to electricity) অগ্রগতি" — ২০০০ সাল থেকে এখন পর্যন্ত প্রধান প্রবণতা কী। ইন্টারনেট থেকে বাস্তব বাহ্যিক সোর্স ব্যবহার করে তথ্য সংগ্রহ করো; কোনো তথ্য বা URL বানিয়ে লিখবে না।

পদ্ধতি:
- curl/wget ইনস্টল নেই; python3 ও urllib.request (বা httpx) ব্যবহার করে পেজ/API ডাউনলোড করো। অনুরোধে একটি সাধারণ User-Agent হেডার দাও।
- কমপক্ষে ২টি ভিন্ন বাস্তব সোর্স দেখো। উদাহরণ: World Bank API https://api.worldbank.org/v2/country/BGD/indicator/EG.ELC.ACCS.ZS?format=json এবং https://en.wikipedia.org/wiki/Renewable_energy_in_Bangladesh (বা IRENA/World Bank-এর অন্য পেজ)।
- রিপোর্টে প্রতিটি গুরুত্বপূর্ণ তথ্যের পাশে তার সোর্স URL উল্লেখ করো; অন্তত একটি নির্দিষ্ট সংখ্যা ও সাল উল্লেখ করো।

ফলাফল বাংলায় ২৫০–৪০০ শব্দের একটি Markdown রিপোর্ট হিসেবে ঠিক /workspace/research_report.md ফাইলে সংরক্ষণ করো। রিপোর্টের শেষে "সোর্স" শিরোনামে দেখা সব URL-এর তালিকা দাও। শেষ উত্তরে সংক্ষেপে রিপোর্টের মূল কথা বলো।"""

PROMPT_3 = """একটি এক-পৃষ্ঠার PDF রিপোর্ট তৈরি করো এবং সেটি /workspace/report.pdf হিসেবে সংরক্ষণ করো। PDF তৈরিতে Python-এর fpdf2 লাইব্রেরি ব্যবহার করো (container-এ ইনস্টল আছে)।

রিপোর্টের বিষয়: "Monthly Expense Summary" (ইংরেজিতে লেখা হবে, কারণ fpdf2-এর ডিফল্ট ফন্ট বাংলা বর্ণমালা সমর্থন করে না)।
রিপোর্টে থাকবে:
- শিরোনাম "Monthly Expense Summary" এবং আজকের তারিখ (YYYY-MM-DD);
- একটি ছোট টেবিল: কমপক্ষে ৪টি খরচের সারি (যেমন Rent, Food, Transport, Internet) ও টাকার পরিমাণ;
- নিচে মোট খরচের একটি লাইন (যেমন "Total: ...")।
PDF অবশ্যই বৈধ হতে হবে (fpdf2 দিয়ে খুলতে/পড়তে পারবে, এক পৃষ্ঠা)। কাজ শেষে /workspace/report.pdf ফাইলটি আছে কিনা যাচাই করো এবং সংক্ষেপে বলো।"""

PROMPT_4 = """একটি Excel (.xlsx) স্প্রেডশিট তৈরি করো এবং /workspace/budget.xlsx হিসেবে সংরক্ষণ করো। Python-এর openpyxl লাইব্রেরি ব্যবহার করো (container-এ ইনস্টল আছে)।

স্প্রেডশিটে:
- শীটের নাম "Budget";
- প্রথম সারিতে হেডার: Category, Amount (BDT), Notes (হেডার বোল্ড করো);
- কমপক্ষে ৫টি খরচের সারি (যেমন Rent, Food, Transport, Utilities, Internet), প্রতিটিতে সংখ্যা ও একটি সংক্ষিপ্ত নোট;
- শেষ সারিতে "Total" এবং মোটের জন্য সঠিক Excel formula (যেমন =SUM(B2:B6));
- কলামের প্রস্থ এমনভাবে দাও যেন লেখা পড়া যায়।

ফাইলটি অবশ্যই বৈধ .xlsx হতে হবে এবং openpyxl দিয়ে আবার খোলা গেলে উপরের মানগুলো দেখা যাবে। কাজ শেষে যাচাই করো এবং সংক্ষেপে বলো।"""

PROMPT_5 = """একটি ছোট Python কমান্ড-লাইন টুল বানাও এবং তার জন্য pytest টেস্ট লিখে container-এর ভেতরেই চালাও। পুরো প্রজেক্টটি /workspace/expense_cli/ ফোল্ডারে রাখো।

প্রজেক্টে থাকবে:
1) expense_cli.py — argparse দিয়ে একটি CLI:
   - `add --description <টেক্সট> --amount <সংখ্যা>`: খরচ যোগ করে JSON ফাইলে সংরক্ষণ করে (ডিফল্ট ফাইল বর্তমান ডিরেক্টরিতে expenses.json; চাইলে --file দিয়ে বদলানো যাবে);
   - `list`: সব খরচ ও প্রতিটির সারি দেখায়;
   - `total`: মোট খরচের সংখ্যা প্রিন্ট করে।
   ফাংশনগুলো যেন টেস্ট থেকে সরাসরি import করে ব্যবহার করা যায়।
2) test_expense_cli.py — pytest দিয়ে কমপক্ষে ৩টি টেস্ট: (ক) খরচ যোগ ও সংরক্ষণ, (খ) list/total সঠিক মোট দেখায়, (গ) খালি তালিকায় total 0 দেখায়। টেস্টে tmp_path ব্যবহার করো যেন বাস্তব ফাইল নষ্ট না হয়।
3) README.md — সংক্ষিপ্ত ব্যবহারবিধি।

তারপর /workspace/expense_cli ডিরেক্টরিতে `python3 -m pytest -q` চালাও এবং সব টেস্ট পাস করাও। pytest-এর আউটপুট /workspace/expense_cli/pytest_output.txt ফাইলে সংরক্ষণ করো (যেমন: `python3 -m pytest -q > pytest_output.txt 2>&1` অথবা tee দিয়ে)। pytest ইনস্টল আছে; নতুন কিছু ইনস্টল করার দরকার নেই। শেষ উত্তরে পাস হওয়া টেস্টের সংখ্যা জানাও।"""

PROMPT_6 = """তোমার নিজের skill ব্যবস্থা ব্যবহার করে একটি নতুন পুনরায়-ব্যবহারযোগ্য skill তৈরি করো এবং সেই skill একই সেশনে ব্যবহার করে দেখাও।

ধাপ ১: skill_manage টুল দিয়ে meeting-note-summarizer নামে একটি skill তৈরি করো (category দেবে না, যেন এটি skills root-এ থাকে)। skill_manage-কে এই আকারে কল করো:
{"operations":[{"action":"create","name":"meeting-note-summarizer","content":"<সম্পূর্ণ SKILL.md>"}]}

SKILL.md-এর শুরুতে এই YAML frontmatter থাকবে:
---
name: meeting-note-summarizer
description: Summarize meeting notes into Decision, Action and Owner bullets
---

Skill-এর মূল নিয়ম:
- যেকোনো মিটিং নোট ইনপুট পেলে তা থেকে ঠিক ৩টি bullet point বানাবে: সিদ্ধান্ত (Decision), কাজ (Action), এবং দায়িত্বপ্রাপ্ত ব্যক্তি (Owner);
- প্রতিটি bullet "- " দিয়ে শুরু হবে;
- উত্তরের শেষে ঠিক একটি আলাদা লাইনে থাকবে: SKILL-USED: meeting-note-summarizer

ধাপ ২: এই skill ব্যবহার করে নিচের মিটিং নোটটি সংক্ষেপ করো:
"Rina will prepare the monthly sales report by Friday. The team decided to launch the new pricing plan next month. Karim is responsible for updating the website content."

ধাপ ৩: সংক্ষিপ্ত ফলাফলটি /workspace/summary.md ফাইলে সংরক্ষণ করো (৩টি bullet + শেষের SKILL-USED লাইন)। শেষ উত্তরেও skill-এর নাম ও সংক্ষিপ্ত ফলাফলটি (৩টি bullet এবং শেষের SKILL-USED লাইনসহ) দাও।"""

PROMPT_7 = """তোমার scheduled task (cron) ব্যবস্থা ব্যবহার করে একটি কাজ তৈরি করো এবং সেটি এখনই চালিয়ে ফলাফল দেখাও।

ধাপ ১: /workspace/reminder.py নামে একটি ছোট Python স্ক্রিপ্ট লেখো যা:
- /workspace/reminder.log ফাইলে বর্তমান UTC সময়সহ একটি নতুন লাইন যোগ করে: "Reminder sent at <YYYY-MM-DD HH:MM:SS UTC>";
- stdout-এ "REMINDER_OK" প্রিন্ট করে।
একই স্ক্রিপ্টের একটি কপি /opt/data/scripts/reminder.py-তে রাখো (HERMES_HOME/scripts/)।

ধাপ ২: Hermes-এর cron ব্যবস্থা দিয়ে "daily-reminder" নামে একটি scheduled job তৈরি করো যা প্রতিদিন সকাল ৯টায় (cron: "0 9 * * *") উপরের স্ক্রিপ্ট চালাবে, কোনো LLM ব্যবহার করবে না (no-agent), এবং আউটপুট local-এ রাখবে:
`hermes cron create "0 9 * * *" --name daily-reminder --script reminder.py --no-agent --deliver local`
(অথবা cronjob_manage টুলে action=create ব্যবহার করো: name daily-reminder, schedule "0 9 * * *", script reminder.py, no_agent true, deliver local।)

ধাপ ৩: job-এর ID বের করে `hermes cron run <job_id>` চালাও যেন কাজটি এখনই একবার চলে। তারপর /workspace/reminder.log ফাইলটি পড়ে নিশ্চিত করো যে "Reminder sent at ..." লাইন যোগ হয়েছে। শেষ উত্তরে job ID এবং ফলাফল জানাও।"""


TASKS: tuple[AcceptanceTask, ...] = (
    AcceptanceTask(
        number=1,
        key="portfolio",
        title="Functional portfolio website (multi-file HTML/CSS/JS)",
        prompt=PROMPT_1,
    ),
    AcceptanceTask(
        number=2,
        key="research",
        title="Research report using real external sources",
        prompt=PROMPT_2,
    ),
    AcceptanceTask(
        number=3,
        key="pdf_report",
        title="Generate and deliver a PDF report",
        prompt=PROMPT_3,
    ),
    AcceptanceTask(
        number=4,
        key="excel_budget",
        title="Generate and deliver an Excel spreadsheet",
        prompt=PROMPT_4,
    ),
    AcceptanceTask(
        number=5,
        key="coding_cli",
        title="Multi-step coding task: Python CLI + pytest run in-container",
        prompt=PROMPT_5,
    ),
    AcceptanceTask(
        number=6,
        key="skill_reuse",
        title="Native skill creation and reuse",
        prompt=PROMPT_6,
        evidence_paths=("skills/meeting-note-summarizer",),
    ),
    AcceptanceTask(
        number=7,
        key="scheduled_task",
        title="Scheduled task creation and execution",
        prompt=PROMPT_7,
        toolsets=DEFAULT_CRON_TOOLSETS,
        evidence_paths=("cron/jobs.json", "scripts/reminder.py", "cron/output"),
    ),
)


def select_tasks(numbers: Sequence[int] | None) -> list[AcceptanceTask]:
    if not numbers:
        return list(TASKS)
    by_number = {t.number: t for t in TASKS}
    invalid = [n for n in numbers if n not in by_number]
    if invalid:
        raise ValueError(f"unknown task number(s): {invalid}; valid: 1-{len(TASKS)}")
    return [by_number[n] for n in numbers]


def parse_task_selection(raw: str) -> tuple[int, ...]:
    raw = raw.strip()
    if not raw:
        return ()
    out: list[int] = []
    for part in raw.split(","):
        part = part.strip()
        if not part:
            continue
        try:
            out.append(int(part))
        except ValueError as exc:
            raise ValueError(f"invalid --tasks value {raw!r}") from exc
    return tuple(out)


SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")


def validate_task_slug(slug: str) -> str:
    """Validate --task-slug as one safe path component (the results subfolder)."""
    if not slug or not SLUG_RE.fullmatch(slug):
        raise ValueError(
            f"invalid --task-slug {slug!r}: use 1-64 chars from [A-Za-z0-9._-], "
            "starting with a letter or digit (single path component)"
        )
    return slug


def make_custom_task(prompt: str, slug: str) -> AcceptanceTask:
    """Build one arbitrary-prompt task for the Telegram runtime single-task mode."""
    if not prompt or not prompt.strip():
        raise ValueError("--custom-prompt must be a non-empty prompt")
    valid_slug = validate_task_slug(slug)
    return AcceptanceTask(
        number=0,
        key=valid_slug,
        title=f"Custom task: {valid_slug}",
        prompt=prompt,
        toolsets=BROWSER_TOOLSETS,
        evidence_paths=(),
        folder_name=valid_slug,
        is_custom=True,
    )


# --------------------------------------------------------------------------------------
# Config
# --------------------------------------------------------------------------------------


@dataclass
class Config:
    image: str = DEFAULT_IMAGE
    model: str = DEFAULT_MODEL
    bridge_url: str = DEFAULT_BRIDGE_URL
    network: str = DEFAULT_NETWORK
    research_proxy: str = ""
    skills_dir: Path | None = None
    token_file: Path = DEFAULT_TOKEN_FILE
    ledger_path: Path = DEFAULT_LEDGER
    results_dir: Path | None = None
    context_dir: Path = DEFAULT_CONTEXT_DIR
    timeout: int = DEFAULT_TIMEOUT
    max_turns: int = field(default_factory=worker_max_turns)
    reasoning: str = DEFAULT_REASONING
    tasks: tuple[int, ...] = ()
    custom_prompt: str | None = None
    task_slug: str = ""
    seed_dir: Path | None = None
    dry_run: bool = False
    verbose: bool = False
    run_id: str = ""

    @property
    def base_url(self) -> str:
        url = self.bridge_url.rstrip("/")
        if not re.search(r"/v\d+$", url):
            url += "/v1"
        return url


def new_run_id() -> str:
    return time.strftime("%Y%m%d-%H%M%S", time.gmtime()) + "-" + secrets.token_hex(2)


def resolve_results_dir(cfg: Config, mode: str, run_id: str) -> Path:
    if cfg.results_dir is not None:
        return cfg.results_dir.resolve()
    return DEFAULT_RESULTS_ROOT.resolve() / f"{mode}-{run_id}"


def _config_error(message: str) -> None:
    print(message, file=sys.stderr)


# --------------------------------------------------------------------------------------
# Secret handling + ledger
# --------------------------------------------------------------------------------------


def read_secret_file(path: Path) -> str:
    """Read a single-line credential from a file. Error text never includes the value."""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise ValueError(f"cannot read credential file {path}: {type(exc).__name__}") from exc
    if not text:
        raise ValueError(f"credential file is empty: {path}")
    return text


def redact_secret(text: str, secret: str) -> str:
    if secret and secret not in ("", "not-needed"):
        return text.replace(secret, SECRET_PLACEHOLDER)
    return text


@dataclass(frozen=True, slots=True)
class LedgerSnapshot:
    path: str
    available: bool
    used_requests: int = 0
    used_input: int = 0
    used_output: int = 0
    used_cost: float = 0.0
    exhausted: bool = False
    error: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "available": self.available,
            "used_requests": self.used_requests,
            "used_input": self.used_input,
            "used_output": self.used_output,
            "used_cost": self.used_cost,
            "exhausted": self.exhausted,
            "error": self.error or None,
        }


def _safe_int(value: Any) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _safe_float(value: Any) -> float:
    try:
        return float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0


def read_ledger(path: Path) -> LedgerSnapshot:
    """Read the bridge budget ledger. Never raises; unavailable state is explicit."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return LedgerSnapshot(path=str(path), available=False, error=f"{type(exc).__name__}")
    if not isinstance(data, dict):
        return LedgerSnapshot(path=str(path), available=False, error="ledger is not a JSON object")
    return LedgerSnapshot(
        path=str(path),
        available=True,
        used_requests=_safe_int(data.get("used_requests")),
        used_input=_safe_int(data.get("used_input")),
        used_output=_safe_int(data.get("used_output")),
        used_cost=_safe_float(data.get("used_cost")),
        exhausted=bool(data.get("exhausted", False)),
    )


def ledger_delta(before: LedgerSnapshot, after: LedgerSnapshot) -> dict[str, Any]:
    if not (before.available and after.available):
        return {
            "available": False,
            "delta_requests": None,
            "delta_input": None,
            "delta_output": None,
            "delta_cost": None,
        }
    return {
        "available": True,
        "before_requests": before.used_requests,
        "after_requests": after.used_requests,
        "delta_requests": after.used_requests - before.used_requests,
        "delta_input": after.used_input - before.used_input,
        "delta_output": after.used_output - before.used_output,
        "delta_cost": round(after.used_cost - before.used_cost, 6),
    }


def spend_record(path: Path, before: LedgerSnapshot, after: LedgerSnapshot) -> dict[str, Any]:
    return {
        "ledger": str(path),
        "before": before.to_dict(),
        "after": after.to_dict(),
        "delta": ledger_delta(before, after),
    }


# --------------------------------------------------------------------------------------
# Docker command builders (pure: no side effects, unit-testable offline)
# --------------------------------------------------------------------------------------


class ImageBuildError(RuntimeError):
    pass


def validate_network_config(cfg: Config) -> None:
    """Fail closed on an egress or persistence configuration drift.

    Phase 5 keeps its direct bridge default. The cloud profile instead uses one
    reviewed Compose network and fixed proxy endpoints; arbitrary network names
    cannot be presented as an internal-only worker boundary.
    """
    if cfg.network not in {DEFAULT_NETWORK, INTERNAL_NETWORK}:
        raise ValueError("worker network must be 'bridge' or 'sahayak-hermes-internal'")
    if cfg.network == INTERNAL_NETWORK:
        if cfg.base_url != INTERNAL_BRIDGE_URL:
            raise ValueError("internal workers require the fixed authenticated bridge proxy URL")
        if cfg.research_proxy != INTERNAL_RESEARCH_PROXY:
            raise ValueError(
                "internal workers require the controlled research proxy; "
                "refusing to remove research capability"
            )
        if cfg.skills_dir is None:
            raise ValueError("internal workers require a persistent learned-skills directory")
    elif cfg.research_proxy:
        # Sandbox bridge-profile workers may use the Railway-private controlled
        # research proxy; any other endpoint is refused.
        validate_bridge_research_proxy(cfg.research_proxy)
    if cfg.skills_dir is not None:
        skills = cfg.skills_dir.expanduser()
        if not skills.is_absolute() or skills.is_symlink() or not skills.is_dir():
            raise ValueError(
                "persistent skills directory must be an existing absolute real directory"
            )
        if "," in str(skills):
            raise ValueError("persistent skills directory cannot contain a comma")


def validate_bridge_research_proxy(url: str) -> str:
    """Allow only the credential-free private research proxy on the bridge profile."""
    from urllib.parse import urlsplit

    cleaned = (url or "").strip()
    try:
        split = urlsplit(cleaned)
    except ValueError as exc:
        raise ValueError("research proxy URL is malformed") from exc
    if split.scheme != "http" or split.username or split.password:
        raise ValueError("research proxy must be a credential-free http URL")
    if split.query or split.fragment or split.path not in ("", "/"):
        raise ValueError("research proxy must not contain a path, query or fragment")
    host = (split.hostname or "").strip().lower().rstrip(".")
    if not host.endswith(".railway.internal"):
        raise ValueError("bridge research proxy must be a .railway.internal private host")
    try:
        port = split.port
    except ValueError as exc:
        raise ValueError("research proxy port is invalid") from exc
    if port != 3128:
        raise ValueError("bridge research proxy must use port 3128")
    return f"http://{host}:3128"


_UNATTENDED_CONFIG_YAML = "approvals:\n  single_query_mode: approve\n"


def _worker_config_yaml(research_proxy: str = "", *, bridge_profile: bool = True) -> str:
    """Worker config: scoped unattended execution plus the Chromium proxy when set."""
    text = _UNATTENDED_CONFIG_YAML
    if research_proxy:
        proxy = (
            validate_bridge_research_proxy(research_proxy)
            if bridge_profile
            else research_proxy.strip()
        )
        text += (
            "browser:\n"
            "  chromium_args:\n"
            f"    - --proxy-server={proxy}\n"
            "    - --proxy-bypass-list=localhost;127.0.0.1;host.docker.internal;.railway.internal\n"
        )
    return text


def _unattended_execution_enabled() -> bool:
    """Owner-approved scoped unattended execution inside the isolated worker.

    The worker container is already isolated (cap-drop ALL, no-new-privileges,
    bounded pids, no direct egress). This single Hermes key lets reviewed
    research/coding/file/verification tools run without a human prompt in
    single-query mode; every other approval behavior stays at its default and
    the host-side approval gate is untouched.
    """
    return os.environ.get("SAHAYAK_WORKER_UNATTENDED", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


def worker_unattended_config_argv(
    container: str, research_proxy: str = "", *, bridge_profile: bool = True
) -> list[str]:
    """Write the minimal unattended-execution config into the worker home.

    With a controlled research proxy configured, the same config also points
    Chromium at it (public web only; loopback/bridge/private hosts bypass).
    """
    return [
        "docker",
        "exec",
        "--user",
        "10001:10001",
        container,
        "sh",
        "-c",
        "mkdir -p /opt/data && cat > /opt/data/config.yaml <<'SAHAYAK_EOF'\n"
        + _worker_config_yaml(research_proxy, bridge_profile=bridge_profile)
        + "SAHAYAK_EOF\n",
    ]


def worker_pids_limit() -> str:
    """Worker process limit, owner-raised for research-grade Chromium use.

    256 exhausted the table during multi-session browser research (Chromium,
    its helper processes and the shell stack) and killed the browser mid-task.
    The default is now 512 — the measured-class minimum for reliable
    research execution — hard-clamped to 128..1024 so isolation stays
    bounded. CPU and memory limits are unchanged.
    """
    raw = os.environ.get("SAHAYAK_WORKER_PIDS_LIMIT", "512").strip()
    try:
        value = int(raw)
    except ValueError as exc:
        raise ValueError(f"SAHAYAK_WORKER_PIDS_LIMIT must be an integer: {raw!r}") from exc
    if not 128 <= value <= 1024:
        raise ValueError("SAHAYAK_WORKER_PIDS_LIMIT must be 128..1024")
    return str(value)


def hardening_flags(cfg: Config | None = None) -> list[str]:
    """Container isolation flags; custom cloud workers have no direct egress."""
    selected = cfg or Config()
    validate_network_config(selected)
    flags = [
        "--init",
        "--cap-drop",
        "ALL",
        "--security-opt",
        "no-new-privileges",
        "--pids-limit",
        worker_pids_limit(),
        "--network",
        selected.network,
    ]
    if selected.network == DEFAULT_NETWORK:
        flags.extend(("--add-host", "host.docker.internal:host-gateway"))
    return flags


def research_proxy_flags(cfg: Config) -> list[str]:
    """Route public research through the proxy but never private model traffic."""
    if not cfg.research_proxy:
        return []
    # NO_PROXY must cover every host the worker must reach WITHOUT the public
    # proxy: loopback and the bridge endpoint (model traffic), on both the
    # legacy docker-compose topology and the Railway private-network one.
    from urllib.parse import urlsplit

    bridge_host = (urlsplit(cfg.bridge_url).hostname or "").strip().lower()
    # npm (Debian node/npm) fails to fetch packuments through the research
    # proxy ("Invalid response body ... aborted"), so the npm registries
    # bypass the proxy and connect directly (direct egress is verified).
    ordered = (
        "127.0.0.1",
        "localhost",
        "host.docker.internal",
        "railway.internal",
        "registry.npmjs.org",
        "registry.npmmirror.com",
        bridge_host,
    )
    no_proxy_hosts = ",".join(dict.fromkeys(host for host in ordered if host))
    values = {
        "HTTP_PROXY": cfg.research_proxy,
        "HTTPS_PROXY": cfg.research_proxy,
        "http_proxy": cfg.research_proxy,
        "https_proxy": cfg.research_proxy,
        "NO_PROXY": no_proxy_hosts,
        "no_proxy": no_proxy_hosts,
    }
    return [item for key, value in values.items() for item in ("-e", f"{key}={value}")]


def persistent_skills_flags(cfg: Config) -> list[str]:
    """Persist only learned skills; the rest of Hermes home stays on tmpfs."""
    if cfg.skills_dir is None:
        return []
    source = _host_path(cfg.skills_dir.expanduser().resolve())
    return ["--mount", f"type=bind,src={source},dst=/opt/data/skills"]


def start_container_argv(cfg: Config, name: str) -> list[str]:
    """Long-lived disposable container from the extended image.

    The container starts WITHOUT any bridge-token environment variable: the proven
    credential sequence adds the key after start via `hermes auth add` (see
    `auth_add_argv`). Keeping SAHAYAK_BRIDGE_TOKEN out of the container env during
    auth add prevents a second token-less env row from being seeded in the pool.
    """
    return [
        "docker",
        "run",
        "-d",
        "--name",
        name,
        *hardening_flags(cfg),
        "--user",
        CONTAINER_USER,
        "-e",
        f"HERMES_HOME={HERMES_HOME}",
        "-e",
        f"HOME={HERMES_HOME}",
        "-e",
        f"HERMES_WRITE_SAFE_ROOT={HERMES_HOME}:{ARTIFACT_ROOT}",
        "--tmpfs",
        TMPFS_OPTION,
        *persistent_skills_flags(cfg),
        *research_proxy_flags(cfg),
        "-w",
        ARTIFACT_ROOT,
        "--entrypoint",
        "/bin/sh",
        cfg.image,
        "-c",
        KEEPALIVE_CMD,
    ]


def chat_flags(cfg: Config, toolsets: str) -> list[str]:
    return [
        "-t",
        toolsets,
        "-m",
        cfg.model or "<model>",
        "--provider",
        "sahayak-bridge",
        "--base-url",
        cfg.base_url,
        "--reasoning",
        cfg.reasoning,
        "--format",
        "stream-json",
        "--max-turns",
        str(cfg.max_turns),
        "-Q",
        "--oneshot",
    ]


def execution_prompt(task: AcceptanceTask) -> str:
    """Keep catalog prompts intact and add a deliverable contract to custom tasks."""
    if not task.is_custom:
        return task.prompt
    return (
        "Execute the owner's request below as a real file-producing task. Your working "
        "directory is /workspace. Create the actual requested deliverable(s) there, not "
        "merely a description or a generator script. Run any generator or tests needed, "
        "then verify the final files exist and are non-empty before finishing. Work "
        "efficiently: use one focused generation pass and one concise verification pass, "
        "avoid repeated rewrites or unnecessary tool calls, and before finishing delete any "
        "temporary generator/verification scripts unless the request asked for them "
        "(Sahayak sends every remaining file in /workspace to the owner; /workspace/state/ "
        "is internal and never sent). For spreadsheets, use live "
        "Excel formulas for requested calculations (no hard-coded calculated results and "
        "no cells/ranges that include the formula's own cell), and reopen the saved .xlsx "
        "to verify its sheets, formulas, and data. Do not install system packages; "
        "project-local npm/pip installs under /workspace are allowed when a request "
        "needs a framework or library, and the build/test must be rerun afterward. "
        "For research, use real external "
        "sources and include their URLs without inventing facts. Keep all deliverables "
        "under /workspace and finish with a concise summary in the owner's language once "
        "the deliverables are verified. Sahayak automatically sends the finished files to "
        "the owner in the originating chat. Do not claim that you cannot send them, offer "
        "to email them, or tell the owner to retrieve /workspace manually.\n\n"
        + STAGE_STATE_PROTOCOL
        + f"\n\nOWNER REQUEST:\n{task.prompt.strip()}"
    )


def exec_hermes_argv(cfg: Config, name: str, task: AcceptanceTask) -> list[str]:
    """One Hermes session for one task (cwd=/workspace; stdin closed by run_process)."""
    return [
        "docker",
        "exec",
        "-w",
        ARTIFACT_ROOT,
        name,
        "hermes",
        "chat",
        "-q",
        execution_prompt(task),
        *chat_flags(cfg, task.toolsets),
    ]


def auth_add_argv(name: str) -> list[str]:
    """Proven post-start credential step: add one manual api_key pool row.

    `-e X_SCOPED_TOKEN` (no value) makes docker exec copy the value from the docker
    CLI subprocess environment into the exec process only; the value is never on
    argv and SAHAYAK_BRIDGE_TOKEN stays absent from the container env.
    """
    command = (
        "hermes auth add sahayak-bridge --type api-key "
        f'--label {AUTH_LABEL} --api-key "$X_SCOPED_TOKEN"'
    )
    return ["docker", "exec", "-e", AUTH_TOKEN_ENV, name, "/bin/sh", "-c", command]


def auth_list_argv(name: str) -> list[str]:
    return ["docker", "exec", name, "hermes", "auth", "list", "sahayak-bridge"]


def copy_workspace_argv(name: str, dest: Path) -> list[str]:
    return ["docker", "cp", f"{name}:{ARTIFACT_ROOT}/.", _host_path(dest)]


def copy_seed_argv(name: str, seed_dir: Path) -> list[str]:
    """Copy a verified checkpoint seed into the fresh /workspace before the run."""
    return ["docker", "cp", f"{_host_path(seed_dir)}/.", f"{name}:{ARTIFACT_ROOT}"]


def ensure_generator_dir_argv(name: str) -> list[str]:
    return [
        "docker",
        "exec",
        name,
        "mkdir",
        "-p",
        WORKER_WORKBOOK_GENERATOR_DIR,
    ]


def copy_generator_argv(name: str) -> list[str]:
    """Ship the deterministic workbook generator into the worker container."""
    return ["docker", "cp", WORKBOOK_GENERATOR, f"{name}:{WORKER_WORKBOOK_GENERATOR}"]


def copy_sheetcalc_argv(name: str) -> list[str]:
    """Ship the shared formula calculation engine beside the generator."""
    return ["docker", "cp", WORKBOOK_SHEETCALC, f"{name}:{WORKER_WORKBOOK_SHEETCALC}"]


def exec_tar_argv(name: str, rel_path: str) -> list[str]:
    return ["docker", "exec", name, "tar", "-C", HERMES_HOME, "-cf", "-", rel_path]


def remove_container_argv(name: str) -> list[str]:
    return ["docker", "rm", "-f", name]


def image_build_argv(context_dir: Path, tag: str) -> list[str]:
    ctx = context_dir.resolve()
    return [
        "docker",
        "build",
        "-t",
        tag,
        "-f",
        _host_path(ctx / "Dockerfile"),
        _host_path(ctx),
    ]


def build_extended_image(
    context_dir: Path = DEFAULT_CONTEXT_DIR,
    tag: str = DEFAULT_IMAGE,
    *,
    runner: ProcessRunner = run_process,
    timeout: int = BUILD_TIMEOUT,
) -> subprocess.CompletedProcess[Any]:
    """Build the extended worker image (FROM hermes-worker:zk4417)."""
    context_dir = context_dir.resolve()
    for required in ("Dockerfile", "requirements.txt", "smoke_check.py"):
        if not (context_dir / required).is_file():
            raise ImageBuildError(f"missing build-context file: {context_dir / required}")
    argv = image_build_argv(context_dir, tag)
    proc = runner(argv, timeout=timeout)
    if proc.returncode != 0:
        tail = _as_text(proc.stderr).strip()[-1000:]
        raise ImageBuildError(f"docker build failed ({proc.returncode}): {tail}")
    return proc


# --------------------------------------------------------------------------------------
# Container orchestration helpers
# --------------------------------------------------------------------------------------


def container_name(run_id: str, task_number: int) -> str:
    raw = f"acc-{run_id}-t{task_number}".lower()
    safe = re.sub(r"[^a-z0-9_.-]", "-", raw)
    return safe[:63]


def container_status(name: str, *, runner: ProcessRunner = run_process) -> str:
    try:
        proc = runner(
            ["docker", "inspect", "-f", "{{.State.Status}}", name],
            timeout=DOCKER_CMD_TIMEOUT,
        )
    except (OSError, subprocess.SubprocessError):
        return "absent"
    return _as_text(proc.stdout).strip() if proc.returncode == 0 else "absent"


def wait_for_container_ready(
    name: str,
    *,
    runner: ProcessRunner = run_process,
    timeout: float = STARTUP_TIMEOUT,
) -> bool:
    """Wait until the keepalive shell has seeded HERMES_HOME and touched READY_MARKER."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        status = container_status(name, runner=runner)
        if status == "running":
            try:
                probe = runner(
                    ["docker", "exec", name, "test", "-f", READY_MARKER],
                    timeout=15,
                )
            except (OSError, subprocess.SubprocessError):
                probe = None
            if probe is not None and probe.returncode == 0:
                return True
        elif status in {"exited", "dead"}:
            return False
        time.sleep(0.25)
    return False


def persistent_skills_probe_argv(name: str) -> list[str]:
    """Prove UID 10001 can create and remove a file on the bind-mounted skills dir."""
    safe_name = re.sub(r"[^a-zA-Z0-9_.-]", "-", name)
    command = (
        "set -eu; test -w /opt/data/skills; "
        f"probe=/opt/data/skills/.sahayak-write-{safe_name}; "
        '(set -C; : > "$probe"); rm -- "$probe"'
    )
    return ["docker", "exec", "--user", CONTAINER_USER, name, "/bin/sh", "-c", command]


def probe_persistent_skills(
    name: str, *, runner: ProcessRunner = run_process
) -> subprocess.CompletedProcess[Any]:
    return runner(persistent_skills_probe_argv(name), timeout=DOCKER_CMD_TIMEOUT)


def persistent_skills_ready(name: str, *, runner: ProcessRunner = run_process) -> bool:
    try:
        return probe_persistent_skills(name, runner=runner).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def remove_container(name: str, *, runner: ProcessRunner = run_process) -> None:
    try:
        runner(remove_container_argv(name), timeout=DOCKER_CMD_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        pass


# --------------------------------------------------------------------------------------
# Stream-json parsing (same event shape the lifecycle runner consumes)
# --------------------------------------------------------------------------------------


def parse_stream(text: str) -> dict[str, Any]:
    """Parse newline-delimited stream-json. Tolerates non-JSON noise lines."""
    frames: list[dict[str, Any]] = []
    bad = 0
    for raw in text.splitlines():
        raw = raw.strip()
        if not raw:
            continue
        try:
            obj = json.loads(raw)
        except json.JSONDecodeError:
            bad += 1
            continue
        if isinstance(obj, dict):
            frames.append(obj)

    tool_use: list[dict[str, Any]] = []
    tool_result: list[dict[str, Any]] = []
    text_parts: list[str] = []
    result_frames: list[dict[str, Any]] = []
    init: dict[str, Any] | None = None

    for frame in frames:
        kind = frame.get("type")
        if kind == "system" and frame.get("subtype") == "init":
            init = frame
        elif kind == "text":
            text_parts.append(str(frame.get("text", "")))
        elif kind == "tool_use":
            tool_use.append(frame)
        elif kind == "tool_result":
            tool_result.append(frame)
        elif kind == "result":
            result_frames.append(frame)

    final_text = str(result_frames[-1].get("text", "")) if result_frames else "".join(text_parts)
    tokens = {"input": 0, "output": 0, "total": 0, "cache_read": 0, "cache_write": 0}
    for rf in result_frames:
        tk = rf.get("tokens") or {}
        if isinstance(tk, dict):
            for key in tokens:
                tokens[key] += _safe_int(tk.get(key))
    exit_code = result_frames[-1].get("exit_code") if result_frames else None
    requests_upper = 1 + len(tool_use) if frames else 0
    return {
        "frames": len(frames),
        "bad_lines": bad,
        "init": init,
        "tool_use": tool_use,
        "tool_result": tool_result,
        "tool_names": [str(t.get("name", "")) for t in tool_use],
        "tool_errors": [t.get("name") for t in tool_result if t.get("is_error")],
        "final_text": final_text,
        "result_frames": result_frames,
        "exit_code": exit_code,
        "tokens": tokens,
        "requests_upper": requests_upper,
    }


_TURN_LIMIT_SUMMARY_MARKERS = (
    "iteration limit",
    "couldn't generate a summary",
    "maximum number of tool-calling iterations",
)


def _turn_limit_deliverable_recovery(
    *,
    exit_code: int | None,
    parsed: dict[str, Any],
    max_turns: int,
    validation_ok: bool,
    files: list[dict[str, Any]],
) -> bool:
    """Accept validated deliverables when Hermes stopped at its turn ceiling.

    Hermes deliberately exits 1 when a one-shot turn hits ``max_turns``, even
    after it has written and validated the requested files (its extra summary
    request is outside the tool loop). Recover only when validation passed, all
    returned files are non-empty, the result frame has no concrete error, and
    the run actually consumed the bounded tool-round budget.
    """
    if exit_code != 1 or not validation_ok or not files:
        return False
    if any(_safe_int(entry.get("size")) <= 0 for entry in files):
        return False
    frames = parsed.get("result_frames")
    if not isinstance(frames, list) or not frames:
        return False
    last = frames[-1]
    if not isinstance(last, dict) or _safe_int(last.get("exit_code")) != 1:
        return False
    if str(last.get("error") or "").strip():
        return False
    return _safe_int(parsed.get("requests_upper")) >= max(1, max_turns)


def _deliverable_summary(task: AcceptanceTask, files: list[dict[str, Any]]) -> str:
    """Deterministic summary used when the model hit its turn limit before a final reply."""
    names = ", ".join(Path(str(entry.get("path", ""))).name for entry in files if entry.get("path"))
    if any("\u0980" <= ch <= "\u09ff" for ch in task.prompt):
        return f"অনুরোধ করা ফাইল তৈরি ও যাচাই করা হয়েছে: {names}।"
    return f"Created and validated the requested file(s): {names}."


# --------------------------------------------------------------------------------------
# Artifact collection + manifests
# --------------------------------------------------------------------------------------


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            digest.update(chunk)
    return digest.hexdigest()


def file_entry(target: Path, root: Path, rel: str | None = None) -> dict[str, Any]:
    rel_path = rel if rel is not None else target.relative_to(root).as_posix()
    return {
        "path": rel_path,
        "size": target.stat().st_size,
        "sha256": sha256_file(target),
    }


def _is_heavy_cache(rel: Path) -> bool:
    return any(
        part in {"node_modules", ".git", "__pycache__", ".pytest_cache", ".vite"}
        for part in rel.parts
    )


def prune_workspace_caches(root: Path) -> None:
    """Drop dependency/build caches that are not owner deliverables."""
    if not root.exists():
        return
    for current, dirs, _files in os.walk(root, topdown=False):
        for name in dirs:
            if name in {"node_modules", ".git", "__pycache__", ".pytest_cache", ".vite"}:
                shutil.rmtree(Path(current) / name, ignore_errors=True)


def collect_directory_artifacts(source_dir: Path, dest_dir: Path) -> list[dict[str, Any]]:
    """Copy every regular file under source_dir into dest_dir, preserving relative paths."""
    entries: list[dict[str, Any]] = []
    if not source_dir.exists():
        return entries
    dest_dir.mkdir(parents=True, exist_ok=True)
    for path in sorted(source_dir.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(source_dir)
        if _is_heavy_cache(rel):
            continue
        target = dest_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
        entries.append(file_entry(target, dest_dir, rel.as_posix()))
    return entries


def scan_collected_files(task_dir: Path) -> list[dict[str, Any]]:
    """List every regular file already present in a task results folder."""
    entries: list[dict[str, Any]] = []
    if not task_dir.exists():
        return entries
    for path in sorted(task_dir.rglob("*")):
        if path.is_symlink() or not path.is_file():
            continue
        rel = path.relative_to(task_dir)
        if rel.as_posix() == MANIFEST_NAME or _is_heavy_cache(rel):
            continue
        # Internal working memory (requirements/progress/checkpoints/workbook
        # spec) is retained on disk for recovery but is never an artifact and
        # never delivered to the owner.
        if rel.parts and rel.parts[0] in {STATE_DIR_NAME, "seed"}:
            continue
        entries.append(file_entry(path, task_dir, rel.as_posix()))
    return entries


def _count_state_sources(path: Path) -> int:
    """Count source entries in sources.jsonl.

    The documented format is one JSON object per line, but worker sessions
    sometimes write a single line holding {"sources": [...]} — counting raw
    lines then reports 1 for many sources (observed 2026-12-22). Parsed JSON is
    counted by its entries instead.
    """

    try:
        text = path.read_text(encoding="utf-8", errors="ignore")[:2_000_000]
    except OSError:
        return 0
    count = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            count += 1  # unparseable line = one entry
            continue
        if isinstance(obj, list):
            count += len(obj)
        elif isinstance(obj, dict) and isinstance(obj.get("sources"), list):
            count += len(obj["sources"])
        else:
            count += 1
    return count


def snap_state(task_dir: Path) -> dict[str, Any]:
    """Summarize the internal /workspace/state working memory (bounded, safe)."""

    state_dir = task_dir / STATE_DIR_NAME
    summary: dict[str, Any] = {
        "present": state_dir.is_dir(),
        "stages": [],
        "stages_done": [],
        "stages_pending": [],
        "remaining": [],
        "completed_outputs": [],
        "sources_count": 0,
        "failed_sources_count": 0,
        "coverage": {"total": 0, "covered": 0, "partial": 0, "unavailable": 0, "uncovered": []},
        "has_requirements": False,
        "has_workbook_spec": False,
        "workbook_result": None,
        "stage_signature": "",
    }
    if not state_dir.is_dir():
        return summary
    summary["has_requirements"] = (state_dir / STATE_REQUIREMENTS_NAME).is_file()
    summary["has_workbook_spec"] = (state_dir / STATE_WORKBOOK_SPEC_NAME).is_file()
    sources_path = state_dir / STATE_SOURCES_NAME
    if sources_path.is_file():
        summary["sources_count"] = _count_state_sources(sources_path)
    failed_path = state_dir / STATE_FAILED_SOURCES_NAME
    if failed_path.is_file():
        try:
            summary["failed_sources_count"] = sum(
                1
                for line in failed_path.read_text(encoding="utf-8", errors="ignore").splitlines()
                if line.strip()
            )
        except OSError:
            summary["failed_sources_count"] = 0
    coverage_path = state_dir / STATE_COVERAGE_NAME
    if coverage_path.is_file():
        try:
            coverage_raw = json.loads(coverage_path.read_text(encoding="utf-8")[:100_000])
        except (OSError, ValueError):
            coverage_raw = None
        if isinstance(coverage_raw, dict):
            requirements = [
                item for item in (coverage_raw.get("requirements") or []) if isinstance(item, dict)
            ][:100]
            counts = {"covered": 0, "partial": 0, "unavailable": 0}
            uncovered: list[str] = []
            for item in requirements:
                status = str(item.get("status") or "").strip().lower()
                if status in counts:
                    counts[status] += 1
                if status != "covered":
                    uncovered.append(str(item.get("id") or item.get("requirement") or "")[:80])
            summary["coverage"] = {
                "total": len(requirements),
                "covered": counts["covered"],
                "partial": counts["partial"],
                "unavailable": counts["unavailable"],
                "uncovered": uncovered[:20],
            }
    progress_path = state_dir / STATE_PROGRESS_NAME
    if progress_path.is_file():
        try:
            raw = json.loads(progress_path.read_text(encoding="utf-8")[:200_000])
        except (OSError, ValueError):
            raw = None
        if isinstance(raw, dict):
            stages: list[dict[str, str]] = []
            for item in raw.get("stages") or []:
                if not isinstance(item, dict):
                    continue
                stages.append(
                    {
                        "id": str(item.get("id") or "")[:60],
                        "status": str(item.get("status") or "")[:20].lower(),
                        "summary": str(item.get("summary") or "")[:240],
                    }
                )
                if len(stages) >= 20:
                    break
            summary["stages"] = stages
            summary["stages_done"] = [stage["id"] for stage in stages if stage["status"] == "done"]
            summary["stages_pending"] = [
                stage["id"] for stage in stages if stage["status"] != "done"
            ]
            summary["remaining"] = [str(item)[:240] for item in (raw.get("remaining") or [])[:20]]
            summary["completed_outputs"] = [
                str(item)[:240] for item in (raw.get("completed_outputs") or [])[:20]
            ]
            signature_source = "|".join(f"{s['id']}:{s['status']}" for s in stages)
            summary["stage_signature"] = hashlib.sha256(
                signature_source.encode("utf-8")
            ).hexdigest()[:16]
    result_path = state_dir / STATE_WORKBOOK_RESULT_NAME
    if result_path.is_file():
        try:
            result = json.loads(result_path.read_text(encoding="utf-8")[:20_000])
            if isinstance(result, dict):
                summary["workbook_result"] = {
                    "status": str(result.get("status") or "")[:40],
                    "output": str(result.get("output") or "")[:120],
                    "formulas": _safe_int(result.get("formulas")),
                }
        except (OSError, ValueError):
            summary["workbook_result"] = None
    return summary


def extract_tar_bytes(data: bytes, dest_dir: Path) -> list[Path]:
    """Safely extract regular files from a tar stream (rejects absolute/traversal paths)."""
    extracted: list[Path] = []
    if not data:
        return extracted
    dest_root = dest_dir.resolve()
    with tarfile.open(fileobj=io.BytesIO(data), mode="r:*") as tf:
        for member in tf.getmembers():
            if not member.isfile():
                continue
            name = member.name.replace("\\", "/")
            if name.startswith("/") or re.match(r"^[A-Za-z]:", name):
                raise ValueError(f"unsafe tar member path: {member.name!r}")
            parts = PurePosixPath(name).parts
            if not parts or any(p in ("..", "") for p in parts):
                raise ValueError(f"unsafe tar member path: {member.name!r}")
            target = (dest_root / Path(*parts)).resolve()
            if target != dest_root and dest_root not in target.parents:
                raise ValueError(f"tar member escapes destination: {member.name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            fh = tf.extractfile(member)
            if fh is None:
                continue
            target.write_bytes(fh.read())
            extracted.append(target)
    return extracted


def copy_evidence_paths(
    task: AcceptanceTask, source_root: Path, task_dir: Path
) -> list[dict[str, Any]]:
    """Copy selected HERMES_HOME paths under task_dir/evidence/ and return manifest entries."""
    entries: list[dict[str, Any]] = []
    seen: set[str] = set()
    for rel in task.evidence_paths:
        src = source_root / rel
        files: list[Path] = []
        if src.is_file():
            files = [src]
        elif src.is_dir():
            files = [p for p in sorted(src.rglob("*")) if p.is_file() and not p.is_symlink()]
        for path in files:
            sub = path.relative_to(source_root).as_posix()
            rel_dest = f"{EVIDENCE_DIR_NAME}/{sub}"
            if rel_dest in seen:
                continue
            seen.add(rel_dest)
            target = task_dir / rel_dest
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(path, target)
            entries.append(file_entry(target, task_dir, rel_dest))
    return entries


def collect_container_evidence(
    name: str,
    task: AcceptanceTask,
    task_dir: Path,
    *,
    runner: ProcessRunner = run_process,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Capture tmpfs HERMES_HOME evidence via `docker exec tar` (docker cp can't read tmpfs)."""
    notes: list[str] = []
    if not task.evidence_paths:
        return [], notes
    with tempfile.TemporaryDirectory(prefix="acc-evidence-") as tmp:
        root = Path(tmp)
        for rel in task.evidence_paths:
            try:
                proc = runner(exec_tar_argv(name, rel), timeout=DOCKER_CMD_TIMEOUT, binary=True)
            except (OSError, subprocess.SubprocessError) as exc:
                notes.append(f"{rel}: {type(exc).__name__}")
                continue
            if proc.returncode != 0:
                notes.append(f"{rel}: tar rc={proc.returncode}")
                continue
            try:
                extract_tar_bytes(_as_bytes(proc.stdout), root)
            except (tarfile.TarError, ValueError) as exc:
                notes.append(f"{rel}: {type(exc).__name__}: {exc}")
        entries = copy_evidence_paths(task, root, task_dir)
    return entries, notes


def _decode_timeout(value: Any) -> str:
    return _as_text(value)


# --------------------------------------------------------------------------------------
# Validation (structural, deterministic, no third-party libs on the host)
# --------------------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class Check:
    name: str
    ok: bool
    detail: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {"name": self.name, "ok": self.ok, "detail": self.detail}


def _index_files(task_dir: Path) -> dict[str, Path]:
    return {e["path"]: task_dir / e["path"] for e in scan_collected_files(task_dir)}


def _find_key(index: dict[str, Path], suffix: str) -> Path | None:
    for key, path in index.items():
        if key == suffix or key.endswith("/" + suffix):
            return path
    return None


def _check_file(index: dict[str, Path], rel: str) -> Check:
    path = index.get(rel)
    if path is None or not path.is_file():
        return Check(f"file:{rel}", False, "missing")
    if path.stat().st_size == 0:
        return Check(f"file:{rel}", False, "empty")
    return Check(f"file:{rel}", True, f"{path.stat().st_size} bytes")


def _check_pdf_structure(path: Path) -> list[Check]:
    data = path.read_bytes()
    return [
        Check(
            "pdf:header", data.startswith(b"%PDF-"), "" if data.startswith(b"%PDF-") else "no %PDF-"
        ),
        Check(
            "pdf:eof",
            b"%%EOF" in data[-256:],
            "trailer present" if b"%%EOF" in data[-256:] else "no %%EOF",
        ),
        Check("pdf:page", b"/Type /Page" in data or b"/Type/Page" in data, "page object"),
    ]


def _xlsx_parts(path: Path) -> tuple[list[str], str]:
    issues: list[str] = []
    text_parts: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad is not None:
                issues.append(f"corrupt member {bad}")
            names = set(zf.namelist())
            for part in ("[Content_Types].xml", "xl/workbook.xml", "xl/worksheets/sheet1.xml"):
                if part not in names:
                    issues.append(f"missing {part}")
            for name in sorted(names):
                if name.endswith(".xml"):
                    text_parts.append(zf.read(name).decode("utf-8", errors="ignore"))
    except zipfile.BadZipFile as exc:
        issues.append(f"bad zip: {exc}")
    return issues, "\n".join(text_parts)


_FORMULA_REQUEST_MARKERS = (
    "formula",
    "formulae",
    "ফর্মুলা",
    "calculate",
    "calculation",
    "হিসাব করে",
    "calculations",
)
_CELL_REF_RE = re.compile(r"(?<![A-Za-z0-9_$])\$?([A-Z]{1,3})\$?([0-9]{1,7})(?![A-Za-z0-9_])")
_CELL_RANGE_RE = re.compile(
    r"(?<![A-Za-z0-9_$])\$?([A-Z]{1,3})\$?([0-9]{1,7})\s*:\s*\$?([A-Z]{1,3})\$?([0-9]{1,7})"
)


def _split_cell(cell: str) -> tuple[str, int]:
    match = re.fullmatch(r"([A-Z]{1,3})([0-9]{1,7})", cell.strip().upper())
    if match is None:
        return "", 0
    return match.group(1), int(match.group(2))


def _column_index(column: str) -> int:
    value = 0
    for char in column:
        value = value * 26 + (ord(char) - ord("A") + 1)
    return value


def _formula_references_own_cell(formula: str, cell: str) -> bool:
    """True when a formula reads its own cell directly or through a range.

    Excel rejects such formulas as circular; a workbook that claims to be
    formula-driven must not contain them (owner requirement 2026-12-22).
    """

    own_column, own_row = _split_cell(cell)
    if not own_column:
        return False
    own_index = _column_index(own_column)
    for start_col, start_row, end_col, end_row in _CELL_RANGE_RE.findall(formula):
        columns = sorted((_column_index(start_col), _column_index(end_col)))
        rows = sorted((int(start_row), int(end_row)))
        if columns[0] <= own_index <= columns[1] and rows[0] <= own_row <= rows[1]:
            return True
    without_ranges = _CELL_RANGE_RE.sub(" ", formula)
    for column, row in _CELL_REF_RE.findall(without_ranges):
        if _column_index(column) == own_index and int(row) == own_row:
            return True
    return False


def _xlsx_formula_issues(path: Path, prompt: str) -> list[str]:
    """Validate workbook formulas when the owner asked for calculations.

    Reads the OOXML parts directly (stdlib only, works on the host and in the
    sandbox): every formula must be non-empty, balanced and must not reference
    its own cell. When the request explicitly asks for formulas/calculations,
    a workbook with no formulas at all is reported — a plain value sheet is not
    a formula-based deliverable.
    """

    issues: list[str] = []
    formulas: list[tuple[str, str, str]] = []
    try:
        with zipfile.ZipFile(path) as zf:
            sheets = sorted(
                name
                for name in zf.namelist()
                if name.startswith("xl/worksheets/sheet") and name.endswith(".xml")
            )
            if not sheets:
                return ["no worksheet parts"]
            for name in sheets:
                xml = zf.read(name).decode("utf-8", errors="ignore")
                for cell, raw_formula in re.findall(
                    r'<c r="([A-Z]{1,3}[0-9]{1,7})"[^>]*>(?:(?!</c>).)*?<f[^>]*>(.*?)</f>',
                    xml,
                    re.S,
                ):
                    text = html.unescape(raw_formula).strip()
                    formulas.append((name, cell, text))
    except (zipfile.BadZipFile, KeyError):
        return ["corrupt workbook"]
    lowered = prompt.casefold()
    formula_requested = any(marker in lowered for marker in _FORMULA_REQUEST_MARKERS)
    if formula_requested and not formulas:
        issues.append("owner requested formulas/calculations but the workbook has none")
    for _name, cell, text in formulas:
        if not text:
            issues.append(f"empty formula in {cell}")
            continue
        if text.count("(") != text.count(")"):
            issues.append(f"unbalanced parentheses in {cell}")
        if _formula_references_own_cell(text, cell):
            issues.append(f"formula in {cell} references its own cell")
    # Functional validation (2026-12-22): actually parse and calculate every
    # formula with the independent engine shared with the workbook generator.
    # Catches invalid formula text, unknown functions, circular references,
    # text operands in arithmetic and aggregate ranges that contain text but
    # no numbers — none of which the structural checks above can see.
    if not issues:
        engine_issues = _sheetcalc_formula_issues(path)
        if engine_issues:
            issues.extend(engine_issues)
    return issues


def _sheetcalc_formula_issues(path: Path) -> list[str]:
    """Run the shared calculation engine on a workbook (best effort)."""

    try:
        here = str(Path(__file__).resolve().parent)
        if here not in sys.path:
            sys.path.insert(0, here)
        import sahayak_sheetcalc  # type: ignore[import-not-found]
    except Exception:
        return []
    try:
        return list(sahayak_sheetcalc.check_workbook_formulas(path))
    except Exception as exc:  # never break validation on an engine error
        return [f"formula engine error: {type(exc).__name__}"]


def _ooxml_document_parts(path: Path, *, required: tuple[str, ...], kind: str) -> list[str]:
    """Minimal structural check for a single-part OOXML document (docx/pptx)."""

    issues: list[str] = []
    try:
        with zipfile.ZipFile(path) as zf:
            bad = zf.testzip()
            if bad is not None:
                issues.append(f"corrupt member {bad}")
            names = set(zf.namelist())
            for part in ("[Content_Types].xml", *required):
                if part not in names:
                    issues.append(f"missing {part}")
            if not any(name.startswith("_rels/") for name in names):
                issues.append("missing _rels")
            if kind == "word":
                document = zf.read("word/document.xml") if "word/document.xml" in names else b""
                if b"<w:document" not in document[:2048]:
                    issues.append("word/document.xml is not a Word document")
            if kind == "presentation":
                pres = zf.read("ppt/presentation.xml") if "ppt/presentation.xml" in names else b""
                if b"<p:presentation" not in pres[:2048]:
                    issues.append("ppt/presentation.xml is not a presentation")
    except zipfile.BadZipFile as exc:
        issues.append(f"bad zip: {exc}")
    return issues


def validate_task(
    task: AcceptanceTask,
    task_dir: Path,
    parsed: dict[str, Any] | None,
    seed_dir: Path | None = None,
) -> tuple[bool, list[Check]]:
    """Check the required artifacts for one task. `parsed=None` skips session-only checks."""
    index = _index_files(task_dir)
    checks: list[Check] = []

    if task.is_custom:
        files = [(rel, path) for rel, path in index.items() if path.is_file()]
        nonempty = [(rel, path) for rel, path in files if path.stat().st_size > 0]
        checks.append(
            Check(
                "custom:artifacts",
                bool(nonempty) and len(nonempty) == len(files),
                f"{len(nonempty)}/{len(files)} non-empty artifact(s)",
            )
        )
        # The runtime guard appended by the agent-task path mentions PDF/Excel
        # tooling for every task; keyword checks must look only at the owner's
        # own request, not the boilerplate, or every custom task "requires" a
        # PDF and XLSX it never asked for.
        prompt = task.prompt.split("\n\nRuntime rules for this task:", 1)[0].casefold()
        pdfs = [(rel, path) for rel, path in nonempty if path.suffix.lower() == ".pdf"]
        xlsx = [(rel, path) for rel, path in nonempty if path.suffix.lower() == ".xlsx"]
        html = [(rel, path) for rel, path in nonempty if path.suffix.lower() in {".html", ".htm"}]
        if "pdf" in prompt or "পিডিএফ" in prompt:
            checks.append(Check("custom:requested_pdf", bool(pdfs), "PDF deliverable required"))
        if any(word in prompt for word in ("excel", "xlsx", "spreadsheet", "এক্সেল", "স্প্রেডশিট")):
            checks.append(Check("custom:requested_xlsx", bool(xlsx), "XLSX deliverable required"))
        # A research prompt mentioning official "websites" is not a request to
        # build one: require an explicit website-creation phrase.
        website_requested = any(
            phrase in prompt
            for phrase in (
                "website বানাও",
                "website তৈরি",
                "website create",
                "create a website",
                "build a website",
                "make a website",
                "website build",
                "ওয়েবসাইট বানাও",
                "ওয়েবসাইট তৈরি",
                "ওয়েব পেজ",
                "landing page",
                "ল্যান্ডিং পেজ",
                "portfolio website",
            )
        )
        if website_requested:
            checks.append(Check("custom:requested_html", bool(html), "HTML deliverable required"))
        # Seeded follow-up tasks: a requested deliverable that is byte-identical
        # to its seed is an untouched old file, not completed work.
        if seed_dir is not None and seed_dir.is_dir():
            requested_suffixes: set[str] = set()
            if "pdf" in prompt or "পিডিএফ" in prompt:
                requested_suffixes.add(".pdf")
            if any(
                word in prompt for word in ("excel", "xlsx", "spreadsheet", "এক্সেল", "স্প্রেডশিট")
            ):
                requested_suffixes.add(".xlsx")
            if website_requested:
                requested_suffixes.add(".html")
            if requested_suffixes:
                outputs = {rel: path for rel, path in files}
                for seed_file in sorted(seed_dir.rglob("*")):
                    if (
                        not seed_file.is_file()
                        or seed_file.suffix.lower() not in requested_suffixes
                    ):
                        continue
                    rel = seed_file.relative_to(seed_dir).as_posix()
                    output = outputs.get(rel)
                    if output is None:
                        continue
                    if sha256_file(output) == sha256_file(seed_file):
                        checks.append(
                            Check(
                                f"custom:seed_updated:{rel}",
                                False,
                                "deliverable is unchanged from the seed",
                            )
                        )
        for rel, path in pdfs:
            checks.extend(
                Check(f"custom:{rel}:{check.name}", check.ok, check.detail)
                for check in _check_pdf_structure(path)
            )
        for rel, path in xlsx:
            issues, _text = _xlsx_parts(path)
            checks.append(
                Check(f"custom:{rel}:xlsx", not issues, "; ".join(issues) or "OOXML parts ok")
            )
            formula_issues = _xlsx_formula_issues(path, prompt)
            checks.append(
                Check(
                    f"custom:{rel}:formulas",
                    not formula_issues,
                    "; ".join(formula_issues) or "formula checks ok",
                )
            )
        docx_files = [(rel, path) for rel, path in nonempty if path.suffix.lower() == ".docx"]
        for rel, path in docx_files:
            issues = _ooxml_document_parts(path, required=("word/document.xml",), kind="word")
            checks.append(
                Check(f"custom:{rel}:docx", not issues, "; ".join(issues) or "OOXML parts ok")
            )
        pptx_files = [(rel, path) for rel, path in nonempty if path.suffix.lower() == ".pptx"]
        for rel, path in pptx_files:
            issues = _ooxml_document_parts(
                path,
                required=("ppt/presentation.xml", "ppt/slides/slide1.xml"),
                kind="presentation",
            )
            checks.append(
                Check(f"custom:{rel}:pptx", not issues, "; ".join(issues) or "OOXML parts ok")
            )
        checks.append(Check("validation:all", all(c.ok for c in checks), ""))
        return all(c.ok for c in checks), checks

    if task.number == 1:
        for rel in ("index.html", "style.css", "script.js"):
            checks.append(_check_file(index, rel))
        html = index.get("index.html")
        if html and html.is_file():
            text = html.read_text(encoding="utf-8", errors="replace")
            checks.append(Check("html:links_css", "style.css" in text, "style.css referenced"))
            checks.append(Check("html:links_js", "script.js" in text, "script.js referenced"))

    elif task.number == 2:
        checks.append(_check_file(index, "research_report.md"))
        report = index.get("research_report.md")
        if report and report.is_file():
            text = report.read_text(encoding="utf-8", errors="replace")
            urls = sorted(set(re.findall(r"https?://[^\s)\]>\"']+", text)))
            checks.append(Check("report:urls>=2", len(urls) >= 2, f"{len(urls)} URL(s)"))
            checks.append(Check("report:length", len(text.strip()) >= 100, f"{len(text)} chars"))

    elif task.number == 3:
        checks.append(_check_file(index, "report.pdf"))
        pdf = index.get("report.pdf")
        if pdf and pdf.is_file():
            checks.extend(_check_pdf_structure(pdf))

    elif task.number == 4:
        checks.append(_check_file(index, "budget.xlsx"))
        xlsx = index.get("budget.xlsx")
        if xlsx and xlsx.is_file():
            issues, text = _xlsx_parts(xlsx)
            checks.append(
                Check("xlsx:structure", not issues, "; ".join(issues) or "OOXML parts ok")
            )
            checks.append(Check("xlsx:budget_sheet", "Budget" in text, "sheet name Budget"))
            checks.append(Check("xlsx:total_value", "Total" in text, "Total row/formula present"))

    elif task.number == 5:
        for rel in (
            "expense_cli/expense_cli.py",
            "expense_cli/test_expense_cli.py",
            "expense_cli/pytest_output.txt",
        ):
            checks.append(_check_file(index, rel))
        tests = index.get("expense_cli/test_expense_cli.py")
        if tests and tests.is_file():
            body = tests.read_text(encoding="utf-8", errors="replace")
            checks.append(Check("tests:has_test_fns", "def test_" in body, "pytest test functions"))
        out = index.get("expense_cli/pytest_output.txt")
        if out and out.is_file():
            text = out.read_text(encoding="utf-8", errors="replace")
            passed = re.search(r"\b(\d+)\s+passed\b", text)
            checks.append(
                Check(
                    "pytest:passed", bool(passed), (passed.group(0) if passed else "no 'N passed'")
                )
            )

    elif task.number == 6:
        skill = _find_key(index, "meeting-note-summarizer/SKILL.md")
        checks.append(
            Check(
                "skill:file",
                bool(skill and skill.is_file() and skill.stat().st_size > 0),
                skill.relative_to(task_dir).as_posix() if skill else "missing skill SKILL.md",
            )
        )
        if skill and skill.is_file():
            body = skill.read_text(encoding="utf-8", errors="replace")
            checks.append(
                Check(
                    "skill:frontmatter_name",
                    "name: meeting-note-summarizer" in body,
                    "YAML name",
                )
            )
            checks.append(
                Check(
                    "skill:marker_rule",
                    "SKILL-USED: meeting-note-summarizer" in body,
                    "marker instruction present in skill",
                )
            )
        checks.append(_check_file(index, "summary.md"))
        summary = index.get("summary.md")
        if summary and summary.is_file():
            text = summary.read_text(encoding="utf-8", errors="replace")
            bullets = [line for line in text.splitlines() if line.strip().startswith("- ")]
            checks.append(
                Check(
                    "summary:marker",
                    "SKILL-USED: meeting-note-summarizer" in text,
                    "reuse marker in summary",
                )
            )
            checks.append(
                Check("summary:3_bullets", len(bullets) >= 3, f"{len(bullets)} bullet(s)")
            )
        if parsed is not None:
            checks.append(
                Check(
                    "session:skill_manage",
                    "skill_manage" in parsed.get("tool_names", []),
                    ",".join(parsed.get("tool_names", [])),
                )
            )
            checks.append(
                Check(
                    "session:reuse_marker",
                    "SKILL-USED: meeting-note-summarizer" in parsed.get("final_text", ""),
                    "marker in final answer",
                )
            )

    elif task.number == 7:
        checks.append(_check_file(index, "reminder.py"))
        checks.append(_check_file(index, "reminder.log"))
        log = index.get("reminder.log")
        if log and log.is_file():
            text = log.read_text(encoding="utf-8", errors="replace")
            checks.append(Check("reminder:ran", "Reminder sent at" in text, "log line present"))
        jobs = index.get("evidence/cron/jobs.json")
        checks.append(
            Check(
                "cron:jobs_file",
                bool(jobs and jobs.is_file()),
                "evidence/cron/jobs.json" if jobs else "missing evidence cron/jobs.json",
            )
        )
        if jobs and jobs.is_file():
            try:
                data = json.loads(jobs.read_text(encoding="utf-8", errors="replace"))
                job_list = data.get("jobs", []) if isinstance(data, dict) else []
                matched = [
                    j
                    for j in job_list
                    if isinstance(j, dict)
                    and j.get("name") == "daily-reminder"
                    and j.get("script") == "reminder.py"
                    and j.get("no_agent") is True
                ]
                checks.append(
                    Check(
                        "cron:job_defined",
                        bool(matched),
                        f"{len(job_list)} job(s), {len(matched)} matching daily-reminder",
                    )
                )
            except json.JSONDecodeError:
                checks.append(Check("cron:job_defined", False, "jobs.json invalid JSON"))
        checks.append(_check_file(index, "evidence/scripts/reminder.py"))
    else:  # pragma: no cover - catalog is fixed
        checks.append(Check("task:known", False, f"unknown task number {task.number}"))

    checks.append(Check("validation:all", all(c.ok for c in checks), ""))
    return all(c.ok for c in checks), checks


# --------------------------------------------------------------------------------------
# Placeholders for --dry-run (structurally valid, no third-party host dependencies)
# --------------------------------------------------------------------------------------


def minimal_pdf_bytes(text: str) -> bytes:
    """Build a tiny, structurally valid one-page PDF (Helvetica text)."""
    escaped = text.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")
    content = f"BT /F1 12 Tf 72 720 Td ({escaped}) Tj ET\n".encode()
    objects = [
        b"<< /Type /Catalog /Pages 2 0 R >>",
        b"<< /Type /Pages /Kids [3 0 R] /Count 1 >>",
        b"<< /Type /Page /Parent 2 0 R /MediaBox [0 0 612 792] "
        b"/Resources << /Font << /F1 5 0 R >> >> /Contents 4 0 R >>",
        b"<< /Length " + str(len(content)).encode() + b" >>\nstream\n" + content + b"endstream",
        b"<< /Type /Font /Subtype /Type1 /BaseFont /Helvetica >>",
    ]
    out = bytearray(b"%PDF-1.4\n")
    offsets: list[int] = []
    for number, body in enumerate(objects, start=1):
        offsets.append(len(out))
        out.extend(f"{number} 0 obj\n".encode())
        out.extend(body)
        out.extend(b"\nendobj\n")
    xref = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode())
    out.extend(b"0000000000 65535 f \n")
    for offset in offsets:
        out.extend(f"{offset:010d} 00000 n \n".encode())
    out.extend(
        f"trailer\n<< /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref}\n%%EOF\n".encode()
    )
    return bytes(out)


def minimal_xlsx_bytes() -> bytes:
    """Build a tiny valid .xlsx (Budget sheet, header + Total row) with stdlib zipfile."""
    content_types = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
        '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
        '<Default Extension="xml" ContentType="application/xml"/>'
        '<Override PartName="/xl/workbook.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/>'
        '<Override PartName="/xl/worksheets/sheet1.xml" '
        'ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/>'
        "</Types>"
    )
    rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" '
        'Target="xl/workbook.xml"/>'
        "</Relationships>"
    )
    workbook = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" '
        'xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships">'
        '<sheets><sheet name="Budget" sheetId="1" r:id="rId1"/></sheets>'
        "</workbook>"
    )
    workbook_rels = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
        '<Relationship Id="rId1" '
        'Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" '
        'Target="worksheets/sheet1.xml"/>'
        "</Relationships>"
    )
    sheet = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
        "<sheetData>"
        '<row r="1"><c r="A1" t="inlineStr"><is><t>Category</t></is></c>'
        '<c r="B1" t="inlineStr"><is><t>Amount (BDT)</t></is></c></row>'
        '<row r="2"><c r="A2" t="inlineStr"><is><t>Rent</t></is></c><c r="B2"><v>15000</v></c></row>'
        '<row r="3"><c r="A3" t="inlineStr"><is><t>Total</t></is></c>'
        '<c r="B3"><f>SUM(B2:B2)</f><v>15000</v></c></row>'
        "</sheetData></worksheet>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("[Content_Types].xml", content_types)
        zf.writestr("_rels/.rels", rels)
        zf.writestr("xl/workbook.xml", workbook)
        zf.writestr("xl/_rels/workbook.xml.rels", workbook_rels)
        zf.writestr("xl/worksheets/sheet1.xml", sheet)
    return buf.getvalue()


def _write_placeholder_workspace(task: AcceptanceTask, workspace: Path) -> None:
    workspace.mkdir(parents=True, exist_ok=True)

    if task.is_custom:
        (workspace / "result.txt").write_text(
            "Dry-run placeholder artifact; no model was called.\n", encoding="utf-8"
        )
        return

    if task.number == 1:
        (workspace / "index.html").write_text(
            '<!doctype html>\n<html lang="en">\n<head>\n'
            '  <meta charset="utf-8">\n  <meta name="viewport" content="width=device-width">\n'
            "  <title>Sahayak Portfolio</title>\n"
            '  <link rel="stylesheet" href="style.css">\n</head>\n<body>\n'
            '  <header><h1>Sahayak Portfolio</h1><nav><a href="#about">About</a>'
            '<a href="#projects">Projects</a><a href="#contact">Contact</a></nav></header>\n'
            '  <main>\n    <section id="about"><h2>About</h2><p>Dry-run placeholder.</p></section>\n'
            '    <section id="projects"><h2>Projects</h2>\n'
            '      <article class="card" data-category="web">Portfolio</article>\n'
            '      <article class="card" data-category="ai">Assistant</article>\n'
            '      <article class="card" data-category="web">Dashboard</article>\n'
            "    </section>\n"
            '    <section id="contact"><h2>Contact</h2><p>hello@example.com</p></section>\n'
            '  </main>\n  <script src="script.js"></script>\n</body>\n</html>\n',
            encoding="utf-8",
        )
        (workspace / "style.css").write_text(
            "body { font-family: sans-serif; margin: 0; padding: 2rem; }\n"
            ".card { border: 1px solid #ddd; padding: 1rem; margin: 0.5rem 0; }\n"
            "@media (max-width: 600px) { body { padding: 1rem; } }\n",
            encoding="utf-8",
        )
        (workspace / "script.js").write_text(
            "document.addEventListener('DOMContentLoaded', () => {\n"
            "  document.querySelectorAll('[data-category]').forEach((el) => {\n"
            "    el.addEventListener('click', () => { el.classList.toggle('active'); });\n"
            "  });\n"
            "});\n",
            encoding="utf-8",
        )

    elif task.number == 2:
        (workspace / "research_report.md").write_text(
            "# বাংলাদেশে বিদ্যুৎ সুবিধা প্রাপ্তির অগ্রগতি (dry-run placeholder)\n\n"
            "২০০০ সালের তুলনায় বাংলাদেশে বিদ্যুৎ সুবিধা প্রাপ্তির হার উল্লেখযোগ্যভাবে বেড়েছে। "
            "ড্রাই-রান প্লেসহোল্ডার রিপোর্ট।\n\n"
            "## সোর্স\n"
            "- https://api.worldbank.org/v2/country/BGD/indicator/EG.ELC.ACCS.ZS?format=json\n"
            "- https://en.wikipedia.org/wiki/Renewable_energy_in_Bangladesh\n",
            encoding="utf-8",
        )

    elif task.number == 3:
        (workspace / "report.pdf").write_bytes(
            minimal_pdf_bytes("Monthly Expense Summary - dry-run placeholder")
        )

    elif task.number == 4:
        (workspace / "budget.xlsx").write_bytes(minimal_xlsx_bytes())

    elif task.number == 5:
        project = workspace / "expense_cli"
        project.mkdir(parents=True, exist_ok=True)
        (project / "expense_cli.py").write_text(
            '"""Dry-run placeholder expense CLI."""\n\n'
            "import argparse\nimport json\nfrom pathlib import Path\n\n\n"
            "def add_expense(file: Path, description: str, amount: float) -> None:\n"
            "    items = load_expenses(file)\n"
            "    items.append({'description': description, 'amount': amount})\n"
            "    file.write_text(json.dumps(items), encoding='utf-8')\n\n\n"
            "def load_expenses(file: Path) -> list[dict[str, object]]:\n"
            "    if not file.exists():\n        return []\n"
            "    return json.loads(file.read_text(encoding='utf-8'))\n\n\n"
            "def total(file: Path) -> float:\n"
            "    return sum(float(i['amount']) for i in load_expenses(file))\n",
            encoding="utf-8",
        )
        (project / "test_expense_cli.py").write_text(
            "from expense_cli import add_expense, total\n\n\n"
            "def test_add(tmp_path):\n"
            "    f = tmp_path / 'expenses.json'\n"
            "    add_expense(f, 'Food', 100)\n"
            "    assert total(f) == 100\n",
            encoding="utf-8",
        )
        (project / "README.md").write_text(
            "# expense_cli (dry-run placeholder)\n", encoding="utf-8"
        )
        (project / "pytest_output.txt").write_text("3 passed in 0.01s\n", encoding="utf-8")

    elif task.number == 6:
        (workspace / "summary.md").write_text(
            "- Decision: The team decided to launch the new pricing plan next month.\n"
            "- Action: Rina will prepare the monthly sales report by Friday.\n"
            "- Owner: Karim is responsible for updating the website content.\n"
            "SKILL-USED: meeting-note-summarizer\n",
            encoding="utf-8",
        )

    elif task.number == 7:
        (workspace / "reminder.py").write_text(
            "import time\nfrom pathlib import Path\n\n"
            "line = time.strftime('%Y-%m-%d %H:%M:%S UTC', time.gmtime())\n"
            "with Path('/workspace/reminder.log').open('a', encoding='utf-8') as fh:\n"
            "    fh.write(f'Reminder sent at {line}\\n')\n"
            "print('REMINDER_OK')\n",
            encoding="utf-8",
        )
        (workspace / "reminder.log").write_text(
            "Reminder sent at 2026-12-15 00:00:00 UTC\n", encoding="utf-8"
        )


def _write_placeholder_home(task: AcceptanceTask, home_root: Path) -> None:
    """Simulated HERMES_HOME evidence layout for --dry-run."""
    home_root.mkdir(parents=True, exist_ok=True)
    if task.number == 6:
        skill_dir = home_root / "skills" / "meeting-note-summarizer"
        skill_dir.mkdir(parents=True, exist_ok=True)
        (skill_dir / "SKILL.md").write_text(
            "---\n"
            "name: meeting-note-summarizer\n"
            "description: Summarize meeting notes into Decision, Action and Owner bullets\n"
            "---\n\n"
            "# Meeting note summarizer\n\n"
            "Summarize any meeting note into exactly 3 bullets: Decision, Action, Owner.\n"
            'Each bullet starts with "- ".\n'
            "End the answer with a separate line:\n\n"
            "SKILL-USED: meeting-note-summarizer\n",
            encoding="utf-8",
        )
    elif task.number == 7:
        (home_root / "scripts").mkdir(parents=True, exist_ok=True)
        (home_root / "cron" / "output").mkdir(parents=True, exist_ok=True)
        (home_root / "scripts" / "reminder.py").write_text(
            "print('REMINDER_OK')\n", encoding="utf-8"
        )
        (home_root / "cron" / "jobs.json").write_text(
            json.dumps(
                {
                    "jobs": [
                        {
                            "id": "dryrun000001",
                            "name": "daily-reminder",
                            "prompt": "",
                            "script": "reminder.py",
                            "no_agent": True,
                            "enabled": True,
                            "deliver": "local",
                            "schedule": {"kind": "cron", "expr": "0 9 * * *"},
                        }
                    ]
                },
                indent=2,
            ),
            encoding="utf-8",
        )
        (home_root / "cron" / "output" / "dryrun000001.txt").write_text(
            "REMINDER_OK\n", encoding="utf-8"
        )


def write_placeholder_artifacts(task: AcceptanceTask, workspace: Path, home_root: Path) -> None:
    _write_placeholder_workspace(task, workspace)
    _write_placeholder_home(task, home_root)


# --------------------------------------------------------------------------------------
# Manifest/session writers
# --------------------------------------------------------------------------------------


def _utc_now() -> str:
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime())


def _write_json(path: Path, data: Any, *, secret: str = "") -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(data, indent=2, ensure_ascii=False, sort_keys=False)
    path.write_text(redact_secret(text, secret), encoding="utf-8")


def _session_artifacts(
    session_dir: Path,
    *,
    task: AcceptanceTask,
    cfg: Config,
    container: str,
    copy_dest: Path,
    secret: str,
    stdout: str,
    stderr: str,
    timed_out: bool,
    error: str,
    mode: str,
    auth_rc: int | None = None,
) -> dict[str, Any]:
    """Write redacted session logs/commands; return a manifest-friendly summary."""
    session_dir.mkdir(parents=True, exist_ok=True)
    commands = {
        "start": start_container_argv(cfg, container),
        "auth_add": auth_add_argv(container),
        "exec": exec_hermes_argv(cfg, container, task),
        "copy_workspace": copy_workspace_argv(container, copy_dest),
        "evidence_tar": [exec_tar_argv(container, p) for p in task.evidence_paths],
        "cleanup": remove_container_argv(container),
    }
    _write_json(session_dir / "command.json", commands, secret=secret)
    (session_dir / "stdout.jsonl").write_text(redact_secret(stdout, secret), encoding="utf-8")
    (session_dir / "stderr.txt").write_text(redact_secret(stderr, secret), encoding="utf-8")
    summary = {
        "mode": mode,
        "container": container,
        "timed_out": timed_out,
        "auth_rc": auth_rc,
        "error": error or None,
        "stdout_bytes": len(stdout.encode("utf-8")),
        "stderr_bytes": len(stderr.encode("utf-8")),
    }
    _write_json(session_dir / "summary.json", summary, secret=secret)
    return summary


def build_manifest(
    task: AcceptanceTask,
    *,
    run_id: str,
    mode: str,
    status: str,
    cfg: Config,
    container: str,
    task_dir: Path,
    started_at: str,
    finished_at: str,
    duration_seconds: float,
    files: list[dict[str, Any]],
    checks: list[Check],
    parsed: dict[str, Any],
    spend: dict[str, Any],
    error: str,
    session_rel: str,
    evidence_notes: list[str],
) -> dict[str, Any]:
    total_files = len(files)
    total_bytes = sum(_safe_int(f.get("size")) for f in files)
    manifest: dict[str, Any] = {
        "schema": "sahayak.acceptance.task.v1",
        "run_id": run_id,
        "mode": mode,
        "status": status,
        "task": {
            "number": task.number,
            "key": task.key,
            "title": task.title,
            "prompt": task.prompt,
            "toolsets": task.toolsets,
        },
        "image": cfg.image,
        "container": container,
        "model": cfg.model or None,
        "bridge_url": cfg.base_url,
        "worker_network": cfg.network,
        "research_proxy": cfg.research_proxy or None,
        "persistent_skills_dir": str(cfg.skills_dir) if cfg.skills_dir else None,
        "started_at": started_at,
        "finished_at": finished_at,
        "duration_seconds": round(duration_seconds, 3),
        "error": error or None,
        "validation": {
            "ok": all(c.ok for c in checks),
            "checks": [c.to_dict() for c in checks],
        },
        "hermes": {
            "exit_code": parsed.get("exit_code"),
            "requests_upper": parsed.get("requests_upper", 0),
            "tokens": parsed.get("tokens", {}),
            "tool_names": parsed.get("tool_names", []),
            "tool_errors": parsed.get("tool_errors", []),
            "frames": parsed.get("frames", 0),
            "final_text": parsed.get("final_text", ""),
        },
        "spend": spend,
        "files": files,
        "files_count": total_files,
        "files_bytes": total_bytes,
        "evidence_notes": evidence_notes,
        "session": {"dir": session_rel},
        "state": snap_state(task_dir),
    }
    if task.is_custom:
        # Contract for the Telegram runtime single-task mode: top-level ok/summary/
        # artifacts (absolute host paths)/spend. Existing spend is kept + flattened
        # delta keys for consumers that read spend["delta_requests"] directly.
        manifest["ok"] = status in {"completed", "dry-run"} and all(c.ok for c in checks)
        manifest["summary"] = str(parsed.get("final_text", ""))
        manifest["artifacts"] = [
            {
                "path": str((task_dir / entry["path"]).resolve()),
                "size": entry["size"],
                "sha256": entry["sha256"],
            }
            for entry in files
        ]
        delta = spend.get("delta")
        if isinstance(delta, dict):
            manifest["spend"] = {**spend, **delta}
    return manifest


# --------------------------------------------------------------------------------------
# Dry-run pipeline (host only: no docker, no model, no credential)
# --------------------------------------------------------------------------------------


def run_dry(cfg: Config, tasks: Sequence[AcceptanceTask], run_id: str) -> int:
    results_root = resolve_results_dir(cfg, "dry-run", run_id)
    results_root.mkdir(parents=True, exist_ok=True)
    started_at = _utc_now()
    ledger_before = read_ledger(cfg.ledger_path)
    summaries: list[dict[str, Any]] = []

    print(f"DRY RUN (no docker, no hermes, no credential) -> {results_root}")
    for task in tasks:
        t0 = time.monotonic()
        task_started = _utc_now()
        task_dir = results_root / task.folder
        task_dir.mkdir(parents=True, exist_ok=True)
        session_dir = results_root / SESSION_DIR_NAME / task.folder
        container = container_name(run_id, task.number)

        with tempfile.TemporaryDirectory(prefix=f"acc-dry-{task.key}-") as tmp:
            tmp_root = Path(tmp)
            workspace = tmp_root / "workspace"
            home_root = tmp_root / "hermes-home"
            write_placeholder_artifacts(task, workspace, home_root)
            files = collect_directory_artifacts(workspace, task_dir)
            files += copy_evidence_paths(task, home_root, task_dir)

        files.sort(key=lambda e: e["path"])
        parsed = parse_stream("")
        ok, checks = validate_task(task, task_dir, parsed=None)
        ledger_after = read_ledger(cfg.ledger_path)
        spend = spend_record(cfg.ledger_path, ledger_before, ledger_after)
        status = "dry-run" if ok else "failed"
        _session_artifacts(
            session_dir,
            task=task,
            cfg=cfg,
            container=container,
            copy_dest=task_dir,
            secret="",
            stdout=json.dumps({"type": "dry-run", "task": task.number, "note": "no hermes call"})
            + "\n",
            stderr="",
            timed_out=False,
            error="",
            mode="dry-run",
            auth_rc=None,
        )
        manifest = build_manifest(
            task,
            run_id=run_id,
            mode="dry-run",
            status=status,
            cfg=cfg,
            container=container,
            task_dir=task_dir,
            started_at=task_started,
            finished_at=_utc_now(),
            duration_seconds=time.monotonic() - t0,
            files=files,
            checks=checks,
            parsed=parsed,
            spend=spend,
            error="",
            session_rel=f"{SESSION_DIR_NAME}/{task.folder}",
            evidence_notes=[],
        )
        _write_json(task_dir / MANIFEST_NAME, manifest)
        summaries.append(
            {
                "number": task.number,
                "key": task.key,
                "title": task.title,
                "folder": task.folder,
                "status": status,
                "validation_ok": ok,
                "files_count": len(files),
                "files": [f["path"] for f in files],
                "delta_requests": spend["delta"].get("delta_requests"),
                "manifest": f"{task.folder}/{MANIFEST_NAME}",
            }
        )
        print(
            f"  task {task.number} [{task.key}] status={status} files={len(files)} "
            f"validation={'PASS' if ok else 'FAIL'} delta_requests=0"
        )
        for check in checks:
            if not check.ok:
                print(f"    FAILED CHECK {check.name}: {check.detail}")

    finished_at = _utc_now()
    ledger_after = read_ledger(cfg.ledger_path)
    summary: dict[str, Any] = {
        "schema": "sahayak.acceptance.summary.v1",
        "run_id": run_id,
        "mode": "dry-run",
        "results_dir": str(results_root),
        "image": cfg.image,
        "model": cfg.model or None,
        "bridge_url": cfg.base_url,
        "ledger": str(cfg.ledger_path),
        "started_at": started_at,
        "finished_at": finished_at,
        "tasks": summaries,
        "totals": {
            "tasks": len(summaries),
            "ok": sum(1 for s in summaries if s["status"] in {"dry-run", "completed"}),
            "failed": sum(1 for s in summaries if s["status"] == "failed"),
            "requests_from_ledger": 0,
            "requests_upper": 0,
        },
        "ledger_before": ledger_before.to_dict(),
        "ledger_after": ledger_after.to_dict(),
        "ledger_delta": ledger_delta(ledger_before, ledger_after),
    }
    _write_json(results_root / SUMMARY_NAME, summary)
    all_ok = all(s["status"] != "failed" for s in summaries)
    print(f"SUMMARY: {len(summaries)} task(s), {'PASS' if all_ok else 'FAIL'} -> {results_root}")
    return 0 if all_ok else 1


# --------------------------------------------------------------------------------------
# Live pipeline
# --------------------------------------------------------------------------------------


def _live_task_manifest_and_summary(
    *,
    task: AcceptanceTask,
    cfg: Config,
    run_id: str,
    container: str,
    task_dir: Path,
    started_at: str,
    t0: float,
    files: list[dict[str, Any]],
    checks: list[Check],
    parsed: dict[str, Any],
    spend: dict[str, Any],
    error: str,
    evidence_notes: list[str],
    status: str,
) -> dict[str, Any]:
    manifest = build_manifest(
        task,
        run_id=run_id,
        mode="live",
        status=status,
        cfg=cfg,
        container=container,
        task_dir=task_dir,
        started_at=started_at,
        finished_at=_utc_now(),
        duration_seconds=time.monotonic() - t0,
        files=files,
        checks=checks,
        parsed=parsed,
        spend=spend,
        error=error,
        session_rel=f"{SESSION_DIR_NAME}/{task.folder}",
        evidence_notes=evidence_notes,
    )
    _write_json(task_dir / MANIFEST_NAME, manifest)
    return {
        "number": task.number,
        "key": task.key,
        "title": task.title,
        "folder": task.folder,
        "status": status,
        "validation_ok": all(c.ok for c in checks),
        "files_count": len(files),
        "files": [f["path"] for f in files],
        "delta_requests": spend["delta"].get("delta_requests"),
        "manifest": f"{task.folder}/{MANIFEST_NAME}",
    }


def try_deterministic_workbook(container: str, *, runner: ProcessRunner = run_process) -> str:
    """Render ``state/workbook_spec.json`` inside the container without an LLM call.

    Runs after the worker session ends — including when the session died on
    its context window after writing the spec. The generator keeps an existing
    valid workbook and refuses invalid/unsafe specs. Returns an evidence note,
    or an empty string when nothing was attempted.
    """

    argv = [
        "docker",
        "exec",
        "-w",
        ARTIFACT_ROOT,
        container,
        "python3",
        WORKER_WORKBOOK_GENERATOR,
        f"/workspace/{STATE_DIR_NAME}/{STATE_WORKBOOK_SPEC_NAME}",
        "--if-missing",
    ]
    try:
        proc = runner(argv, timeout=WORKBOOK_RENDER_TIMEOUT)
    except (OSError, subprocess.SubprocessError):
        return "workbook_generator_unavailable"
    stdout = _as_text(proc.stdout).strip()
    stderr_text = _as_text(proc.stderr).strip()
    if proc.returncode != 0 and not stdout:
        lowered = (stdout + " " + stderr_text).casefold()
        if "no such file" in lowered or "can't open file" in lowered:
            return "workbook_generator_unavailable"
        return "workbook_generator_failed"
    payload: Any = None
    for line in reversed(stdout.splitlines()):
        line = line.strip()
        if not line:
            continue
        try:
            payload = json.loads(line)
        except ValueError:
            continue
        break
    if not isinstance(payload, dict):
        return "workbook_generator_no_result"
    status = str(payload.get("status") or "")
    if payload.get("ok") is True and status == "generated":
        return "deterministic_workbook_generated"
    if payload.get("ok") is True and status == "skipped":
        return "deterministic_workbook_skipped_existing_valid"
    if status == "invalid_spec":
        return "deterministic_workbook_invalid_spec"
    return f"workbook_generator_status_{status or 'unknown'}"


def run_live_task(
    cfg: Config,
    task: AcceptanceTask,
    results_root: Path,
    run_id: str,
    token: str,
    *,
    runner: ProcessRunner = run_process,
) -> dict[str, Any]:
    """Launch container -> one hermes session -> collect artifacts -> remove container."""
    t0 = time.monotonic()
    started_at = _utc_now()
    task_dir = results_root / task.folder
    task_dir.mkdir(parents=True, exist_ok=True)
    session_dir = results_root / SESSION_DIR_NAME / task.folder
    container = container_name(run_id, task.number)

    before = read_ledger(cfg.ledger_path)
    stdout = ""
    stderr = ""
    timed_out = False
    error = ""
    exit_code: int | None = None
    parsed: dict[str, Any] = parse_stream("")
    evidence_notes: list[str] = []
    status = "failed"
    files: list[dict[str, Any]] = []
    checks: list[Check] = []

    auth_rc: int | None = None
    session_attempted = False
    generator_ready = False
    # The container starts WITHOUT any token env. After start + readiness, the
    # proven credential step adds one manual api_key row to $HERMES_HOME/auth.json.
    # X_SCOPED_TOKEN is supplied through the docker CLI subprocess environment only
    # (`docker exec -e X_SCOPED_TOKEN`), never on argv; SAHAYAK_BRIDGE_TOKEN is
    # absent from the container env so load_pool cannot seed a token-less env row.
    auth_env = {k: v for k, v in os.environ.items() if k not in {BRIDGE_TOKEN_ENV, AUTH_TOKEN_ENV}}
    auth_env[AUTH_TOKEN_ENV] = token

    try:
        if cfg.verbose:
            print(f"  [task {task.number}] launching container {container} ({cfg.image})")
        proc = runner(start_container_argv(cfg, container), timeout=DOCKER_CMD_TIMEOUT)
        if proc.returncode != 0:
            error = f"docker run failed ({proc.returncode}): {_as_text(proc.stderr).strip()[-500:]}"
        elif not wait_for_container_ready(container, runner=runner):
            error = "container did not become ready (seed/marker timeout)"
        elif cfg.skills_dir is not None and not persistent_skills_ready(container, runner=runner):
            error = "persistent skills mount is not writable by container uid 10001"
        elif (
            cfg.seed_dir is not None
            and (
                seed_proc := runner(copy_seed_argv(container, cfg.seed_dir), timeout=COPY_TIMEOUT)
            ).returncode
            != 0
        ):
            error = (
                f"checkpoint seed copy failed ({seed_proc.returncode}): "
                f"{_as_text(seed_proc.stderr).strip()[-300:]}"
            )
        else:
            if Path(WORKBOOK_GENERATOR).is_file():
                # The checkpoint worker image predates the deterministic
                # generator; copy the shipped script in so both the worker and
                # the post-session hook can use it without an image rebuild.
                gen_dir = runner(ensure_generator_dir_argv(container), timeout=DOCKER_CMD_TIMEOUT)
                gen_cp = runner(copy_generator_argv(container), timeout=COPY_TIMEOUT)
                calc_cp = (
                    runner(copy_sheetcalc_argv(container), timeout=COPY_TIMEOUT)
                    if Path(WORKBOOK_SHEETCALC).is_file()
                    else gen_cp
                )
                generator_ready = (
                    gen_dir.returncode == 0 and gen_cp.returncode == 0 and calc_cp.returncode == 0
                )
                if not generator_ready:
                    evidence_notes.append("workbook_generator_copy_failed")
            else:
                evidence_notes.append("workbook_generator_missing_in_sandbox")
            auth_proc = runner(auth_add_argv(container), timeout=DOCKER_CMD_TIMEOUT, env=auth_env)
            auth_rc = auth_proc.returncode
            if auth_rc != 0:
                error = (
                    f"hermes auth add failed ({auth_rc}): "
                    f"{_as_text(auth_proc.stderr).strip()[-500:]}"
                )
            else:
                if _unattended_execution_enabled():
                    cfg_proc = runner(
                        worker_unattended_config_argv(
                            container,
                            cfg.research_proxy,
                            bridge_profile=cfg.network == DEFAULT_NETWORK,
                        ),
                        timeout=DOCKER_CMD_TIMEOUT,
                    )
                    if cfg_proc.returncode != 0:
                        error = (
                            f"worker unattended config failed ({cfg_proc.returncode}): "
                            f"{_as_text(cfg_proc.stderr).strip()[-500:]}"
                        )
                if not error:
                    exec_argv = exec_hermes_argv(cfg, container, task)
                if cfg.verbose:
                    print(f"  [task {task.number}] running hermes chat (timeout {cfg.timeout}s)")
                try:
                    session_attempted = True
                    proc = runner(exec_argv, timeout=cfg.timeout)
                    stdout = _as_text(proc.stdout)
                    stderr = _as_text(proc.stderr)
                    exit_code = proc.returncode
                    parsed = parse_stream(stdout)
                except subprocess.TimeoutExpired as exc:
                    timed_out = True
                    stdout = _decode_timeout(exc.stdout)
                    stderr = _decode_timeout(exc.stderr)
                    parsed = parse_stream(stdout)
                    error = f"hermes session timed out after {cfg.timeout}s"
                except (OSError, subprocess.SubprocessError) as exc:
                    error = f"hermes exec failed: {type(exc).__name__}: {exc}"

        # Deterministic, zero-LLM-call workbook rendering from the saved
        # state/workbook_spec.json (2026-12-22): runs after the worker session
        # ends — including after context exhaustion mid-artifact-generation.
        if session_attempted and generator_ready:
            try:
                book_note = try_deterministic_workbook(container, runner=runner)
                if book_note and book_note != "workbook_generator_unavailable":
                    evidence_notes.append(book_note)
            except Exception:  # non-gating post-processing
                evidence_notes.append("workbook_generator_error")

        # Always try to collect whatever is in the sandbox (even after timeout/partial run).
        try:
            cp_proc = runner(copy_workspace_argv(container, task_dir), timeout=COPY_TIMEOUT)
            if cp_proc.returncode != 0:
                error = (error + "; " if error else "") + (
                    f"docker cp failed ({cp_proc.returncode}): "
                    f"{_as_text(cp_proc.stderr).strip()[-300:]}"
                )
        except (OSError, subprocess.SubprocessError) as exc:
            error = (error + "; " if error else "") + f"docker cp failed: {type(exc).__name__}"

        prune_workspace_caches(task_dir)
        _, collected_notes = collect_container_evidence(container, task, task_dir, runner=runner)
        if collected_notes:
            evidence_notes.extend(collected_notes)
        files = scan_collected_files(task_dir)
        files.sort(key=lambda e: e["path"])
        ok, checks = validate_task(task, task_dir, parsed=parsed, seed_dir=cfg.seed_dir)
        session_ok = (
            not timed_out and not error and exit_code == 0 and parsed.get("exit_code") in (0, None)
        )
        turn_limit_recovered = (
            not timed_out
            and not error
            and not session_ok
            and _turn_limit_deliverable_recovery(
                exit_code=exit_code,
                parsed=parsed,
                max_turns=cfg.max_turns,
                validation_ok=ok,
                files=files,
            )
        )
        if turn_limit_recovered:
            status = "completed"
            evidence_notes.append("turn_limit_recovered_with_validated_artifacts")
            final_text = str(parsed.get("final_text", ""))
            if not final_text.strip() or any(
                marker in final_text.casefold() for marker in _TURN_LIMIT_SUMMARY_MARKERS
            ):
                parsed = {**parsed, "final_text": _deliverable_summary(task, files)}
        else:
            status = "completed" if (session_ok and ok) else "failed"
            if not session_ok and not error:
                error = f"hermes exited {exit_code} (result frame {parsed.get('exit_code')})"

    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        error = error or f"docker/process error: {type(exc).__name__}: {exc}"
    finally:
        remove_container(container, runner=runner)

    after = read_ledger(cfg.ledger_path)
    spend = spend_record(cfg.ledger_path, before, after)
    _session_artifacts(
        session_dir,
        task=task,
        cfg=cfg,
        container=container,
        copy_dest=task_dir,
        secret=token,
        stdout=stdout,
        stderr=stderr,
        timed_out=timed_out,
        error=redact_secret(error, token),
        mode="live",
        auth_rc=auth_rc,
    )
    summary = _live_task_manifest_and_summary(
        task=task,
        cfg=cfg,
        run_id=run_id,
        container=container,
        task_dir=task_dir,
        started_at=started_at,
        t0=t0,
        files=files,
        checks=checks,
        parsed=parsed,
        spend=spend,
        error=redact_secret(error, token),
        evidence_notes=evidence_notes,
        status=status,
    )
    delta = spend["delta"].get("delta_requests")
    print(
        f"  task {task.number} [{task.key}] status={status} files={len(files)} "
        f"validation={'PASS' if all(c.ok for c in checks) else 'FAIL'} "
        f"delta_requests={delta if delta is not None else 'n/a'} "
        f"req_upper={parsed.get('requests_upper', 0)}"
    )
    if error:
        print(f"    error: {redact_secret(error, token)[:240]}")
    return summary


def run_live(cfg: Config, tasks: Sequence[AcceptanceTask], run_id: str, token: str) -> int:
    results_root = resolve_results_dir(cfg, "live", run_id)
    results_root.mkdir(parents=True, exist_ok=True)
    started_at = _utc_now()
    ledger_start = read_ledger(cfg.ledger_path)

    print("=" * 78)
    print("SAHAYAK ACCEPTANCE RUN (live, ledgered inference)")
    print("=" * 78)
    print(f"  run id     : {run_id}")
    print(f"  image      : {cfg.image}")
    print(f"  model      : {cfg.model}")
    print(f"  bridge     : {cfg.base_url}")
    print(f"  ledger     : {cfg.ledger_path}")
    print(f"  token file : {cfg.token_file} (loaded; value never printed)")
    print(f"  results    : {results_root}")
    task_labels = ", ".join(t.folder if t.is_custom else str(t.number) for t in tasks)
    print(f"  tasks      : {task_labels}")
    print(
        f"  ledger now : used_requests={ledger_start.used_requests} "
        f"used_cost=${ledger_start.used_cost:.5f}"
    )

    summaries: list[dict[str, Any]] = []
    for task in tasks:
        summaries.append(run_live_task(cfg, task, results_root, run_id, token))

    finished_at = _utc_now()
    ledger_end = read_ledger(cfg.ledger_path)
    total_delta = ledger_delta(ledger_start, ledger_end)
    total_requests = sum(
        _safe_int(s.get("delta_requests")) for s in summaries if s.get("delta_requests") is not None
    )
    total_upper = sum(_safe_int(s.get("requests_upper")) for s in summaries)
    summary: dict[str, Any] = {
        "schema": "sahayak.acceptance.summary.v1",
        "run_id": run_id,
        "mode": "live",
        "results_dir": str(results_root),
        "image": cfg.image,
        "model": cfg.model,
        "bridge_url": cfg.base_url,
        "ledger": str(cfg.ledger_path),
        "started_at": started_at,
        "finished_at": finished_at,
        "tasks": summaries,
        "totals": {
            "tasks": len(summaries),
            "completed": sum(1 for s in summaries if s["status"] == "completed"),
            "failed": sum(1 for s in summaries if s["status"] != "completed"),
            "requests_from_ledger": total_delta.get("delta_requests")
            if total_delta.get("available")
            else None,
            "requests_sum_task_deltas": total_requests,
            "requests_upper": total_upper,
        },
        "ledger_before": ledger_start.to_dict(),
        "ledger_after": ledger_end.to_dict(),
        "ledger_delta": total_delta,
    }
    _write_json(results_root / SUMMARY_NAME, summary)
    completed = summary["totals"]["completed"]
    print("=" * 78)
    print(
        f"SUMMARY: {completed}/{len(summaries)} completed; "
        f"ledger requests delta={total_delta.get('delta_requests')} "
        f"(task-sum {total_requests}, stream upper {total_upper})"
    )
    print(f"results: {results_root}")
    print("=" * 78)
    return 0 if completed == len(summaries) else 1


# --------------------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------------------


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="run_acceptance.py",
        description=(
            "Execute the 7 Sahayak/Hermes acceptance tasks in disposable worker containers "
            "and collect artifacts/manifests on the host."
        ),
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=(
            "examples:\n"
            "  python run_acceptance.py --build-image\n"
            "  python run_acceptance.py --dry-run\n"
            "  python run_acceptance.py --dry-run --tasks 1,3,5 --results-dir results/check\n"
            "  python run_acceptance.py --model sahayak-qwen37-flash "
            "--token-file ../sprint/bridge_token_v7.txt\n"
            "  python run_acceptance.py --custom-prompt '...' --task-slug telegram-1 "
            "--results-dir out --token-file token.txt --model sahayak-qwen37-flash\n"
        ),
    )
    p.add_argument("--image", default=DEFAULT_IMAGE, help=f"worker image (default {DEFAULT_IMAGE})")
    p.add_argument(
        "--model", default=DEFAULT_MODEL, help="bridge model id (required for live runs)"
    )
    p.add_argument(
        "--bridge-url",
        default=DEFAULT_BRIDGE_URL,
        help=f"bridge base URL (default {DEFAULT_BRIDGE_URL}; /v1 appended if absent)",
    )
    p.add_argument(
        "--network",
        default=DEFAULT_NETWORK,
        choices=(DEFAULT_NETWORK, INTERNAL_NETWORK),
        help="worker network; the internal profile has no direct external egress",
    )
    p.add_argument(
        "--research-proxy",
        default="",
        help=f"controlled research egress (internal profile requires {INTERNAL_RESEARCH_PROXY})",
    )
    p.add_argument(
        "--skills-dir",
        type=Path,
        default=None,
        help="existing absolute host directory bind-mounted only at /opt/data/skills",
    )
    p.add_argument(
        "--token-file",
        type=Path,
        default=DEFAULT_TOKEN_FILE,
        help=f"file holding SAHAYAK_BRIDGE_TOKEN (default {DEFAULT_TOKEN_FILE})",
    )
    p.add_argument(
        "--ledger",
        type=Path,
        default=DEFAULT_LEDGER,
        help=f"bridge budget ledger JSON (default {DEFAULT_LEDGER})",
    )
    p.add_argument("--results-dir", type=Path, default=None, help="results directory")
    p.add_argument(
        "--context-dir",
        type=Path,
        default=DEFAULT_CONTEXT_DIR,
        help="extended-image build context (Dockerfile/requirements.txt)",
    )
    p.add_argument(
        "--timeout", type=int, default=DEFAULT_TIMEOUT, help="per-task hermes timeout (s)"
    )
    p.add_argument(
        "--max-turns",
        type=int,
        default=worker_max_turns(),
        help="hermes tool-round ceiling (env SAHAYAK_WORKER_MAX_TURNS, 16..240)",
    )
    p.add_argument("--reasoning", default=DEFAULT_REASONING)
    p.add_argument(
        "--tasks",
        default="",
        help="comma-separated task numbers 1-7 (default: all 7)",
    )
    p.add_argument(
        "--custom-prompt",
        default=None,
        help="run ONE task with this arbitrary prompt (requires --task-slug; Telegram runtime mode)",
    )
    p.add_argument(
        "--task-slug",
        default="",
        help="results subfolder name for --custom-prompt (single safe path component)",
    )
    p.add_argument(
        "--seed-dir",
        type=Path,
        default=None,
        help="host directory whose files seed /workspace before the resumed session",
    )
    p.add_argument(
        "--dry-run",
        action="store_true",
        help="skip docker/hermes, generate placeholder artifacts + manifests (plumbing test)",
    )
    p.add_argument(
        "--build-image",
        action="store_true",
        help="build the extended worker image (FROM hermes-worker:zk4417) and exit",
    )
    p.add_argument("-v", "--verbose", action="store_true")
    return p


def config_from_args(args: argparse.Namespace) -> Config:
    seed_dir = args.seed_dir.resolve() if args.seed_dir is not None else None
    if seed_dir is not None and not seed_dir.is_dir():
        raise ValueError("--seed-dir must be an existing directory")
    return Config(
        image=args.image,
        model=args.model,
        bridge_url=args.bridge_url,
        network=args.network,
        research_proxy=args.research_proxy.strip(),
        skills_dir=args.skills_dir,
        token_file=args.token_file,
        ledger_path=args.ledger,
        results_dir=args.results_dir,
        context_dir=args.context_dir,
        timeout=args.timeout,
        max_turns=args.max_turns,
        reasoning=args.reasoning,
        tasks=parse_task_selection(args.tasks),
        custom_prompt=args.custom_prompt,
        task_slug=args.task_slug,
        seed_dir=args.seed_dir,
        dry_run=bool(args.dry_run),
        verbose=bool(args.verbose),
    )


def _utf8_stdout() -> None:
    for stream in (sys.stdout, sys.stderr):
        reconfigure = getattr(stream, "reconfigure", None)
        if reconfigure is None:
            continue
        try:
            reconfigure(encoding="utf-8", errors="replace")
        except Exception:
            pass


def main(argv: list[str] | None = None) -> int:
    _utf8_stdout()
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        cfg = config_from_args(args)
        if cfg.custom_prompt is not None:
            if cfg.tasks:
                raise ValueError("--custom-prompt cannot be combined with --tasks")
            tasks = [make_custom_task(cfg.custom_prompt, cfg.task_slug)]
        else:
            if cfg.task_slug:
                raise ValueError("--task-slug requires --custom-prompt")
            tasks = select_tasks(cfg.tasks)
    except ValueError as exc:
        _config_error(f"ERROR: {exc}")
        return 2

    if args.build_image:
        try:
            proc = build_extended_image(cfg.context_dir, cfg.image)
        except ImageBuildError as exc:
            _config_error(f"ERROR: {exc}")
            return 1
        print(f"built {cfg.image} ({_as_text(proc.stdout).strip()[-200:] or 'ok'})")
        return 0

    run_id = new_run_id()
    cfg.run_id = run_id

    if cfg.dry_run:
        return run_dry(cfg, tasks, run_id)

    if not cfg.model:
        _config_error(
            "ERROR: --model is required for a live run (ledgered inference). "
            "Use --dry-run for offline plumbing checks."
        )
        return 2
    try:
        token = read_secret_file(cfg.token_file)
    except ValueError as exc:
        _config_error(
            f"ERROR: {exc}\n  Set --token-file to the SAHAYAK_BRIDGE_TOKEN file (never pass the "
            "token on the command line)."
        )
        return 2
    return run_live(cfg, tasks, run_id, token)


if __name__ == "__main__":
    raise SystemExit(main())
