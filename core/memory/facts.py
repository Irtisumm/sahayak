"""Structured fact primitives for the Phase 02 intelligent memory layer.

Pure, dependency-free helpers: canonical keys + cross-language aliases, value
typing, language detection, dedupe hashing, and sensitive-data detection.

Nothing here touches the database or the network, so it is safe to unit-test in
isolation and to call from any layer.
"""

from __future__ import annotations

import hashlib
import re
import unicodedata
from dataclasses import dataclass

# ── Fact status / source kinds ──────────────────────────────────────────────

ACTIVE = "active"
SUPERSEDED = "superseded"
FORGOTTEN = "forgotten"
EXPIRED = "expired"
ALL_STATUSES = frozenset({ACTIVE, SUPERSEDED, FORGOTTEN, EXPIRED})

EXPLICIT_USER = "explicit_user"
INFERRED = "inferred"

# ── Bengali folding (mirrors core.agent.executor.fold_bengali without importing it) ──

_NUKTA_FOLDS = {
    "\u09af\u09bc": "\u09df",  # য + ়  -> য়
    "\u09a1\u09bc": "\u09dc",  # ড + ়  -> ড়
    "\u09a2\u09bc": "\u09dd",  # ঢ + ়  -> ঢ়
}
_ZW_RE = re.compile("[\u200b\u200c\u200d\ufeff]")
_TOKEN_RE = re.compile(r"[A-Za-z0-9]+|[\u0980-\u09ff]+")


def fold_bengali(text: str) -> str:
    """NFC + explicit nukta folding + zero-width strip + whitespace collapse."""
    folded = _ZW_RE.sub("", text)
    folded = unicodedata.normalize("NFC", folded)
    for base, composed in _NUKTA_FOLDS.items():
        folded = folded.replace(base, composed)
    return re.sub(r"\s+", " ", folded).strip()


def tokens(text: str) -> list[str]:
    """Latin alphanumeric + Bengali runs, folded."""
    return [t for t in _TOKEN_RE.findall(fold_bengali(text)) if t]


def _key_tokens(key: str) -> set[str]:
    return {t.lower() for t in tokens(key)}


# ── Cross-language aliases -> canonical key ────────────────────────────────
# Extensible: unknown keys are still allowed (arbitrary facts), they are just not
# canonicalized. Aliases exist so the SAME concept learned in Bengali and recalled
# in English resolves to one key.
ALIASES: dict[str, str] = {}
_ALIAS_GROUPS: dict[str, tuple[str, ...]] = {
    "name": ("name", "নাম", "nam", "called"),
    "city": (
        "city",
        "town",
        "location",
        "শহর",
        "এলাকা",
        "থাকা",
        "থাকি",
        "কোথায়",
        "বাসা",
        "ঠিকানা",
        "address",
    ),
    "country": ("country", "দেশ"),
    "age": ("age", "বয়স", "boyosh"),
    "occupation": ("occupation", "job", "profession", "work", "পেশা", "চাকরি", "জব", "কাজ"),
    "company": ("company", "employer", "প্রতিষ্ঠান", "কোম্পানি", "অফিস"),
    "hobby": ("hobby", "interest", "শখ", "আগ্রহ", "পছন্দের কাজ"),
    "favorite_food": ("favorite food", "favourite food", "প্রিয় খাবার", "পছন্দের খাবার"),
    "favorite_color": ("favorite color", "favourite colour", "প্রিয় রঙ"),
    "language": ("language", "ভাষা"),
    "timezone": ("timezone", "time zone", "টাইমজোন", "সময় অঞ্চল"),
    "phone": ("phone", "mobile", "ফোন", "মোবাইল", "নম্বর"),
    "email": ("email", "e-mail", "ইমেইল", "মেইল"),
    "birthday": ("birthday", "birth date", "জন্মদিন", "জন্ম তারিখ"),
    "project": ("project", "প্রজেক্ট", "প্রকল্প"),
    "team": ("team", "টিম", "দল"),
    "goal": ("goal", "objective", "লক্ষ্য", "উদ্দেশ্য"),
    "education": ("education", "degree", "শিক্ষা", "ডিগ্রি", "পড়াশোনা"),
    "pet": ("pet", "পোষা প্রাণী"),
    "password_hint": ("password hint", "পাসওয়ার্ড সংকেত"),
}
for _canonical, _forms in _ALIAS_GROUPS.items():
    for _form in _forms:
        ALIASES[fold_bengali(_form).lower()] = _canonical

