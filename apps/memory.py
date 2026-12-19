"""Persistent memory: profile (with provenance), deterministic recall, RAG.

Layers (Step 5 — "LLM weights are NOT permanent memory"):

- **Structured profile** (``user_prefs``): the user's preferred name, home
  location, profession, interests and custom key/values, each with provenance
  (``source_text``, ``confidence``).
- **Hybrid short-term** (``messages``): the last-N turns, injected as chat
  roles.
- **Episodic chunks** (``memory_chunks``): older turns compressed into keyword
  searchable chunks so nothing is lost when pruning.

Every read/write is per-user and failure-tolerant. Deterministic recall
(:func:`detect_memory_query` / :func:`answer_memory_query`) guarantees exact
answers for name/location/profile/recent-history questions straight from
SQLite — no LLM, no hallucination.
"""

from __future__ import annotations

import re
from datetime import datetime

import structlog
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.db.models import ForgottenFact, MemoryChunk, Message, UserPreference
from core.memory.facts import (
    contains_secret,
    descriptors_conflict,
    key_concepts,
    key_head,
    match_concepts,
    owner_scope_ok,
)

log = structlog.get_logger("apps.memory")

_WH_STOPS = {"কী", "কি", "কোথায়", "কোথা", "কাকে", "কেউ", "কোন", "কখন", "not", "never", "না", "নয়"}
_LOCATIVE_RE = re.compile(r"(য়|এ|তে|ে)$")

_NAME_RES = [
    re.compile(r"আমার\s+নাম\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?]+)"),
    re.compile(r"আমাকে\s+([^\s,।?]+)\s*(?:বলে|নামে)?\s*ডাক(?:বে|বো|বেন|ো|ে)"),
    re.compile(r"আমি\s+([^\s,।?]+)\s+বলছি"),
    re.compile(r"my name is\s+([A-Za-z][^\s,।?]*)", re.I),
]
_LOCATION_RES = [
    re.compile(r"আমি\s+(?:এখন\s+)?([^\s,।?]+?)(?:তে|য়|এ|ে)\s+থাকি"),
    re.compile(r"আমার\s+(?:শহর|বাসা|বাড়ি|ঠিকানা)\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?]+)"),
    re.compile(r"(?:i live in|I live in)\s+([A-Za-z][^\s,।?]*)", re.I),
]
_PROFESSION_RES = [
    re.compile(r"আমি\s+(?:একজন|একটা)\s+([^\s,।?]+)"),
    re.compile(r"আমি\s+([^\s,।?]+?)\s+হিসেবে\s+কাজ\s+করি"),
]
_INTEREST_RES = [
    re.compile(r"আমার\s+([^\s,।?]+)\s+পছন্দ"),
    re.compile(r"আমি\s+([^\s,।?]+?)\s+ভালোবাসি"),
    re.compile(r"আমি\s+([^\s,।?]+)\s+পছন্দ\s+করি"),
]
_UPDATE_NAME_RE = re.compile(r"আমার\s+নাম\s+(?:বদলে|বদলে দিয়ে|বদলে দাও|রেখে|রাখো|এখন)\s*([^\s,।?]+)")
_FORGET_LOCATION_RE = re.compile(r"ভুলে\s+যাও\s+(?:আমি\s+)?(?:কোথায়\s+থাকি|আমার\s+(?:বাসা|বাড়ি|ঠিকানা))")


def _normalize_location(loc: str) -> str:
    return _LOCATIVE_RE.sub("", loc.strip())


# ── general facts (Phase 01 Task B): arbitrary key/value learning ──────────

_FACT_KEY_STOPS = {"is", "my", "the", "a", "an", "of", "and", "now", "also"}


def normalize_fact_key(key: str) -> str:
    """Stable fact-key form: trimmed, ASCII lowercased, ``_``-joined tokens."""
    tokens = re.findall(r"[A-Za-z0-9]+|[\u0980-\u09FF]+", key.strip())
    normalized = "_".join(t.lower() if t.isascii() else t for t in tokens if t)
    return normalized[:60]


