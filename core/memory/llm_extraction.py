"""Bounded, validated LLM-assisted fact extraction (Phase 02B Workstream D).

The deterministic :class:`RuleFactExtractor` stays the first and primary path: it
is free, instant and precise for simple statements. This module adds a *second*
pass for useful personal statements the rules cannot read - the main motivating
case being **Romanized Bengali** ("ami malaysia te thaki").

Every safeguard is enforced regardless of what the model returns:

- **Structured output only:** the reply must be a JSON object with a ``facts``
  list; anything else is discarded (never "best effort" parsed).
- **Statement gate:** the *source* text must classify as a statement, so questions,
  quotations, hypotheticals and third-party claims are never stored - no matter
  what the model says.
- **Secret refusal:** credential-shaped keys/values are dropped.
- **Bounded:** hard timeout, single attempt, no retries; any error/timeout/absent
  model yields ``[]`` (honest fallback to the rule result).
- **Never inside a DB transaction:** only pure text in/out here; the caller is
  responsible for invoking it outside a write transaction.
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import Any, Protocol

import structlog

from core.memory.extraction import (
    STATEMENT,
    ExtractedFact,
    build_default_extractor,
    classify_statement,
)
from core.memory.facts import (
    EXPLICIT_USER,
    INFERRED,
    canonical_key,
    contains_secret,
    detect_language,
    fold_bengali,
    infer_value_type,
)

log = structlog.get_logger("core.memory.llm_extraction")

DEFAULT_TIMEOUT_SECONDS = 30.0
_MAX_FACTS = 5
_MAX_VALUE_LEN = 80

_EXTRACTION_PROMPT = (
    "You extract personal facts a user states about THEMSELVES. Reply with ONLY a JSON object:\n"
    '{"facts":[{"key":"<short snake_case key>","value":"<short value>","confidence":0.0-1.0}]}\n'
    "Rules:\n"
    "- Only explicit statements about the user (e.g. 'ami Malaysia te thaki' -> city=Malaysia).\n"
    "- Romanized Bengali, Bengali and English are all valid input.\n"
    "- NEVER extract questions, hypotheticals, quotes, or facts about other people.\n"
    "- NEVER extract passwords, PINs, OTPs, API keys, tokens or similar secrets.\n"
    '- If there is no such fact, reply {"facts":[]}.\n'
    "- No prose, no markdown, JSON only."
)

# First-person markers: only bother the model when the user talks about themselves.
_PERSONAL_RE = re.compile(
    r"(?i)(?:\b(?:i|i'm|im|my|me|mine)\b)|(?:আমি|আমার|আমাকে|নিজের)|(?:amar|ami|amake|amader)"
)
_ROMANIZED_RE = re.compile(r"(?i)\b(?:thaki|pesha|pochonder|prokolp|bhasha|shikhchi|khabar|nam)\b")


class _LLM(Protocol):
    async def complete(
        self, alias: Any, messages: list[dict[str, Any]], *, mode_override: str | None = None
    ) -> Any: ...


def looks_like_personal_statement(text: str) -> bool:
    """Cheap gate: only first-person statements are worth an LLM pass."""
    folded = fold_bengali(text)
    return bool(_PERSONAL_RE.search(folded) or _ROMANIZED_RE.search(folded))


def wants_llm_pass(text: str, rule_facts: list[ExtractedFact]) -> bool:
    """Run the model only when the rules found nothing AND it is a statement."""
    if rule_facts:
        return False
    if classify_statement(text) != STATEMENT:
        return False
    return looks_like_personal_statement(text)


def parse_extraction_json(raw: str, source_text: str) -> list[ExtractedFact]:
    """Validate a model reply into facts. Returns [] on any problem (fail-closed)."""
    if not raw or not raw.strip():
        return []
    candidate = raw.strip()
    # Tolerate a fenced block but never arbitrary prose.
    fence = re.search(r"```(?:json)?\s*(.*?)```", candidate, re.DOTALL)
    if fence:
        candidate = fence.group(1).strip()
    start = candidate.find("{")
    if start < 0:
        return []
    try:
        parsed = json.loads(candidate[start:])
    except json.JSONDecodeError:
        return []
    if not isinstance(parsed, dict):
        return []
    items = parsed.get("facts")
    if not isinstance(items, list):
        return []
    # The SOURCE must still be a statement, whatever the model claimed.
    if classify_statement(source_text) != STATEMENT:
        return []

    language = detect_language(source_text)
    out: list[ExtractedFact] = []
    seen: set[tuple[str, str]] = set()
    for item in items[:_MAX_FACTS]:
        if not isinstance(item, dict):
            continue
        key = str(item.get("key") or "").strip()
        value = fold_bengali(str(item.get("value") or "")).strip()
        if not key or not value or len(value) > _MAX_VALUE_LEN:
            continue
        if contains_secret(key) or contains_secret(value) or contains_secret(source_text):
            log.info("llm_extraction.refused_secret")
            continue
        canon = canonical_key(key)
        if not canon or (canon, value.lower()) in seen:
            continue
        seen.add((canon, value.lower()))
        try:
            confidence = float(item.get("confidence", 0.6))
        except (TypeError, ValueError):
            confidence = 0.6
        # Model-proposed facts are never treated as fully certain.
        confidence = max(0.3, min(0.75, confidence))
        out.append(
            ExtractedFact(
                key=canon,
                value=value,
                value_type=infer_value_type(value),
                confidence=confidence,
                language=language,
                # Model-ASSISTED, not user-explicit: the store refuses an inferred
                # claim that would overwrite an explicit fact, so a delayed LLM pass
                # can never clobber a newer correction or resurrect a forgotten key.
                source_kind=INFERRED,
            )
        )
    return out


async def extract_with_llm(
    llm: _LLM, text: str, *, alias: str = "smart", timeout_seconds: float = DEFAULT_TIMEOUT_SECONDS
) -> list[ExtractedFact]:
    """One bounded LLM attempt; [] on timeout/error/invalid output/absent model."""
    messages = [
        {"role": "system", "content": _EXTRACTION_PROMPT},
        {"role": "user", "content": fold_bengali(text)},
    ]
    try:
        result = await asyncio.wait_for(llm.complete(alias, messages), timeout=timeout_seconds)
    except TimeoutError:
        log.warning("llm_extraction.timeout")
        return []
    except Exception as exc:
        log.warning("llm_extraction.failed", error=type(exc).__name__)
        return []
    raw = getattr(result, "text", None)
    if not isinstance(raw, str):
        return []
    return parse_extraction_json(raw, text)


class LLMAssistedExtractor:
    """Rules first; a single bounded LLM pass only when the rules come up empty."""

    name = "rules+llm"

    def __init__(
        self, llm: _LLM, *, alias: str = "smart", timeout: float = DEFAULT_TIMEOUT_SECONDS
    ) -> None:
        self.llm = llm
        self.alias = alias
        self.timeout = timeout
        self.rules = build_default_extractor()

    async def extract(self, text: str, *, source_kind: str = EXPLICIT_USER) -> list[ExtractedFact]:
        rule_facts = await self.rules.extract(text, source_kind=source_kind)
        if not wants_llm_pass(text, rule_facts):
            return rule_facts
        return await extract_with_llm(
            self.llm, text, alias=self.alias, timeout_seconds=self.timeout
        )
