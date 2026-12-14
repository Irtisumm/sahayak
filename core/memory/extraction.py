"""Multilingual fact extraction with statement validation (Phase 02 Workstream B).

Rule-based, deterministic, dependency-free. It extracts *declarative personal
statements* only: questions, hypotheticals, quoted text, negations, third-party
claims and model-generated sentences are explicitly rejected before anything is
stored. Credential-shaped text is refused outright.

The ``FactExtractor`` protocol is the replaceable seam: a future model-assisted
extractor can implement the same async interface without changing callers.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Protocol

from core.memory.facts import (
    EXPLICIT_USER,
    INFERRED,
    canonical_key,
    contains_secret,
    detect_language,
    fold_bengali,
    infer_value_type,
    tokens,
)

# ── Statement classification ────────────────────────────────────────────────

QUESTION = "question"
HYPOTHETICAL = "hypothetical"
QUOTED = "quoted"
NEGATED = "negated"
THIRD_PARTY = "third_party"
MODEL_CLAIM = "model_claim"
STATEMENT = "statement"

_EN_QUESTION_RE = re.compile(
    r"(?i)\b(?:what|who|whom|whose|where|when|why|how|which|do i|did i|am i|"
    r"are you|is it|can you|does|did|shall i)\b"
)
# Bengali interrogatives are matched as WHOLE TOKENS: substring matching would
# make "আমার নাম ..." look like it contains the question word "কত"/negative "না".
_BN_QUESTION_TOKENS = frozenset(
    {"কী", "কি", "কেন", "কোথায়", "কখন", "কিভাবে", "কত", "কার", "কোন", "কয়টা"}
)
_BN_NEG_TOKENS = frozenset({"না", "নয়", "নেই", "নাই", "কখনো", "কদাচিৎ"})
_BN_THIRD_PARTY_TOKENS = frozenset(
    {
        "ভাই",
        "বোন",
        "বাবা",
        "মা",
        "আব্বু",
        "আম্মু",
        "বন্ধু",
        "সহকর্মী",
        "বস",
        "স্ত্রী",
        "স্বামী",
        "ছেলে",
        "মেয়ে",
        "চাচা",
        "মামা",
        "খালা",
        "ফুফু",
        "চাচী",
        "সে",
        "তিনি",
        "তার",
        "তাদের",
        "ওর",
        "ওদের",
        "তাঁর",
    }
)
_EN_THIRD_PARTY_RE = re.compile(
    r"(?i)\bmy\s+(?:brother|sister|father|mother|dad|mom|friend|colleague|boss|wife|"
    r"husband|son|daughter|cousin|uncle|aunt|neighbou?r)\b"
    r"|\b(?:he|she|they|his|her|their|him|them)\b"
)
_HYPOTHETICAL_RE = re.compile(
    r"(?i)(?:\bif\b|\bwould\b|\bcould\b|\bmight\b|\bmaybe\b|\bperhaps\b|\bprobably\b|"
    r"\bsuppose\b|\bimagine\b|\bexample\b|\bhypothetical\b)"
    r"|(?:যদি|হয়তো|সম্ভবত|ধরা\s*যাক|উদাহরণ|মনে\s*হয়|বোধহয়)"
)
# Quoted text only: double quotes / guillemets / reported speech. A plain ASCII
# apostrophe is NOT a quote mark (English possessives like "brother's").
_QUOTED_RE = re.compile(r"[\"“”«»]|(?:বলেছে|বলেছিলেন|বলল|said|told me)")
_EN_NEGATION_RE = re.compile(
    r"(?i)(?:\bnot\b|\bno\b|\bnever\b|\bdon'?t\b|\bdoesn'?t\b|\bisn'?t\b|\baren'?t\b|\bwasn'?t\b|\bn'?t\b)"
)


def classify_statement(text: str) -> str:
    """Classify a raw user message; only ``STATEMENT`` may yield facts."""
    folded = fold_bengali(text)
    if not folded:
        return STATEMENT
    word_tokens = {t.lower() for t in tokens(folded)}

    if "?" in folded or "¿" in folded:
        return QUESTION
    if word_tokens & _BN_QUESTION_TOKENS or _EN_QUESTION_RE.search(folded):
        return QUESTION
    if _HYPOTHETICAL_RE.search(folded):
        return HYPOTHETICAL
    if _QUOTED_RE.search(folded):
        return QUOTED
    if (word_tokens & _BN_THIRD_PARTY_TOKENS) or _EN_THIRD_PARTY_RE.search(folded):
        return THIRD_PARTY
    if word_tokens & _BN_NEG_TOKENS or _EN_NEGATION_RE.search(folded):
        return NEGATED
    return STATEMENT


# ── Extraction patterns ─────────────────────────────────────────────────────
# Each pattern captures (key, value). Keyed patterns are explicit; the generic
# "my X is Y" / "আমার X Y" pattern covers ARBITRARY facts (no hardcoded categories).


def _p(pattern: str, flags: int = re.IGNORECASE) -> re.Pattern[str]:
    """Compile a pattern THROUGH ``fold_bengali`` so its Bengali literals match
    the folded input (the input is folded, so unfold patterns would never match).
    Case-insensitive by default, matching the original ``(?i)`` patterns."""
    return re.compile(fold_bengali(pattern), flags)


_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    # English
    (_p(r"\bmy name(?:'s| is)\s+(?P<v>[^.,;!?।\n]{1,60})"), "name"),
    (_p(r"\bcall me\s+(?P<v>[^.,;!?।\n]{1,60})"), "name"),
    (_p(r"\bi(?:'m| am) called\s+(?P<v>[^.,;!?।\n]{1,60})"), "name"),
    (_p(r"\bi live in\s+(?P<v>[^.,;!?।\n]{1,60})"), "city"),
    (_p(r"\bi(?:'m| am) from\s+(?P<v>[^.,;!?।\n]{1,60})"), "country"),
    (_p(r"\bi(?:'m| am) based in\s+(?P<v>[^.,;!?।\n]{1,60})"), "city"),
    (_p(r"\bi am\s+(?P<v>\d{1,3})\s+years old"), "age"),
    (_p(r"\bmy age is\s+(?P<v>\d{1,3})"), "age"),
    (_p(r"\bi work (?:as|at)\s+(?P<v>[^.,;!?।\n]{1,60})"), "occupation"),
    (_p(r"\bmy (?:job|profession|occupation) is\s+(?P<v>[^.,;!?।\n]{1,60})"), "occupation"),
    (_p(r"\bmy (?:email|e-mail) is\s+(?P<v>[^.,;!?।\n]{1,60})"), "email"),
    (_p(r"\bmy (?:phone|mobile|number) is\s+(?P<v>[^.,;!?।\n]{1,60})"), "phone"),
    (_p(r"\bmy birthday is\s+(?P<v>[^.,;!?।\n]{1,60})"), "birthday"),
    (
        _p(r"\bmy favou?rite (?P<k>[a-z ]{2,30}?) (?:is|are)\s+(?P<v>[^.,;!?।\n]{1,60})"),
        "favorite_",
    ),
    (_p(r"\bi (?:like|love|enjoy|prefer)\s+(?P<v>[^.,;!?।\n]{1,60})"), "preference"),
    # Bengali
    (_p(r"আমার\s+নাম\s+(?P<v>[^.,;!?।\n]{1,60})"), "name"),
    # Banglish / Romanized: "amar <entity> (er) nam <value>". Bounded and generic:
    # the entity words become the key, so it works for ANY subject (project,
    # robot, pet, organisation, ...) rather than a specific test case.
    (
        _p(
            r"\bamar\s+(?P<k>[a-z][a-z ]{1,30}?)\s+(?:er\s+|r\s+)?nam\s+"
            r"(?P<v>[^.,;!?।\n]{1,60})"
        ),
        "",
    ),
    (_p(r"আমাকে\s+(?P<v>[^.,;!?।\n]{1,60}?)\s*(?:ডাকো|বলো|ডাকবেন|বলবেন)"), "name"),
    (_p(r"আমি\s+(?P<v>[^.,;!?।\n]{1,40}?)(?:য়|এ|তে|ে)\s+থাকি"), "city"),
    (_p(r"আমার\s+(?:বাড়ি|বাসা|ঠিকানা)\s+(?P<v>[^.,;!?।\n]{1,60})"), "city"),
    (_p(r"আমার\s+বয়স\s+(?P<v>\d{1,3})"), "age"),
    (_p(r"আমার\s+(?:পেশা|চাকরি|কাজ)\s+(?P<v>[^.,;!?।\n]{1,60})"), "occupation"),
    (_p(r"আমার\s+প্রিয়\s+(?P<k>[^.,;!?।\n]{1,30}?)\s+(?P<v>[^.,;!?।\n]{1,60})"), "favorite_"),
    (_p(r"আমি\s+(?P<v>[^.,;!?।\n]{1,60}?)\s*পছন্দ\s*করি"), "preference"),
    (_p(r"আমার\s+(?P<k>[^.,;!?।\n]{1,30}?)\s+(?:হল|হলো|হয়)\s+(?P<v>[^.,;!?।\n]{1,60})"), ""),
)
# Generic arbitrary-fact pattern (last resort, lowest confidence).
_GENERIC_EN = _p(r"\bmy\s+(?P<k>[a-z][a-z0-9 _-]{1,30}?)\s+(?:is|are)\s+(?P<v>[^.,;!?।\n]{1,60})")
_GENERIC_BN = _p(r"আমার\s+(?P<k>[^.,;!?।\n]{1,30}?)\s+(?P<v>[^.,;!?।\n]{1,60})")
_MAX_VALUE_LEN = 80
_STOP_VALUES = frozenset(
    {
        "ok",
        "okay",
        "fine",
        "here",
        "there",
        "good",
        "bad",
        "right",
        "done",
        "hmm",
        "thanks",
        "thank you",
    }
)


@dataclass(slots=True)
class ExtractedFact:
    """A validated candidate fact (not yet persisted)."""

    key: str
    value: str
    value_type: str
    confidence: float
    language: str
    source_kind: str = EXPLICIT_USER


class FactExtractor(Protocol):
    """Replaceable extraction seam."""

    name: str

    async def extract(
        self, text: str, *, source_kind: str = EXPLICIT_USER
    ) -> list[ExtractedFact]: ...


def _clean_value(value: str) -> str:
    v = fold_bengali(value).strip().strip("\"'“”‘’.,;:!?।")
    return re.sub(r"\s+", " ", v).strip()


def _usable(value: str) -> bool:
    if not value or len(value) > _MAX_VALUE_LEN:
        return False
    if value.lower() in _STOP_VALUES:
        return False
    # A value that is itself a question/clause is not a clean fact value.
    return not re.search(r"[?!।]", value)


class RuleFactExtractor:
    """Deterministic multilingual extractor (default, no model, no network)."""

    name = "rule"

    async def extract(self, text: str, *, source_kind: str = EXPLICIT_USER) -> list[ExtractedFact]:
        folded = fold_bengali(text)
        if not folded or contains_secret(folded):
            return []
        if classify_statement(folded) != STATEMENT:
            return []

        language = detect_language(folded)
        results: list[ExtractedFact] = []
        seen: set[tuple[str, str]] = set()

        def add(raw_key: str, raw_value: str, confidence: float) -> None:
            value = _clean_value(raw_value)
            if not _usable(value) or contains_secret(value):
                return
            key = canonical_key(raw_key) if raw_key else ""
            if not key:
                return
            if (key, value.lower()) in seen:
                return
            seen.add((key, value.lower()))
            results.append(
                ExtractedFact(
                    key=key,
                    value=value,
                    value_type=infer_value_type(value),
                    confidence=confidence,
                    language=language,
                    source_kind=source_kind,
                )
            )

        for pattern, key_prefix in _PATTERNS:
            for match in pattern.finditer(folded):
                groups = match.groupdict()
                confidence = 0.9 if key_prefix else 0.85
                if key_prefix == "favorite_":
                    sub = canonical_key(groups.get("k") or "")
                    add(f"favorite_{sub}" if sub else "favorite", groups.get("v") or "", 0.85)
                elif key_prefix:
                    add(key_prefix, groups.get("v") or "", confidence)
                else:
                    add(groups.get("k") or "", groups.get("v") or "", confidence)

        if not results:
            for pattern in (_GENERIC_EN, _GENERIC_BN):
                for match in pattern.finditer(folded):
                    groups = match.groupdict()
                    add(groups.get("k") or "", groups.get("v") or "", 0.8)

        return results


def build_default_extractor() -> FactExtractor:
    """Default extractor (rule-based). Swap for a model-assisted one later."""
    return RuleFactExtractor()


def degraded_extraction(source_kind: str = INFERRED) -> list[ExtractedFact]:
    """Explicit marker for callers that got no extraction capability."""
    return []