_GENERAL_FACT_RES = [
    # "My favorite fruit is mango" / "My codename is Nilpakhi-729"
    re.compile(
        r"my\s+(?:favourite|favorite)?\s*([a-z][a-z \-']{1,40}?)\s+is\s+([^.,?!।\n]{1,80})",
        re.I,
    ),
    # "আমার প্রিয় ফল আম" / "আমার প্রকল্পের কোডনেম X"
    re.compile(
        r"আমার\s+((?:প্রিয়|পছন্দের)?\s*[\u0980-\u09FF]+(?:\s+[\u0980-\u09FF]+){0,2})"
        r"\s+(?:হলো|হল|হচ্ছে)?\s*([^\s,।?\n]{1,60})"
    ),
]

_FORGET_RES = [
    re.compile(
        r"(?:forget|delete|remove|erase)\s+(?:about\s+)?(?:my\s+)?(.{2,60}?)[.?!]*\s*$", re.I
    ),
    re.compile(r"ভুলে\s+যাও\s*(?:যে\s*)?(.{2,60}?)[।.?!]*\s*$"),
    re.compile(r"(.{2,60}?)\s+ভুলে\s+যাও[।.?!]*\s*$"),
]
_FORGET_EVERYTHING = re.compile(r"\b(everything|all|sob|সব)\b", re.I)


def _fact_candidates(text: str) -> dict[str, str]:
    """Generic ``key -> value`` facts beyond the curated categories."""
    facts: dict[str, str] = {}
    for pattern in _GENERAL_FACT_RES:
        match = pattern.search(text)
        if not match:
            continue
        raw_key = (match.group(1) or "").strip()
        value = (match.group(2) or "").strip().rstrip("।.")
        # Temporal particles ("now" / "এখন") belong to the statement, not the value.
        value = re.sub(r"^(now|এখন)\s+", "", value, flags=re.IGNORECASE)
        # A negated value ("My favorite fruit is not mango") is a denial, not a fact.
        if _NEGATED_VALUE_RE.match(value):
            continue
        if not raw_key or not value or value.lower() in _WH_STOPS:
            continue
        raw_key_clean = raw_key.replace("'", "")
        key_tokens_list = [
            tok
            for tok in re.findall(r"[A-Za-z]+|[\u0980-\u09FF]+", raw_key_clean)
            if len(tok) > 1 and tok.lower() not in _FACT_KEY_STOPS
        ]
        if not key_tokens_list:
            continue
        # The trailing tokens carry the specific noun ("project codename",
        # "favorite fruit"); the key is compacted to at most the last two.
        key_tokens_list = key_tokens_list[-2:]
        key = normalize_fact_key(" ".join(key_tokens_list))
        if len(key) < 2:
            continue
        facts[key] = value
    return facts


def key_tokens(key: str) -> set[str]:
    return {t.lower() for t in re.findall(r"[A-Za-z0-9]+|[\u0980-\u09FF]+", key.lower()) if t}


def detect_forget_intent(text: str) -> str | None:
    """Return the *target phrase* of a forget request, or None.

    ``সব/everything`` is refused upstream (never wipe the whole memory).
    """
    for pattern in _FORGET_RES:
        match = pattern.search(text)
        if match:
            target = match.group(1).strip()
            if not target or _FORGET_EVERYTHING.search(target):
                return None
            return target
    return None


def forget_all_requested(text: str) -> bool:
    """True for "forget everything/সব" — refused upstream (never wipe all)."""
    for pattern in _FORGET_RES:
        match = pattern.search(text)
        if match and _FORGET_EVERYTHING.search(match.group(1)):
            return True
    return False


# Pure noise words only. Entity descriptors such as "test"/"other" are NOT listed
# here: they must count toward the match, otherwise ``test_robot`` would score
# 1.0 and ``other_robot`` 0.5 for the same ambiguous query. Precision between
# similar entities is handled by the head-token rule and descriptor conflicts.
_GENERIC_MATCH_TOKENS = frozenset({"my", "আমার", "the", "a", "an", "er", "ের", "র"})


def _owner_scope(target: str, attr: str) -> bool:
    """True when ``attr`` belongs to the owner rather than to an entity.

    Delegates to the shared rule in ``core.memory.facts`` so the legacy and Phase
    02 retrieval paths agree: a single-token key such as ``নাম`` answers
    "আমার নাম" / "my name" but never "আমার টেস্ট রোবটের নাম".
    """
    return owner_scope_ok(target, attr)