# Favorite/preference subject aliases so "আমার প্রিয় খাবার" and "my favourite
# food" resolve to the SAME canonical key.
_SUBJECT_ALIASES: dict[str, tuple[str, ...]] = {
    "food": ("food", "খাবার", "খাদ্য", "meal"),
    "color": ("color", "colour", "রঙ", "রং"),
    "book": ("book", "বই"),
    "song": ("song", "music", "গান", "সঙ্গীত"),
    "movie": ("movie", "film", "cinema", "সিনেমা", "চলচ্চিত্র"),
    "sport": ("sport", "game", "খেলা"),
    "season": ("season", "ঋতু"),
    "place": ("place", "spot", "জায়গা", "স্থান"),
}
for _canonical, _forms in _SUBJECT_ALIASES.items():
    for _form in _forms:
        ALIASES[fold_bengali(_form).lower()] = _canonical

# "favorite" itself, so "আমার প্রিয় খাবার?" resolves to the favorite_food concept.
for _form in ("favorite", "favourite", "প্রিয়", "পছন্দের"):
    ALIASES[fold_bengali(_form).lower()] = "favorite"

# Bounded ROMANIZED Bengali aliases. Romanized text cannot be tokenized as
# Bengali script, so recall/extraction for it depends on this small, deliberately
# finite table (no exhaustive regex expansion).
_ROMANIZED_ALIASES: dict[str, tuple[str, ...]] = {
    "city": ("kothay", "kothae", "thaki", "thake", "basha", "bari", "live"),
    "occupation": ("pesha", "chakri", "chakuri", "kaj", "job"),
    "favorite": ("pochonder", "pochhonder", "priyo", "pochondo"),
    "food": ("khabar", "khabhar", "khadya"),
    "project": ("prokolpo", "prokolper", "prokolp"),
    "language": ("bhasha", "vasha", "bhasay"),
    "name": ("nam", "naam", "amake"),
    "hobby": ("shokh", "sokh", "soukh"),
    "company": ("kormosthan", "office"),
}

# Cross-script QUALIFIER aliases: the Bengali-script word a key may have been
# written in English. Bounded and generic (not entity-specific).
_CROSS_SCRIPT_ALIASES: dict[str, tuple[str, ...]] = {
    "test": ("টেস্ট", "পরীক্ষা"),
    "robot": ("রোবট",),
    "animal": ("প্রাণী", "জানোয়ার"),
    "vehicle": ("যানবাহন", "গাড়ি"),
}
for _canonical, _forms in _CROSS_SCRIPT_ALIASES.items():
    for _form in _forms:
        ALIASES.setdefault(fold_bengali(_form).lower(), _canonical)
for _canonical, _forms in _ROMANIZED_ALIASES.items():
    for _form in _forms:
        ALIASES.setdefault(fold_bengali(_form).lower(), _canonical)

# Keys the LLM tends to emit, mapped onto the canonical rule keys so both
# extraction paths agree on the same concept.
for _form, _canonical in (
    ("food preference", "favorite_food"),
    ("food_preference", "favorite_food"),
    ("favorite food", "favorite_food"),
    ("project name", "project"),
    ("project_name", "project"),
    ("current project", "project"),
):
    ALIASES.setdefault(fold_bengali(_form).lower(), _canonical)


def concept_tokens(text: str) -> set[str]:
    """Tokens mapped to canonical concepts, for cross-language matching.

    Recall may map a Bengali query token to an English concept (and vice versa),
    while key *storage* remains whole-key canonical (see ``canonical_key``).
    """
    return {ALIASES.get(t.lower(), t.lower()) for t in tokens(text)}


# Bounded Bengali case suffixes (genitive/locative/determiner). Stripping them lets
# "প্রজেক্টের" match the concept "প্রজেক্ট" without entity-specific rules. Longest
# first so "য়ের" wins over "ের".
_BN_CASE_SUFFIXES: tuple[str, ...] = (
    "য়ের",
    "ের",
    "টির",
    "টার",
    "টিতে",
    "তে",
    "টি",
    "টা",
    "কে",
    "য়",
    "ে",
    "র",
)


def stem_bengali(token: str) -> str:
    """Strip ONE typical Bengali case suffix, keeping at least 2 characters."""
    if not token or not any("\u0980" <= c <= "\u09ff" for c in token):
        return token
    for suffix in _BN_CASE_SUFFIXES:
        if token.endswith(suffix) and len(token) - len(suffix) >= 2:
            return token[: -len(suffix)]
    return token


def match_concepts(text: str) -> set[str]:
    """Stemmed + alias-mapped concepts, for subject/attribute matching."""
    return {ALIASES.get(s := stem_bengali(t.lower()), s) for t in tokens(text)}


