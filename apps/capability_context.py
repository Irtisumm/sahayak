"""Truthful capability context for Sahayak's chat and task-routing prompts.

This module is a small, deterministic description of what Sahayak currently
supports. It is meant to be rendered into a system/classifier prompt so the
model describes real capabilities and does not invent unavailable ones.

Design rules:

- **Truthful only:** every available item names the existing code/config that
  provides it; unavailable items stay explicit with the reason and the
  approval/configuration boundary.
- **No false negatives:** file creation is a real Hermes worker capability, so
  the renderer never emits a generic "cannot create files" limitation.
- **No false positives:** browser automation, external account creation and
  unapproved deployment are marked unavailable. No browser driver exists yet
  (see ``docs/phase07/BROWSER_GAP.md``).
- **No per-request or per-person text:** the context describes capability
  classes only, never a specific owner request, entity or memory fact.
- **Pure and offline:** no network, database, filesystem reads, environment
  reads or side effects. Importing this module is always safe.
- **Bilingual:** :func:`render_capability_context` renders Bengali (default)
  or English from the same :class:`Capability` data.

``build_capability_context`` and ``render_capability_context`` are the public
entry points; the lead wires them into ``apps/hermes_integration.py`` (see
``docs/phase07/HERMES_CONTEXT_GAP.md``).
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

CAPABILITY_CONTEXT_HEADER = "[Capabilities]"
CAPABILITY_CONTEXT_HEADER_BN = "[সহায়কের সক্ষমতা]"

_DEFAULT_LANGUAGE = "bn"


@dataclass(frozen=True, slots=True)
class Capability:
    """One truthful capability statement.

    ``evidence`` names the implementing code or configuration; ``limitation``
    records the real boundary so the prompt cannot overstate the capability.
    """

    name: str
    available: bool
    evidence: str = ""
    limitation: str = ""


# ── capability data ─────────────────────────────────────────────────────────

_CAPABILITIES: tuple[Capability, ...] = (
    # Supported paths.
    Capability(
        name="chat",
        available=True,
        evidence=(
            "apps/hermes_integration.py::HermesIntegration.smart_reply; prompts/chat_system.yaml"
        ),
        limitation=(
            "ordinary conversation and direct replies in Bengali, English or "
            "Banglish; research/current claims still require real retrieval"
        ),
    ),
    Capability(
        name="calculator",
        available=True,
        evidence=(
            "core/tools/builtin.py::calculator; core/tools/policy.py::_ENABLED_TOOLS; "
            "core/tools/registry.py::build_default_registry"
        ),
        limitation=(
            "restricted arithmetic through the policy-enabled calculator tool; "
            "arbitrary code execution (run_code) is policy-disabled"
        ),
    ),
    Capability(
        name="memory",
        available=True,
        evidence=(
            "apps/hermes_integration.py::_memory_context; apps/memory.py; "
            "apps/memory_v2.py; core/memory_readonly.py"
        ),
        limitation=(
            "owner-scoped profile, past-memory and recent-conversation recall; "
            "read-only during routing; secrets are filtered"
        ),
    ),
    Capability(
        name="web_search",
        available=True,
        evidence=(
            "core/tools/builtin.py::web_search; core/tools/policy.py::_ENABLED_TOOLS; "
            "core/tools/registry.py::ToolRegistry.protocol_prompt"
        ),
        limitation=(
            "one focused live web search with real source attribution through the "
            "lightweight tool loop; no page rendering or form filling"
        ),
    ),
    Capability(
        name="hermes_file",
        available=True,
        evidence=(
            "deploy/phase05-acceptance/run_acceptance.py::DEFAULT_TOOLSETS "
            "('file,terminal,skills'); apps/agent_tasks.py::_run_subprocess"
        ),
        limitation=(
            "creates, edits and verifies files inside the isolated Hermes worker "
            "workspace (/workspace); requires the configured acceptance runner"
        ),
    ),
    Capability(
        name="hermes_terminal",
        available=True,
        evidence=(
            "deploy/phase05-acceptance/run_acceptance.py::DEFAULT_TOOLSETS "
            "('file,terminal,skills'); apps/agent_tasks.py::TASK_RUNTIME_GUARD"
        ),
        limitation=(
            "bounded terminal commands inside the isolated Hermes worker "
            "container; writes outside /workspace are forbidden; requires the "
            "configured acceptance runner"
        ),
    ),
    Capability(
        name="hermes_research",
        available=True,
        evidence=(
            "deploy/phase05-acceptance/run_acceptance.py (research task, "
            "research_proxy_flags); apps/agent_tasks.py::TASK_RUNTIME_GUARD; "
            "core/hermes_runtime/railway_sandbox.py"
        ),
        limitation=(
            "multi-step web research with real retrieval and full source URLs; "
            "failed, empty or blocked pages are not valid sources; a partial "
            "result is labeled honestly"
        ),
    ),
    Capability(
        name="hermes_browser",
        available=False,
        evidence=(
            "apps/browser_contract.py::BROWSER_DRIVER_AVAILABLE (False); "
            "apps/browser_runtime.py (adapter not wired); "
            "docs/reports/PRODUCTION_READINESS_REPORT_20261222.md (historical worker smoke only)"
        ),
        limitation=(
            "the historical worker-browser smoke is not evidence of a currently "
            "configured callable browser path; this application's browser driver "
            "remains unwired and no authenticated session is connected. CAPTCHA/access "
            "challenges must be reported "
            "and handed to an authorized human; bypass is forbidden"
        ),
    ),
    Capability(
        name="hermes_pdf",
        available=True,
        evidence=(
            "deploy/phase05-acceptance/run_acceptance.py::PROMPT_3 and "
            "_check_pdf_structure; apps/agent_tasks.py"
        ),
        limitation=(
            "generates and validates a PDF deliverable in the Hermes worker and "
            "delivers the verified file to the owner; requires the configured "
            "acceptance runner"
        ),
    ),
    Capability(
        name="hermes_xlsx",
        available=True,
        evidence=(
            "deploy/phase05-acceptance/run_acceptance.py::PROMPT_4 and "
            "_xlsx_parts; apps/agent_tasks.py"
        ),
        limitation=(
            "generates and validates an Excel .xlsx deliverable in the Hermes "
            "worker and delivers the verified file to the owner; requires the "
            "configured acceptance runner"
        ),
    ),
    Capability(
        name="hermes_document_delivery",
        available=True,
        evidence=(
            "apps/agent_tasks.py (manifest verification + Telegram outbox); "
            "apps/deliver_artifact.py; core/channels/telegram.py::send_document"
        ),
        limitation=(
            "delivers generated documents and artifacts to the owner through the "
            "existing verified Telegram outbox path"
        ),
    ),
    Capability(
        name="scheduling",
        available=True,
        evidence=(
            "apps/scheduler_lite.py; core/scheduler/engine.py; apps/run_lite.py "
            "(SAHAYAK_SCHEDULER_ENABLED); core/config.py"
        ),
        limitation=(
            "owner schedules and reminders through the durable event queue; "
            "requires SAHAYAK_SCHEDULER_ENABLED and OWNER_TELEGRAM_ID"
        ),
    ),
    # Explicitly unavailable paths.
    Capability(
        name="browser_automation",
        available=False,
        evidence=(
            "apps/browser_contract.py::BROWSER_DRIVER_AVAILABLE (False); "
            "apps/browser_runtime.py::probe_runtime"
        ),
        limitation=(
            "the app process has no direct browser driver; use the Hermes "
            "worker's hermes_browser capability instead. The app-side contract "
            "is dry-run only and does not navigate or submit forms. CAPTCHA "
            "and access-control bypass are forbidden."
        ),
    ),
    Capability(
        name="external_account_creation",
        available=False,
        evidence=(
            "docs/phase07/SAHAYAK_MASTER_PLAN.md section 3; "
            "apps/browser_contract.py::requires_approval; "
            "docs/phase07/BROWSER_GAP.md"
        ),
        limitation=(
            "creating external accounts or submitting external forms requires "
            "explicit owner approval on a supported surface; never automatic"
        ),
    ),
    Capability(
        name="unapproved_deployment",
        available=False,
        evidence=(
            "apps/website_publishing.py (Beacon disabled unless explicitly "
            "enabled); docs/phase07/SAHAYAK_MASTER_PLAN.md section 3; "
            "apps/browser_contract.py::requires_approval"
        ),
        limitation=(
            "publishing or deploying requires explicit owner approval and a "
            "configured target; publication stays disabled unless explicitly "
            "enabled"
        ),
    ),
    Capability(
        name="provider_administration",
        available=False,
        evidence=(
            "apps/provider_commands.py (owner-only /provider commands); "
            "apps/provider_admin.py (candidate, validation, approval, selection); "
            "apps/capability_admin.py (hash-bound approval); "
            "scripts/sahayak_secret.py (operator credential vault CLI); "
            "docs/reports/ (controlled Provider A/B fixture verification)"
        ),
        limitation=(
            "unavailable by default: owner-only /provider commands exist in code, but "
            "live onboarding requires a configured MASTER_ENCRYPTION_KEY, approved "
            "pricing metadata and an approved endpoint resolver; no live third-party "
            "provider was validated and the Hermes worker bridge route does not consult "
            "dynamic provider selection"
        ),
    ),
    Capability(
        name="integration_administration",
        available=False,
        evidence=(
            "core/tools/integration_registry.py (injected store/transport required); "
            "core/mcp_client.py (injected transport required); "
            "apps/capability_admin.py (approval service not wired into runtime)"
        ),
        limitation=(
            "unavailable — REST and remote MCP configuration can be prepared only in "
            "isolated tests; no persistent owner-facing runtime integration is enabled"
        ),
    ),
)


# ── localized rendering ─────────────────────────────────────────────────────

_DESC_BN: dict[str, str] = {
    "chat": (
        "সাধারণ কথোপকথন ও সরাসরি উত্তর (বাংলা, ইংরেজি বা Banglish); গবেষণা বা বর্তমান তথ্যের দাবি বাস্তব যাচাই ছাড়া নয়"
    ),
    "calculator": (
        "নীতিমালায় সক্রিয় calculator টুল দিয়ে সীমিত গাণিতিক হিসাব; "
        "নির্বিচ্ছিন্ন কোড চালানো (run_code) নীতিমালায় নিষ্ক্রিয়"
    ),
    "memory": (
        "মালিক-সীমাবদ্ধ প্রোফাইল, আগের মেমোরি ও সাম্প্রতিক কথোপকথন স্মরণ; "
        "রাউটিংয়ের সময় শুধু পড়া হয় এবং গোপন তথ্য বাদ দেওয়া হয়"
    ),
    "web_search": (
        "হালকা টুল লুপে একটি নির্দিষ্ট লাইভ ওয়েব সার্চ ও বাস্তব সোর্স উল্লেখ; পেজ রেন্ডার করা বা ফর্ম পূরণ করা হয় না"
    ),
    "hermes_file": (
        "বিচ্ছিন্ন Hermes worker workspace (/workspace)-এ ফাইল তৈরি, সম্পাদনা ও "
        "যাচাই; কনফিগার করা acceptance runner থাকা প্রয়োজন"
    ),
    "hermes_terminal": (
        "বিচ্ছিন্ন Hermes worker কনটেইনারে সীমিত টার্মিনাল কমান্ড; "
        "/workspace-এর বাইরে লেখা নিষিদ্ধ; কনফিগার করা acceptance runner থাকা প্রয়োজন"
    ),
    "hermes_research": (
        "বাস্তব retrieval ও সম্পূর্ণ সোর্স URL সহ বহু-ধাপ ওয়েব গবেষণা; "
        "ব্যর্থ, খালি বা ব্লকড পেজ সোর্স হিসেবে গণ্য হয় না; অসম্পূর্ণ ফলাফল সৎভাবে জানানো হয়"
    ),
    "hermes_browser": (
        "উপলব্ধ নয় — বর্তমান worker-এ ব্রাউজার driver নিশ্চিতভাবে wired নয়; "
        "পুরোনো smoke-test live capability প্রমাণ করে না। CAPTCHA বা access challenge হলে "
        "উৎসকে unavailable চিহ্নিত করে অনুমোদিত মানব সহায়তা চাইতে হবে; bypass নিষিদ্ধ"
    ),
    "hermes_pdf": (
        "Hermes worker-এ PDF তৈরি ও যাচাই করে যাচাইকৃত ফাইল মালিকের কাছে পাঠানো; "
        "কনফিগার করা acceptance runner থাকা প্রয়োজন"
    ),
    "hermes_xlsx": (
        "Hermes worker-এ Excel .xlsx তৈরি ও যাচাই করে যাচাইকৃত ফাইল মালিকের কাছে পাঠানো; "
        "কনফিগার করা acceptance runner থাকা প্রয়োজন"
    ),
    "hermes_document_delivery": (
        "তৈরি করা নথি ও artifact বিদ্যমান যাচাইকৃত Telegram outbox পথে মালিকের কাছে পাঠানো"
    ),
    "scheduling": (
        "ডিউরেবল event queue-এর মাধ্যমে মালিকের শিডিউল ও রিমাইন্ডার; "
        "SAHAYAK_SCHEDULER_ENABLED ও OWNER_TELEGRAM_ID থাকা প্রয়োজন"
    ),
    "browser_automation": (
        "উপলব্ধ নয় — কোনো ধারণকৃত ব্রাউজার ড্রাইভার সংযুক্ত নেই; "
        "browser contract শুধু dry-run ও নেভিগেশন, পেজ পরিদর্শন, ডেটা সংগ্রহ বা ফর্ম পূরণ করে না; "
        "browser/computer_use টুল নীতিমালায় নিষিদ্ধ"
    ),
    "external_account_creation": (
        "উপলব্ধ নয় — বাহ্যিক অ্যাকাউন্ট তৈরি বা ফর্ম জমা দিতে সমর্থিত সারফেসে "
        "মালিকের স্পষ্ট অনুমোদন লাগে; কখনো স্বয়ংক্রিয় নয়"
    ),
    "unapproved_deployment": (
        "উপলব্ধ নয় — প্রকাশ বা ডিপ্লয়ের জন্য মালিকের স্পষ্ট অনুমোদন ও "
        "কনফিগার করা লক্ষ্য লাগে; স্পষ্টভাবে সক্রিয় না হলে প্রকাশ বন্ধ থাকে"
    ),
    "provider_administration": (
        "ডিফল্টভাবে উপলব্ধ নয় — owner-only /provider কমান্ড কোডে আছে, তবে লাইভ "
        "onboarding-এর জন্য MASTER_ENCRYPTION_KEY, অনুমোদিত pricing ও endpoint "
        "resolver প্রয়োজন; কোনো লাইভ তৃতীয় পক্ষের provider যাচাই করা হয়নি এবং "
        "Hermes worker bridge আলাদা static রুট ব্যবহার করে"
    ),
    "integration_administration": (
        "উপলব্ধ নয় — REST ও remote MCP কনফিগারেশন durable owner runtime-এ "
        "যুক্ত নয়; network execution বন্ধ রাখা হয়েছে"
    ),
}

_DESC_EN: dict[str, str] = {
    "chat": (
        "ordinary conversation and direct replies in Bengali, English or Banglish; "
        "research or current-information claims still require real retrieval"
    ),
    "calculator": (
        "restricted arithmetic through the policy-enabled calculator tool; "
        "arbitrary code execution (run_code) is policy-disabled"
    ),
    "memory": (
        "owner-scoped profile, past-memory and recent-conversation recall; "
        "read-only during routing with secrets filtered"
    ),
    "web_search": (
        "one focused live web search with real source attribution through the "
        "lightweight tool loop; no page rendering or form filling"
    ),
    "hermes_file": (
        "create, edit and verify files inside the isolated Hermes worker "
        "workspace (/workspace); requires the configured acceptance runner"
    ),
    "hermes_terminal": (
        "bounded terminal commands inside the isolated Hermes worker container; "
        "writes outside /workspace are forbidden; requires the configured "
        "acceptance runner"
    ),
    "hermes_research": (
        "multi-step web research with real retrieval and full source URLs; "
        "failed, empty or blocked pages are not valid sources; a partial result "
        "is labeled honestly"
    ),
    "hermes_browser": (
        "unavailable — historical worker-browser smoke does not prove a currently "
        "configured callable runtime; no app-side driver or authenticated session is "
        "wired. CAPTCHA/access challenges require authorized human handoff; bypass is forbidden"
    ),
    "hermes_pdf": (
        "generate and validate a PDF deliverable in the Hermes worker and deliver "
        "the verified file to the owner; requires the configured acceptance runner"
    ),
    "hermes_xlsx": (
        "generate and validate an Excel .xlsx deliverable in the Hermes worker and "
        "deliver the verified file to the owner; requires the configured "
        "acceptance runner"
    ),
    "hermes_document_delivery": (
        "deliver generated documents and artifacts to the owner through the "
        "existing verified Telegram outbox path"
    ),
    "scheduling": (
        "owner schedules and reminders through the durable event queue; requires "
        "SAHAYAK_SCHEDULER_ENABLED and OWNER_TELEGRAM_ID"
    ),
    "browser_automation": (
        "unavailable — no contained browser driver is connected; the browser "
        "contract is dry-run only and does not navigate, inspect pages, extract "
        "data or fill forms; browser/computer_use tools are forbidden by policy"
    ),
    "external_account_creation": (
        "unavailable — creating external accounts or submitting forms requires "
        "explicit owner approval on a supported surface, never automatic"
    ),
    "unapproved_deployment": (
        "unavailable — publishing or deploying requires explicit owner approval "
        "and a configured target; publication stays disabled unless explicitly "
        "enabled"
    ),
    "provider_administration": (
        "unavailable by default — owner-only /provider commands exist in code, but "
        "live onboarding needs a configured MASTER_ENCRYPTION_KEY, approved pricing "
        "and endpoint resolver; no live third-party provider was validated and the "
        "Hermes worker bridge route does not consult dynamic provider selection"
    ),
    "integration_administration": (
        "unavailable — REST and remote MCP configuration are not connected to a "
        "persistent owner-facing runtime; network execution remains disabled"
    ),
}

_LABELS: dict[str, dict[str, str]] = {
    "bn": {
        "header": CAPABILITY_CONTEXT_HEADER_BN,
        "available": "এখন উপলব্ধ:",
        "unavailable": "উপলব্ধ নয় (এগুলো দাবি করা যাবে না):",
        "intro": "নিচের তালিকা অনুযায়ী সত্যিকারের সক্ষমতা জানাও; অনুপলব্ধ কিছু দাবি করো না।",
        "unknown": "অতিরিক্ত সক্ষমতা",
        "desc": "বিবরণ নেই",
        "limit": "সীমাবদ্ধতা",
    },
    "en": {
        "header": CAPABILITY_CONTEXT_HEADER,
        "available": "Available now:",
        "unavailable": "Unavailable (do not claim these):",
        "intro": ("Describe only these real capabilities; never claim an unavailable capability."),
        "unknown": "additional capability",
        "desc": "no description",
        "limit": "limitation",
    },
}


def normalize_language(language: object) -> str:
    """Map ``language`` to ``"bn"`` or ``"en"``; unknown values default to Bengali."""
    text = str(language or "").strip().casefold().replace("_", "-")
    if text.startswith("en") or text in {"english", "eng"}:
        return "en"
    return _DEFAULT_LANGUAGE


# ── public API ──────────────────────────────────────────────────────────────


def build_capability_context() -> tuple[Capability, ...]:
    """Return the current truthful capability list (available and unavailable)."""
    return _CAPABILITIES


def render_capability_context(
    language: str = "bn",
    *,
    capabilities: Iterable[Capability] | None = None,
) -> str:
    """Render the capability context in Bengali (default) or English.

    ``capabilities`` defaults to :func:`build_capability_context`; passing an
    explicit sequence lets a caller override availability at wiring time
    without changing this module. Unknown capability names fall back to their
    ``limitation`` (or a generic label) so custom entries remain truthful.
    """
    lang = normalize_language(language)
    labels = _LABELS[lang]
    descriptions = _DESC_BN if lang == "bn" else _DESC_EN
    items = tuple(_CAPABILITIES if capabilities is None else capabilities)

    available = [item for item in items if item.available]
    unavailable = [item for item in items if not item.available]

    def _line(item: Capability) -> str:
        description = descriptions.get(item.name)
        if description is None:
            description = (item.limitation or item.evidence or "").strip() or labels["desc"]
        return f"- {item.name}: {description}"

    lines: list[str] = [labels["header"], labels["intro"]]
    lines.append(labels["available"])
    if available:
        lines.extend(_line(item) for item in available)
    else:
        lines.append("- none")
    lines.append(labels["unavailable"])
    if unavailable:
        lines.extend(_line(item) for item in unavailable)
    else:
        lines.append("- none")
    return "\n".join(lines).strip()


__all__ = [
    "CAPABILITY_CONTEXT_HEADER",
    "CAPABILITY_CONTEXT_HEADER_BN",
    "Capability",
    "build_capability_context",
    "normalize_language",
    "render_capability_context",
]