def _match_pref_key(target: str, keys: list[str], *, allow_bare_key: bool = False) -> str | None:
    """Best existing fact key whose SUBJECT is meaningfully present in the phrase.

    Precision rules (each fixes a live defect):

    - **Generic tokens never count** ("my", "test", ...), so "test robot" cannot
      match ``test_project`` on the shared word "test".
    - **Single-token keys are owner-scoped**: ``নাম`` only answers "আমার নাম" /
      "my name", never "আমার টেস্ট রোবটের নাম".
    - **Multi-token keys may match partially**, but only on DISTINCTIVE tokens
      (>= 50% of them), so "What is my codename?" still finds
      ``projects_codename`` while an unrelated subject does not.
    """
    concepts = match_concepts(target)
    if not concepts:
        return None
    matches: list[tuple[float, str]] = []
    for key in keys:
        key_set = key_concepts(key)
        if not key_set:
            continue
        if len(key_set) == 1:
            attr = next(iter(key_set))
            # Single-token keys are owner-scoped for recall queries, even when
            # the concept maps directly (e.g. key "নাম" -> concept "name" must
            # not answer the bare question "What is the name?"). Forget target
            # phrases such as "codename" are bare keys by design.
            if attr not in concepts:
                continue
            if not allow_bare_key and not _owner_scope(target, attr):
                continue
            score = 2.0 + len(key_set) / 100
        elif key_set <= concepts:
            score = 2.0 + len(key_set) / 100
        else:
            # Partial match requires the HEAD/attribute token AND no conflicting
            # entity descriptor, so "favorite colour" cannot match
            # ``favorite_fruit`` and "my other project" cannot match
            # ``test_project``.
            head = key_head(key)
            if not head or head not in concepts:
                continue
            if descriptors_conflict(concepts, key_set):
                continue
            distinctive = key_set - _GENERIC_MATCH_TOKENS
            if not distinctive:
                continue
            hit = len(distinctive & concepts) / len(distinctive)
            if hit < 0.5:
                continue
            score = hit + len(key_set) / 100
        matches.append((score, key))
    if not matches:
        return None
    matches.sort(reverse=True)
    top_score = matches[0][0]
    # AMBIGUITY: if two different keys tie at the top score, guessing one could
    # answer about the wrong entity ("what is my robot's name?" with two robots).
    # Return None so the caller answers honestly instead of inventing a choice.
    tied = [k for s, k in matches if s == top_score]
    if len(tied) > 1:
        return None
    return matches[0][1]


# Statements that must NEVER be stored as the owner's confirmed facts
# (Phase 01 review): negations, quotes, hypotheticals.
_QUOTES_RE = re.compile(r'[“”"‘’]')
_HYPOTHETICAL_RE = re.compile(
    r"\b(if|suppose|imagine|example|e\.g\.)\b|যদি|ধরো|ধরি|যেমন|উদাহরণ|মনে\s+করো", re.I
)
_LOCATION_NEGATED_RE = re.compile(r"থাকি\s*(?:না|নাই)")
_NEGATED_VALUE_RE = re.compile(r"^(not|never|isn'?t|aren'?t|don'?t|without)\b", re.I)


def _is_storable_statement(text: str) -> bool:
    """Reject questions, quoted speech, hypotheticals and negated locations."""
    if "?" in text:
        return False
    if _QUOTES_RE.search(text):
        return False
    if _HYPOTHETICAL_RE.search(text):
        return False
    if _LOCATION_NEGATED_RE.search(text):
        return False
    return True


def personal_fact_query(text: str) -> str | None:
    """Candidate personal-fact key phrase for a question, else None.

    Matches ``what is my X`` / ``what's my X`` / ``আমার X কী`` shapes — used to
    answer unknown personal facts honestly instead of letting the LLM
    fabricate an answer.
    """
    en = re.search(r"what(?:'s| is) my ([a-z][a-z \-']{1,40})", text, re.I)
    if en:
        return en.group(1).strip()
    bn = re.search(r"আমার\s+(.{1,40}?)\s*(?:কী|কি)\s*[?।]*\s*$", text)
    if bn:
        return bn.group(1).strip()
    return None