def key_concepts(key: str) -> set[str]:
    """Stemmed + alias-mapped concept set for a stored key."""
    return {ALIASES.get(s := stem_bengali(t.lower()), s) for t in tokens(key)}


_POSSESSIVE = r"(?:আমার|my|amar)"


def _attr_surface_forms(attr: str) -> list[str]:
    """The attribute concept plus every surface form that maps to it.

    ``name`` is realised as "নাম" in Bengali and "nam"/"naam" in Romanized input,
    so an owner-scope check must look for all of them, not just the English word.
    """
    forms = {attr}
    forms.update(surface for surface, concept in ALIASES.items() if concept == attr)
    return sorted(forms, key=len, reverse=True)


_FIRST_PERSON_RE = re.compile(r"(?:\bmy\b|\bi\b|আমার|আমি|amar|ami|amake|amader)", re.I)


def owner_scope_ok(query: str, attr: str) -> bool:
    """Whether a SINGLE-token attribute belongs to the owner in this query.

    - "আমার নাম" / "my name" -> yes;
    - "আমার টেস্ট রোবটের নাম" / "my test robot's name" -> no (entity-owned);
    - "What is the name?" (no first person at all) -> no, so a bare question never
      answers with the owner's private value;
    - "which city do I live in" -> yes (first-person question about the owner).
    """
    forms = "|".join(re.escape(f) for f in _attr_surface_forms(attr))
    if not forms:
        return True
    if re.search(rf"{_POSSESSIVE}\s+(?:{forms})\b", query, re.I):
        return True
    # possessive + at least one modifier token + attr  => entity-owned attribute
    if re.search(rf"{_POSSESSIVE}\s+(?:\S+\s+)+(?:{forms})\b", query, re.I):
        return False
    # No possessive structure: only treat it as owner-scoped when the user is
    # clearly speaking in the first person.
    return bool(_FIRST_PERSON_RE.search(query))


# Descriptor words that distinguish otherwise-similar entities ("test project",
# "other project", "second robot"). If the QUERY carries one the KEY does not, the
# query is about a different entity and a partial match must be refused.
_ENTITY_DESCRIPTORS = frozenset(
    {
        "test",
        "other",
        "another",
        "second",
        "third",
        "fourth",
        "first",
        "new",
        "old",
        "different",
        "backup",
    }
)


def descriptors_conflict(query_concepts: set[str], key_concepts: set[str]) -> bool:
    """True when the query names an entity descriptor the key does not have."""
    return bool((query_concepts & _ENTITY_DESCRIPTORS) - key_concepts)


def key_head(key: str) -> str:
    """The key's head/attribute token (its last token, stemmed).

    ``projects_codename`` -> "codename", ``test_project`` -> "project". Partial
    matching is only allowed when the query contains this head, so "favorite
    color" cannot match ``favorite_fruit`` on the qualifier "favorite".
    """
    toks = tokens(key)
    return stem_bengali(toks[-1].lower()) if toks else ""


def key_matches_query(query: str, key: str) -> bool:
    """True when the query meaningfully refers to ``key``'s subject.

    Both sides are stemmed (Bengali case suffixes) and alias-mapped, so
    "প্রজেক্টের" resolves to the concept "project". Additional precision rules:

    - a SINGLE-token key is owner-scoped, so the owner's ``name`` never answers a
      question about a project/robot/pet name;
    - a multi-token key may match partially, but ONLY when its head/attribute
      token is present in the query (so "favorite color" != ``favorite_fruit``).
    """
    key_set = key_concepts(key)
    if not key_set:
        return False
    concepts = match_concepts(query)
    if len(key_set) == 1:
        return key_set <= concepts and owner_scope_ok(query, next(iter(key_set)))
    if key_set <= concepts:
        return True
    head = key_head(key)
    if not head or head not in concepts:
        return False
    # A partial match must not cross entity boundaries: "my other project" must
    # not resolve to "test_project".
    if descriptors_conflict(concepts, key_set):
        return False
    return len(key_set & concepts) / len(key_set) >= 0.5


def canonical_key(raw_key: str) -> str:
    """Canonical, stable key form; resolves aliases when the WHOLE key is known.

    Alias resolution is whole-key only: resolving token-wise would collapse a
    composite key like ``favorite_food`` back to ``food``.
    Unknown keys are preserved (normalized) so arbitrary facts are not restricted
    to a hardcoded category set.
    """
    folded = fold_bengali(raw_key).strip().lower()
    if not folded:
        return ""
    if folded in ALIASES:
        return ALIASES[folded]
    parts = tokens(folded)
    joined = "_".join(p.lower() if p.isascii() else p for p in parts)
    return joined[:60]