def extract_preferences(text: str) -> dict[str, str]:
    """Deterministically learn facts from a statement; ``{}`` for questions,
    quotes, hypotheticals and negated statements."""
    if not _is_storable_statement(text):
        return {}
    # A forget request must never be learned as a new statement (e.g.
    # "আমার নাম ভুলে যাও" used to save the name literally as "ভুলে"). The
    # legacy location-delete signal below keeps its explicit empty-value path.
    if not _FORGET_LOCATION_RE.search(text) and (
        detect_forget_intent(text) is not None or forget_all_requested(text)
    ):
        return {}
    prefs: dict[str, str] = {}

    # Forget: "ভুলে যাও আমি কোথায় থাকি" -> delete signal (empty value).
    if _FORGET_LOCATION_RE.search(text):
        prefs["শহর"] = ""
    else:
        for pattern in _LOCATION_RES:
            match = pattern.search(text)
            if match:
                loc = match.group(1)
                if loc not in _WH_STOPS:
                    prefs["শহর"] = _normalize_location(loc)
                    break

    name_update = _UPDATE_NAME_RE.search(text)
    if name_update:
        value = name_update.group(1)
        if value not in _WH_STOPS:
            prefs["নাম"] = value
    else:
        for pattern in _NAME_RES:
            match = pattern.search(text)
            if match:
                value = match.group(1)
                if value and value not in _WH_STOPS:
                    prefs["নাম"] = value.strip()
                break

    for pattern in _PROFESSION_RES:
        match = pattern.search(text)
        if match:
            value = match.group(1)
            if value and value not in _WH_STOPS:
                prefs["পেশা"] = value.strip()
            break

    for pattern in _INTEREST_RES:
        match = pattern.search(text)
        if match:
            value = match.group(1)
            if value and value not in _WH_STOPS:
                prefs["পছন্দ"] = value.strip()
            break

    # General facts (arbitrary keys) — never override or duplicate the curated
    # categories: a generic candidate whose FIRST token matches an already-set
    # curated key's first token (e.g. "নাম_হলো" next to "নাম") is dropped.
    curated_roots: set[str] = set()
    for learned_key in prefs:
        curated_roots |= key_tokens(learned_key.split("_", 1)[0])
    for key, value in _fact_candidates(text).items():
        if key_tokens(key.split("_", 1)[0]) & curated_roots:
            continue
        prefs.setdefault(key, value)

    return prefs


def is_recall_query(text: str) -> bool:
    """True when the message ASKS about a fact (not states one).

    General fact recall must only answer questions — a statement like
    ``আমার নাম রহিম`` is a learning turn and must reach the normal pipeline.
    """
    if "?" in text:
        return True
    return bool(
        re.search(
            r"কী\b|কি\b|কেন|কিভাবে|কোথায়|what|which|who\b|when|where|how"
            r"|tell\s+me|remind|জানাও|বলো\s+তো|মনে\s+করিয়ে",
            text,
            re.I,
        )
    )


async def save_preferences(
    session: AsyncSession, user_id: object, prefs: dict[str, str], source_text: str | None = None
) -> None:
    """Upsert ``{key: value}``; empty value deletes the key; records provenance.

    Learning a key explicitly RELEARNS it: any forget tombstone for that key is
    cleared, and its ``forgotten_at`` instant is preserved on the fact row as a
    ``forgotten_before_at`` boundary so pre-boundary historical lines (old
    values) stay excluded from retrieval (Phase 01B Task B).
    """
    for key, value in prefs.items():
        boundary_at = None
        if value != "":
            tombstone = await session.scalar(
                select(ForgottenFact).where(
                    ForgottenFact.user_id == user_id, ForgottenFact.key == key
                )
            )
            if tombstone is not None:
                boundary_at = tombstone.forgotten_at
            await session.execute(
                delete(ForgottenFact).where(
                    ForgottenFact.user_id == user_id, ForgottenFact.key == key
                )
            )
        row = await session.scalar(
            select(UserPreference).where(
                UserPreference.user_id == user_id, UserPreference.key == key
            )
        )
        if value == "":
            if row is not None:
                await session.delete(row)
            # Phase 02B: keep the structured store consistent with the deletion.
            from apps.memory_v2 import forget_in_store

            await forget_in_store(session, user_id, key)
            continue
        if row is None:
            session.add(
                UserPreference(
                    user_id=user_id,
                    key=key,
                    value=value,
                    source_text=source_text,
                    confidence=1.0,
                    forgotten_before_at=boundary_at,
                )
            )
        else:
            if boundary_at is not None and (
                row.forgotten_before_at is None or row.forgotten_before_at < boundary_at
            ):
                row.forgotten_before_at = boundary_at
            if row.value != value:
                row.value = value
                row.source_text = source_text
                row.confidence = 1.0
        # Phase 02B: mirror the write into the structured store so the legacy
        # profile and memory_facts can never hold different active values.
        from apps.memory_v2 import mirror_preference

        await mirror_preference(session, user_id, key, value, source_text)


async def load_preferences(session: AsyncSession, user_id: object) -> dict[str, str]:
    rows = (
        await session.execute(
            select(UserPreference.key, UserPreference.value).where(
                UserPreference.user_id == user_id
            )
        )
    ).all()
    return {key: value for key, value in rows}


def format_preferences(prefs: dict[str, str]) -> str:
    joined = ", ".join(f"{key}={value}" for key, value in prefs.items())
    return f"User info: {joined}"


# ── forgetting + general fact recall (Phase 01 Tasks A/B) ───────────────────


async def load_forgotten_keys(session: AsyncSession, user_id: object) -> set[str]:
    rows = (
        (await session.execute(select(ForgottenFact.key).where(ForgottenFact.user_id == user_id)))
        .scalars()
        .all()
    )
    return set(rows)


async def forget_fact(session: AsyncSession, user_id: object, target_phrase: str) -> str:
    """Forget a personal fact, owner-scoped. Returns an outcome for honest replies.

    - ``deleted``:   the fact existed in the structured profile and was removed.
    - ``suppressed``: no structured row existed, but a tombstone now suppresses
      the topic in every retrieval path (old messages/chunks/summaries).
    - ``unknown``:   nothing matched — the caller must NOT claim success.

    The tombstone stores only the normalized KEY, never the forgotten value.
    """
    keys = (
        (await session.execute(select(UserPreference.key).where(UserPreference.user_id == user_id)))
        .scalars()
        .all()
    )
    matched = _match_pref_key(target_phrase, list(keys), allow_bare_key=True)

    deleted = False
    if matched is not None:
        await session.execute(
            delete(UserPreference).where(
                UserPreference.user_id == user_id, UserPreference.key == matched
            )
        )
        deleted = True

    # Tombstone under the matched key (or the normalized target phrase itself)
    # so retrieval suppression works even when no structured row existed.
    tomb_key = matched or normalize_fact_key(target_phrase)
    if tomb_key:
        await session.execute(
            delete(ForgottenFact).where(
                ForgottenFact.user_id == user_id, ForgottenFact.key == tomb_key
            )
        )
        session.add(ForgottenFact(user_id=user_id, key=tomb_key))

    # Purge derived chunks that carry the forgotten topic (derived data — safe
    # to delete; the raw transcript is never rewritten).
    tokens = key_tokens(tomb_key)
    chunks = (
        (await session.execute(select(MemoryChunk).where(MemoryChunk.user_id == user_id)))
        .scalars()
        .all()
    )
    for chunk in chunks:
        haystack = f"{chunk.content} {chunk.keywords or ''}".lower()
        if tokens and any(tok in haystack for tok in tokens):
            await session.delete(chunk)

    # Phase 02: keep the structured store consistent with the tombstone so the
    # fact cannot resurface through the new retrieval path either.
    if tomb_key:
        from apps.memory_v2 import forget_in_store

        await forget_in_store(session, user_id, tomb_key)

    if deleted:
        return "deleted"
    return "suppressed"


def _mentions_forgotten(text: str, forgotten: set[str]) -> bool:
    if not forgotten:
        return False
    lowered = text.lower()
    for key in forgotten:
        for tok in key_tokens(key):
            if len(tok) > 1 and tok in lowered:
                return True
    return False