# ── Value typing ────────────────────────────────────────────────────────────

_EMAIL_RE = re.compile(r"^[\w.+-]+@[\w-]+\.[\w.-]+$")
_PHONE_RE = re.compile(r"^\+?\d[\d\s-]{6,}\d$")
_DATE_RE = re.compile(r"^\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}$")
_NUMBER_RE = re.compile(r"^-?\d+(\.\d+)?$")


def infer_value_type(value: str) -> str:
    v = fold_bengali(value).strip()
    if not v:
        return "text"
    if _EMAIL_RE.match(v):
        return "email"
    if _PHONE_RE.match(v) and not _NUMBER_RE.match(v.replace(" ", "")):
        return "phone"
    if _DATE_RE.match(v):
        return "date"
    if _NUMBER_RE.match(v):
        return "number"
    return "text"


# ── Language detection ──────────────────────────────────────────────────────

_BN_RE = re.compile(r"[\u0980-\u09ff]")
_EN_RE = re.compile(r"[A-Za-z]")


def detect_language(text: str) -> str:
    has_bn = bool(_BN_RE.search(text))
    has_en = bool(_EN_RE.search(text))
    if has_bn and has_en:
        return "mixed"
    if has_bn:
        return "bn"
    if has_en:
        return "en"
    return "unknown"


# ── Sensitive-data detection (never store) ──────────────────────────────────

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("telegram_token", re.compile(r"\b\d{8,12}:[A-Za-z0-9_-]{30,}\b")),
    ("openai_key", re.compile(r"\bsk-[A-Za-z0-9]{20,}\b")),
    ("anthropic_key", re.compile(r"\bsk-ant-[A-Za-z0-9_-]{20,}\b")),
    ("google_key", re.compile(r"\bAIza[0-9A-Za-z_-]{30,}\b")),
    ("github_token", re.compile(r"\b(ghp_|gho_|ghs_|github_pat_)[A-Za-z0-9_]{20,}\b")),
    ("aws_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("private_key", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    ("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b")),
    ("resend_key", re.compile(r"\bre_[A-Za-z0-9]{20,}\b")),
    ("jwt", re.compile(r"\beyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}\b")),
    (
        "assigned_secret",
        re.compile(
            r"(?i)\b(password|passwd|pwd|pin|otp|api[_-]?key|token|secret)\b\s*(?:is|:|=)\s*\S{4,}"
        ),
    ),
    ("card_number", re.compile(r"\b(?:\d[ -]?){13,19}\b")),
)
# Words that indicate the statement is ABOUT a credential ("my password is ...").
# Delimiters are non-letters (not \b) so snake_case keys like ``secret_thing``,
# ``api_key`` and ``user_token`` are caught too.
_CREDENTIAL_KEY_RE = re.compile(
    r"(?i)(?:^|[^a-z])(?:password|passwd|pass\s?word|pin|otp|api[\s_-]?key|token|secret"
    r"|পাসওয়ার্ড|পিন|টোকেন)(?:$|[^a-z])"
)


def contains_secret(text: str) -> bool:
    """True when text looks like it carries a credential or sensitive value."""
    if _CREDENTIAL_KEY_RE.search(text):
        return True
    return any(pat.search(text) for _, pat in _SECRET_PATTERNS)


def secret_findings(text: str) -> list[str]:
    """Names of the secret patterns matched (for audit logs; never the value)."""
    found: list[str] = []
    if _CREDENTIAL_KEY_RE.search(text):
        found.append("credential_keyword")
    for name, pat in _SECRET_PATTERNS:
        if pat.search(text):
            found.append(name)
    return found


# ── Dedupe hashing ──────────────────────────────────────────────────────────


def fact_hash(user_id: object, key: str, value: str) -> str:
    """Stable idempotency hash for a (user, canonical key, value) triple."""
    raw = f"{user_id}|{canonical_key(key)}|{fold_bengali(value).lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def episode_hash(user_id: object, kind: str, summary: str) -> str:
    raw = f"{user_id}|{kind}|{fold_bengali(summary).lower()}"
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


# ── Fact record ─────────────────────────────────────────────────────────────


@dataclass(slots=True)
class Fact:
    """A structured fact as held in memory (mirrors the ``memory_facts`` row)."""

    key: str
    value: str
    value_type: str = "text"
    confidence: float = 0.9
    status: str = ACTIVE
    language: str = "unknown"
    source_kind: str = EXPLICIT_USER
    source_text: str | None = None
    source_message_id: int | None = None
    observed_at: object | None = None
    valid_from: object | None = None
    valid_to: object | None = None

    @property
    def canonical_key(self) -> str:
        return canonical_key(self.key)