def sanitize_memory_text(text: str, prefs: dict[str, str], forgotten: set[str]) -> str:
    """Line-level memory integrity filter (Phase 01B Task B).

    Drops lines that (a) mention a forgotten fact key, or (b) discuss an ACTIVE
    fact while carrying a value that is not the current one (superseded
    history). Applied to RAG chunks, summaries and recent-turn injection so
    stale values can never re-enter the prompt after update/relearn.
    """
    kept: list[str] = []
    for line in text.splitlines():
        if _mentions_forgotten(line, forgotten):
            continue
        # Phase 02B: credentials must never re-enter the prompt via any path.
        if contains_secret(line):
            continue
        superseded = False
        lowered = line.lower()
        for key, value in prefs.items():
            key_tok = key_tokens(key)
            if key_tok and (key_tok & key_tokens(line)) and value.lower() not in lowered:
                superseded = True
                break
        if not superseded:
            kept.append(line)
    return "\n".join(kept)


async def find_fact_answer(session: AsyncSession, user_id: object, text: str) -> str | None:
    """Deterministic recall for ARBITRARY facts ("what is my favorite fruit?").

    Returns the value when known, an honest forgotten notice when tombstoned,
    and None when nothing matches (caller must not fabricate).
    """
    keys = (
        (await session.execute(select(UserPreference.key).where(UserPreference.user_id == user_id)))
        .scalars()
        .all()
    )
    forgotten = await load_forgotten_keys(session, user_id)

    # Best key whose tokens appear in the question itself.
    matched = _match_pref_key(text, list(keys))
    if matched is not None:
        value = await session.scalar(
            select(UserPreference.value).where(
                UserPreference.user_id == user_id, UserPreference.key == matched
            )
        )
        display = matched.replace("_", " ")
        return f"{display}: {value}"

    # Tombstoned topic → honest "forgotten" (never the stale value).
    for key in forgotten:
        for tok in key_tokens(key):
            if len(tok) > 1 and tok in text.lower():
                return "আমি সেটা আপনার অনুরোধে ভুলে গিয়েছি।"

    # Phase 02: structured-memory fallback. Canonical keys + aliases give
    # cross-language recall (learned in Bengali, asked in English, or vice versa),
    # and the lookup is tombstone-filtered so it cannot resurrect a forgotten key.
    from apps.memory_v2 import recall_fact_pair

    pair = await recall_fact_pair(session, user_id, text)
    if pair is not None:
        display = pair[0].replace("_", " ")
        return f"{display}: {pair[1]}"
    return None


# ── deterministic recall ────────────────────────────────────────────────────

_NAME_QUERY = re.compile(r"আমার\s+নাম\s*কী|আমি\s+কে|what is my name|what's my name", re.I)
_LOCATION_QUERY = re.compile(
    r"আমি\s+কোথায়\s+থাকি|আমার\s+(?:বাসা|বাড়ি)\s+কোথায়|where do i live|where am i", re.I
)
_PROFILE_QUERY = re.compile(
    r"আমার\s+সম্পর্কে\s+তুমি|তুমি\s+আমার\s+ব্যাপারে|তোমার\s+আমার\s+কথা|what do you know about me"
)
_RECENT_QUERY = re.compile(
    r"আমি\s+(?:\d+\s*(?:মিনিট|সেকেন্ড|ঘণ্টা|ঘণ্টা|দিন)\s*আগে|একটু\s+আগে|সর্বশেষ)\s*কী\s+বল|"
    r"আগের\s+মেসেজে\s+কী",
    re.I,
)


def detect_memory_query(text: str) -> str | None:
    name_hit = bool(_NAME_QUERY.search(text))
    location_hit = bool(_LOCATION_QUERY.search(text))
    if name_hit and location_hit:
        return "profile"  # "আমার নাম কী এবং আমি কোথায় থাকি?" → answer everything
    if name_hit:
        return "name"
    if location_hit:
        return "location"
    if _PROFILE_QUERY.search(text):
        return "profile"
    if _RECENT_QUERY.search(text):
        return "recent"
    return None


def _relative_time(created_at: datetime | None) -> str:
    if created_at is None:
        return "কিছুক্ষণ আগে"
    delta = datetime.now().replace(tzinfo=None) - created_at.replace(tzinfo=None)
    minutes = int(delta.total_seconds() // 60)
    if minutes < 1:
        return f"{max(int(delta.total_seconds()), 1)} সেকেন্ড আগে"
    if minutes < 60:
        return f"{minutes} মিনিট আগে"
    hours = minutes // 60
    if hours < 24:
        return f"{hours} ঘণ্টা আগে"
    return f"{hours // 24} দিন আগে"


async def answer_memory_query(
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    category: str,
) -> str | None:
    """Deterministic ground-truth answer (None when no memory exists)."""
    if category == "recent":
        rows = (
            await session.execute(
                select(Message.direction, Message.text, Message.created_at)
                .where(Message.conversation_id == conversation_id, Message.direction == "in")
                .order_by(Message.created_at.desc(), Message.id.desc())
                .limit(5)
            )
        ).all()
        if not rows:
            return "আপনি এখনো কিছু লেখেননি, তাই আগের কথা মনে নেই।"
        lines = [f"- ({_relative_time(created)}): {text}" for _, text, created in rows]
        return "আপনি সম্প্রতি যা বলেছিলেন:\n" + "\n".join(lines)

    prefs = await load_preferences(session, user_id)
    if category == "name":
        return f"আপনার নাম {prefs['নাম']}।" if prefs.get("নাম") else None
    if category == "location":
        return f"আপনি {prefs['শহর']} থাকেন।" if prefs.get("শহর") else None
    if category == "profile":
        if not prefs:
            return None
        joined = ", ".join(f"{k}={v}" for k, v in prefs.items())
        return f"আপনার সম্পর্কে যা মনে রেখেছি: {joined}।"
    return None


# ── hybrid RAG (episodic chunks) ─────────────────────────────────────────────

_STOP_TOKENS = {
    "the",
    "a",
    "an",
    "and",
    "or",
    "of",
    "to",
    "in",
    "on",
    "for",
    "with",
    "is",
    "are",
    "আমি",
    "আমার",
    "আপনি",
    "তুমি",
    "এবং",
    "কী",
    "কি",
    "হল",
    "হয়",
    "একটি",
    "ছিল",
}


def tokenize(text: str) -> list[str]:
    tokens = re.findall(r"[A-Za-z0-9]+|[\u0980-\u09FF]+", text.lower())
    return [t for t in tokens if t not in _STOP_TOKENS and len(t) > 1]


def make_keywords(text: str) -> str:
    return " ".join(sorted(set(tokenize(text)))[:40])


def keyword_score(query_tokens: list[str], keywords: str | None) -> float:
    if not keywords or not query_tokens:
        return 0.0
    stored = set(keywords.split())
    hits = sum(1 for t in query_tokens if t in stored)
    return hits / max(len(query_tokens), 1)


async def add_memory_chunk(
    session: AsyncSession,
    user_id: object,
    content: str,
    chunk_type: str = "conversation",
) -> None:
    # Never persist credential-shaped content into episodic chunks.
    if contains_secret(content):
        log.info("memory.chunk_refused_secret", chunk_type=chunk_type)
        return
    session.add(
        MemoryChunk(
            user_id=user_id,
            chunk_type=chunk_type,
            content=content.strip(),
            keywords=make_keywords(content),
        )
    )


async def load_fact_boundaries(session: AsyncSession, user_id: object) -> dict[str, datetime]:
    """Per-key forgetting boundaries (``forgotten_before_at``) for active facts.

    Durable metadata set when a key is relearned after a forget: historical
    content created BEFORE the boundary must not re-enter retrieval even when
    its text still matches the key or the (same) value.
    """
    rows = (
        await session.execute(
            select(UserPreference.key, UserPreference.forgotten_before_at).where(
                UserPreference.user_id == user_id,
                UserPreference.forgotten_before_at.is_not(None),
            )
        )
    ).all()
    return {key: ts for key, ts in rows if ts is not None}


async def retrieve_chunks(
    session: AsyncSession, user_id: object, query: str, limit: int = 3
) -> list[str]:
    query_tokens = tokenize(query)
    if not query_tokens:
        return []
    forgotten = await load_forgotten_keys(session, user_id)
    prefs = await load_preferences(session, user_id)
    boundaries = await load_fact_boundaries(session, user_id)
    rows = (
        await session.execute(
            select(MemoryChunk.content, MemoryChunk.keywords, MemoryChunk.created_at)
            .where(MemoryChunk.user_id == user_id)
            .order_by(MemoryChunk.created_at.desc())
            .limit(200)
        )
    ).all()
    scored = sorted(
        ((keyword_score(query_tokens, kw), content, created) for content, kw, created in rows),
        key=lambda triple: triple[0],
        reverse=True,
    )
    results = []
    for score, content, created in scored:
        if score <= 0 or _mentions_forgotten(content, forgotten):
            continue
        # Durable forgetting boundary (durable metadata, not value-matching):
        # a chunk CREATED BEFORE the key's boundary is pre-boundary history -
        # suppressed regardless of value; chunks created after the boundary
        # (carrying the relearned/current value) pass through.
        if _before_boundary(content, created, boundaries):
            continue
        # Superseded-value lines (old values of active facts) must not surface.
        sanitized = sanitize_memory_text(content, prefs, forgotten)
        if sanitized.strip():
            results.append(sanitized)
        if len(results) >= limit:
            break
    return results


def _before_boundary(
    content: str, created: datetime | None, boundaries: dict[str, datetime]
) -> bool:
    """True when ``content`` is pre-boundary history for any forgotten key.

    A chunk is pre-boundary only when its ``created_at`` is strictly earlier
    than a matching key's ``forgotten_before_at``. Chunks created at/after the
    boundary carry the relearned value and must remain retrievable. Missing
    timestamps are treated as pre-boundary (conservative: suppress rather than
    risk resurfacing forgotten history).
    """
    content_tokens = key_tokens(content)
    for key, boundary in boundaries.items():
        if boundary is None:
            continue
        kt = key_tokens(key)
        if not (kt and (kt & content_tokens)):
            continue
        if created is None or created < boundary:
            return True
    return False


async def prune_messages(
    session: AsyncSession,
    conversation_id: object,
    *,
    keep: int = 20,
    before: datetime | None = None,
) -> int:
    """Delete all but the most recent ``keep`` messages of a conversation."""
    if keep < 1:
        return 0
    rows = (
        await session.execute(
            select(Message.id, Message.direction, Message.text, Message.created_at)
            .where(Message.conversation_id == conversation_id)
            .order_by(Message.created_at.desc(), Message.id.desc())
        )
    ).all()
    if len(rows) <= keep:
        return 0
    recent_ids = {row[0] for row in rows[:keep]}
    stmt = delete(Message).where(
        Message.conversation_id == conversation_id,
        Message.id.notin_(list(recent_ids)),
    )
    if before is not None:
        stmt = stmt.where(Message.created_at < before)
    result = await session.execute(stmt)
    return int(getattr(result, "rowcount", 0) or 0)


async def summarize_old_turns(
    session: AsyncSession,
    user_id: object,
    conversation_id: object,
    *,
    recent_keep: int = 20,
) -> str | None:
    """Compress the turns beyond the recent window into one episodic chunk.

    Returns the summary when a chunk was written, else None. No LLM is needed:
    a deterministic concatenation of the pruned turns is used (the chat brain
    remains available for higher-quality summaries later).
    """
    rows = (
        await session.execute(
            select(Message.direction, Message.text, Message.created_at)
            .where(
                Message.conversation_id == conversation_id,
                Message.direction.in_(["in", "out"]),
            )
            .order_by(Message.created_at.desc(), Message.id.desc())
            .limit(recent_keep + 50)
        )
    ).all()
    older = [(direction, text, created) for direction, text, created in rows[recent_keep:]]
    if not older:
        return None
    forgotten = await load_forgotten_keys(session, user_id)
    prefs = await load_preferences(session, user_id)
    boundaries = await load_fact_boundaries(session, user_id)
    older.reverse()
    # Forgotten topics, forgetting boundaries and superseded values must not
    # be resurrected through summaries (Phase 01 A + 01B Task B).
    lines = []
    for direction, text, created in older:
        if not text:
            continue
        line = f"{'[User]' if direction == 'in' else '[Bot]'}: {text}"
        boundary_violation = any(
            created is not None and created < before and (key_tokens(key) & key_tokens(line))
            for key, before in boundaries.items()
        )
        if boundary_violation:
            continue
        sanitized = sanitize_memory_text(line, prefs, forgotten)
        if sanitized.strip():
            lines.append(sanitized)
    if not lines:
        return None
    content = "সংক্ষিপ্ত অতীত কথোপকথন:\n" + "\n".join(lines[-40:])
    await add_memory_chunk(session, user_id, content, chunk_type="conversation")
    return content
