"""Owner-scoped, bounded context for task-routing decisions.

The router only needs enough context to decide WHAT the owner is asking for and
whether the message is a follow-up to recent conversation. It must never receive
a dump of the whole database, another owner's data, forgotten/superseded facts,
or credential-shaped material.

Design rules:

- **Owner scoped only:** every DB read is filtered by the resolved owner
  ``users.id`` (profile, chunks, structured memory, conversation, messages).
- **Crash proof:** any DB/memory failure returns an empty-ish
  :class:`RoutingContext` (original ``text`` preserved, rendered context empty),
  so routing falls back to the raw message instead of failing the turn.
- **Read only:** this module only calls existing SELECT/retrieval helpers; it
  never writes, commits, extracts facts, or records episodes.
- **Reuse first:** retrieval and prompt-block assembly stay in
  :func:`apps.bridge.assemble_context_block` (which composes ``apps.memory``,
  ``apps.memory_v2`` and ``core.memory.short_term``), with relevance filtering,
  integration filtering, and deterministic bounding added here.
"""

from __future__ import annotations

import re
import uuid
from dataclasses import dataclass
from datetime import datetime
from typing import Any

import structlog
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from apps.bridge import assemble_context_block
from apps.memory import (
    key_tokens,
    load_forgotten_keys,
    load_preferences,
    sanitize_memory_text,
    tokenize,
)
from apps.memory_v2 import forgotten_keys as memory_v2_forgotten_keys
from core.db.models import ChannelIdentity, Conversation, Task, User
from core.memory.facts import (
    canonical_key,
    contains_secret,
    key_matches_query,
    match_concepts,
)
from core.memory.short_term import load_recent

log = structlog.get_logger("apps.task_routing_context")

#: Tokens that carry no topical information for relevance filtering. Kept local
#: so the shared tokenizer's contract is unchanged.
_RELEVANCE_STOP_TOKENS = frozenset(
    {
        "my",
        "your",
        "our",
        "his",
        "her",
        "their",
        "its",
        "what",
        "which",
        "who",
        "whom",
        "whose",
        "where",
        "when",
        "why",
        "how",
        "do",
        "does",
        "did",
        "is",
        "are",
        "am",
        "was",
        "were",
        "be",
        "been",
        "can",
        "could",
        "would",
        "should",
        "will",
        "shall",
        "may",
        "might",
        "i",
        "me",
        "we",
        "us",
        "you",
        "he",
        "she",
        "they",
        "them",
        "it",
        "this",
        "that",
        "these",
        "those",
        "there",
        "here",
        "tell",
        "about",
        "please",
        "know",
        "remember",
        "আমার",
        "আমি",
        "আমাকে",
        "আপনি",
        "তুমি",
        "তোমার",
        "তার",
        "তারা",
        "সে",
        "এটা",
        "সেটা",
        "ওটা",
        "এটি",
        "সেটি",
        "ওটি",
        "এখানে",
        "সেখানে",
        "ওখানে",
        "কী",
        "কি",
        "কেন",
        "কীভাবে",
        "কোথায়",
        "কখন",
        "বলো",
        "জানাও",
        "করো",
        "করে",
        "হলো",
        "হল",
        "একটা",
        "একজন",
    }
)

_FOLLOWUP_PREFIX_RE = re.compile(
    r"^\s*(?:and|also|then|what\s+about|how\s+about|same|more|again|"
    r"it|that|this|those|them|they|he|she|his|her|their|there)\b",
    re.IGNORECASE,
)
_FOLLOWUP_BN_PREFIX_RE = re.compile(
    r"^\s*(?:আর|এবং|তাহলে|তাই|ওটা|এটা|সেটা|ওটি|এটি|সেটি|"
    r"সে|তারা|তার|এটার|সেটার|আরও|একই|সেখানে|ওখানে|কেন|কীভাবে)"
)
_FOLLOWUP_MARKER_RE = re.compile(
    r"(?i)\b(?:it|that|this|them|those|there|more|same|again)\b"
    r"|এটা|সেটা|ওটা|এটি|সেটি|ওটি|সেখানে|ওখানে|তার|এটার|সেটার|আরও"
)

_BLOCK_HEADERS = {
    "[User Profile]": "profile",
    "[Relevant Past Memory]": "relevant_memory",
    "[Recent Conversation]": "recent_conversation",
    "[Knowledge Base]": "relevant_memory",
    "[Active Project]": "project_context",
    "[Recent Tasks]": "recent_tasks",
}

_RECENT_SEPARATOR = "\n"


@dataclass(frozen=True)
class RoutingContext:
    """Bounded, owner-scoped context supplied to a routing decision."""

    text: str
    profile: str = ""
    relevant_memory: str = ""
    recent_conversation: str = ""
    project_context: str = ""
    recent_tasks: str = ""
    rendered: str = ""


def _safe_text(text: object) -> str:
    return text if isinstance(text, str) else str(text or "")


def _safe_max_chars(max_chars: object, default: int = 4000) -> int:
    try:
        value = int(str(max_chars))
    except (TypeError, ValueError):
        return default
    return value


def _coerce_user_id(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return uuid.UUID(value.strip())
        except ValueError:
            return None
    return None


def _coerce_conversation_id(value: object) -> uuid.UUID | None:
    if value is None:
        return None
    if isinstance(value, uuid.UUID):
        return value
    if isinstance(value, str) and value.strip():
        try:
            return uuid.UUID(value.strip())
        except ValueError:
            return None
    return None


def _relevance_tokens(text: str) -> set[str]:
    return {
        token for token in tokenize(text) if token not in _RELEVANCE_STOP_TOKENS and len(token) > 1
    }


def _looks_like_followup(text: str, recent: list[dict[str, Any]]) -> bool:
    """True when the message depends on the previous turns (pronoun/ellipsis)."""
    if not recent:
        return False
    stripped = text.strip()
    if not stripped:
        return False
    if _FOLLOWUP_PREFIX_RE.search(stripped) or _FOLLOWUP_BN_PREFIX_RE.search(stripped):
        return True
    if len(stripped) <= 60 and _FOLLOWUP_MARKER_RE.search(stripped):
        return True
    # A message made only of stop words ("আর?", "and?") is an ellipsis.
    return not _relevance_tokens(stripped)


def _previous_user_turns(text: str, recent: list[dict[str, Any]], *, limit: int = 2) -> list[str]:
    turns: list[str] = []
    current = text.strip()
    for item in reversed(recent):
        if item.get("role") != "user":
            continue
        content = str(item.get("content") or "").strip()
        if not content or content == current:
            continue
        turns.append(content)
        if len(turns) >= limit:
            break
    turns.reverse()
    return turns


def _retrieval_query(text: str, recent: list[dict[str, Any]], *, followup: bool) -> str:
    """Enrich a follow-up with the prior user turn so pronouns resolve to a topic."""
    stripped = text.strip()
    if not followup:
        return stripped
    prior = _previous_user_turns(stripped, recent)
    if not prior:
        return stripped
    return f"{' '.join(prior)} {stripped}".strip()[:600]


def _profile_relevant(query: str, key: str, value: str) -> bool:
    if key_matches_query(query, key):
        return True
    query_tokens = _relevance_tokens(query)
    if not query_tokens:
        return False
    value_tokens = {token.lower() for token in key_tokens(value)}
    if query_tokens & value_tokens:
        return True
    query_concepts = match_concepts(" ".join(sorted(query_tokens)))
    value_concepts = {canonical_key(token) for token in key_tokens(value)}
    value_concepts = {concept for concept in value_concepts if concept}
    return bool(query_concepts & value_concepts)


def _recent_relevant(query: str, content: str) -> bool:
    query_tokens = _relevance_tokens(query)
    if not query_tokens:
        return False
    content_tokens = _relevance_tokens(content)
    if not content_tokens:
        return False
    if query_tokens & content_tokens:
        return True
    query_concepts = match_concepts(" ".join(sorted(query_tokens)))
    content_concepts = match_concepts(" ".join(sorted(content_tokens)))
    return bool(query_concepts & content_concepts)


def _scrub_lines(text: str) -> str:
    """Drop any line that still looks credential-shaped."""
    kept = [
        line for line in (text or "").splitlines() if line.strip() and not contains_secret(line)
    ]
    return "\n".join(kept).strip()


def _clean_prefs(
    relevant: dict[str, str],
    full_prefs: dict[str, str],
    forgotten: set[str],
    forgotten_canonical: set[str],
) -> dict[str, str]:
    cleaned: dict[str, str] = {}
    for key, value in relevant.items():
        if not value or contains_secret(key) or contains_secret(value):
            continue
        canon = canonical_key(key)
        if canon and canon in forgotten_canonical:
            continue
        if sanitize_memory_text(f"{key} = {value}", full_prefs, forgotten).strip():
            cleaned[key] = value
    return cleaned


def _clean_recent(
    recent: list[dict[str, Any]],
    full_prefs: dict[str, str],
    forgotten: set[str],
) -> list[dict[str, str]]:
    cleaned: list[dict[str, str]] = []
    for item in recent:
        content = str(item.get("content") or "").strip()
        if not content or contains_secret(content):
            continue
        sanitized = sanitize_memory_text(content, full_prefs, forgotten).strip()
        if not sanitized:
            continue
        role = "assistant" if item.get("role") == "assistant" else "user"
        cleaned.append({"role": role, "content": sanitized})
    return cleaned


def _trim_lines(text: str, budget: int, *, keep_tail: bool = False) -> str:
    """Trim ``text`` line-wise to ``budget`` characters."""
    text = (text or "").strip()
    if budget <= 0 or not text:
        return ""
    if len(text) <= budget:
        return text
    lines = [line.rstrip() for line in text.splitlines() if line.strip()]
    if not lines:
        return text[-budget:] if keep_tail else text[:budget]
    chosen: list[str] = []
    used = 0
    iterator = reversed(lines) if keep_tail else lines
    for line in iterator:
        add = len(line) + (1 if chosen else 0)
        if used + add > budget:
            if not chosen:
                chosen.append(line[-budget:] if keep_tail else line[:budget])
            break
        chosen.append(line)
        used += add
    if keep_tail:
        chosen.reverse()
    return "\n".join(chosen).strip()


def _split_context_block(block: str) -> tuple[str, str, str]:
    """Split ``assemble_context_block`` output into our three fields."""
    buckets: dict[str, list[str]] = {
        "profile": [],
        "relevant_memory": [],
        "recent_conversation": [],
    }
    current: str | None = None
    for raw_line in (block or "").splitlines():
        line = raw_line.rstrip()
        if line in _BLOCK_HEADERS:
            current = _BLOCK_HEADERS[line]
            continue
        if current is None or not line.strip():
            continue
        # Retrieval-mode annotation is diagnostics, not routing context.
        if line.startswith("(retrieval mode:"):
            continue
        buckets[current].append(line)

    def _join(lines: list[str]) -> str:
        seen: set[str] = set()
        unique: list[str] = []
        for line in lines:
            if line not in seen:
                seen.add(line)
                unique.append(line)
        return "\n".join(unique).strip()

    return (
        _join(buckets["profile"]),
        _join(buckets["relevant_memory"]),
        _join(buckets["recent_conversation"]),
    )


def _render_bounded(
    profile: str,
    relevant_memory: str,
    recent_conversation: str,
    project_context: str,
    recent_tasks: str,
    max_chars: int,
    *,
    followup: bool,
) -> str:
    """Render the five sections within ``max_chars`` (line-aware, deterministic)."""
    if max_chars <= 0:
        return ""
    sections: list[tuple[str, str, str, bool, float]] = [
        ("profile", "[User Profile]", profile.strip(), False, 1.0),
        ("relevant_memory", "[Relevant Memory]", relevant_memory.strip(), False, 2.5),
        (
            "recent_conversation",
            "[Recent Conversation]",
            recent_conversation.strip(),
            True,
            3.2 if followup else 1.6,
        ),
        ("project_context", "[Active Project]", project_context.strip(), False, 1.0),
        ("recent_tasks", "[Recent Tasks]", recent_tasks.strip(), False, 1.4),
    ]
    present = [section for section in sections if section[2]]
    if not present:
        return ""

    header_overhead = sum(len(header) + 1 for _, header, _, _, _ in present) + 2 * (
        len(present) - 1
    )
    if header_overhead >= max_chars:
        combined = "\n".join(body for _, _, body, _, _ in present)
        return combined[:max_chars]

    body_budget = max_chars - header_overhead
    total_weight = sum(weight for _, _, _, _, weight in present)
    blocks: list[str] = []
    spent = 0
    for index, (_, header, body, keep_tail, weight) in enumerate(present):
        remaining = max(0, body_budget - spent)
        if index == len(present) - 1:
            share = remaining
        else:
            share = min(int(body_budget * weight / total_weight), remaining)
        trimmed = _trim_lines(body, share, keep_tail=keep_tail)
        if not trimmed:
            continue
        blocks.append(f"{header}\n{trimmed}")
        spent += len(trimmed)

    rendered = "\n\n".join(blocks)
    return rendered[:max_chars].rstrip()


async def _resolve_owner_user_id(deps: Any, session: AsyncSession) -> uuid.UUID | None:
    """Resolve the configured owner's ``users.id`` (never a non-owner)."""
    for attr in ("owner_user_id", "owner_id"):
        explicit = getattr(deps, attr, None)
        if explicit is not None:
            parsed = _coerce_user_id(explicit)
            if parsed is not None:
                return parsed

    settings = getattr(deps, "settings", None)
    for attr in ("owner_user_id", "owner_id"):
        explicit = getattr(settings, attr, None)
        if explicit is not None:
            parsed = _coerce_user_id(explicit)
            if parsed is not None:
                return parsed

    telegram_id = str(getattr(settings, "owner_telegram_id", "") or "").strip()
    if telegram_id:
        user_id = await session.scalar(
            select(ChannelIdentity.user_id).where(
                ChannelIdentity.channel == "telegram",
                ChannelIdentity.channel_user_id == telegram_id,
            )
        )
        if user_id is not None:
            return user_id if isinstance(user_id, uuid.UUID) else _coerce_user_id(user_id)
    fallback = await session.scalar(select(User.id).where(User.role == "owner").limit(1))
    return fallback if isinstance(fallback, uuid.UUID) else _coerce_user_id(fallback)


async def _resolve_conversation(
    session: AsyncSession,
    user_id: uuid.UUID,
    conversation_id: object | None,
) -> uuid.UUID | None:
    """Owner-scoped conversation resolve; rejects conversations of other owners."""
    requested = _coerce_conversation_id(conversation_id)
    if requested is not None:
        owned = await session.scalar(
            select(Conversation.id).where(
                Conversation.id == requested,
                Conversation.user_id == user_id,
            )
        )
        return owned if isinstance(owned, uuid.UUID) else _coerce_conversation_id(owned)
    found = await session.scalar(
        select(Conversation.id)
        .where(Conversation.user_id == user_id)
        .order_by(
            Conversation.last_message_at.desc().nullslast(),
            Conversation.created_at.desc().nullslast(),
        )
        .limit(1)
    )
    return found if isinstance(found, uuid.UUID) else _coerce_conversation_id(found)


def _recent_limit(deps: Any) -> int:
    settings = getattr(deps, "settings", None)
    raw = getattr(settings, "memory_context_messages", 10)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        return 10
    return max(1, min(value, 20))


def _project_context_section(deps: Any, *, max_chars: int = 600) -> str:
    """Render the owner's durable project summaries (bounded, fail-open).

    Reuses the coding pipeline's owner-key derivation and project root so the
    router sees exactly the projects ``apps.coding_task`` writes. Any failure
    returns an empty string: the routing turn never depends on project state.
    """
    try:
        settings = getattr(deps, "settings", None)
        chat_id = str(getattr(settings, "owner_telegram_id", "") or "")
        if not chat_id:
            return ""
        from apps import project_workspace
        from apps.coding_task import _owner_key, _project_root

        owner = _owner_key(chat_id)
        root = _project_root(deps)
        base = root / owner
        if not base.is_dir():
            return ""
        lines: list[str] = []
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            try:
                meta = project_workspace.load_project(owner, child.name, root=root)
            except Exception:
                continue
            title = str(meta.get("title") or child.name)
            current = meta.get("current_version")
            updated = str(meta.get("updated_at") or "")[:10]
            lines.append(f"- {title} (version: {current}, updated: {updated})")
        if not lines:
            return ""
        return _trim_lines("\n".join(lines[:5]), max_chars)
    except Exception:
        log.debug("routing_context.project_section_failed", exc_info=True)
        return ""


async def _recent_tasks_section(
    session: AsyncSession, user_id: uuid.UUID, *, limit: int = 4, max_chars: int = 700
) -> str:
    """Render the owner's most recent tasks (bounded, read-only, fail-open).

    Gives the router recall of completed research, coding and other tasks —
    including whether artifacts were produced — without exposing any other
    owner's rows (the query filters on ``Task.user_id``).
    """
    try:
        result = await session.execute(
            select(Task.goal, Task.status, Task.finished_at, Task.result)
            .where(Task.user_id == user_id)
            .order_by(Task.created_at.desc())
            .limit(limit)
        )
    except Exception:
        log.debug("routing_context.tasks_section_failed", exc_info=True)
        return ""
    lines: list[str] = []
    for goal, status, finished_at, task_result in result.all():
        artifacts = 0
        if isinstance(task_result, dict):
            artifacts = len(task_result.get("artifacts") or [])
        when = finished_at.strftime("%m-%d") if isinstance(finished_at, datetime) else "running"
        goal_text = _scrub_lines(str(goal or ""))[:120]
        if not goal_text:
            continue
        lines.append(f"- [{status}] {goal_text} ({when}, {artifacts} artifacts)")
    if not lines:
        return ""
    return _trim_lines("\n".join(lines), max_chars)


async def _build_with_session(
    session: AsyncSession,
    user_id: uuid.UUID,
    text: str,
    *,
    conversation_id: object | None,
    max_chars: int,
    recent_limit: int,
    deps: Any | None = None,
) -> RoutingContext:
    conversation = await _resolve_conversation(session, user_id, conversation_id)
    recent_raw: list[dict[str, Any]] = []
    if conversation is not None:
        recent_raw = await load_recent(
            session,
            conversation,
            limit=recent_limit,
            max_chars=max(400, max_chars),
        )

    prefs = await load_preferences(session, user_id)
    forgotten = set(await load_forgotten_keys(session, user_id))
    try:
        forgotten_canonical = set(await memory_v2_forgotten_keys(session, user_id))
    except Exception:
        forgotten_canonical = set()

    followup = _looks_like_followup(text, recent_raw)
    retrieval_query = _retrieval_query(text, recent_raw, followup=followup)

    relevant_prefs = {
        key: value
        for key, value in prefs.items()
        if value and _profile_relevant(retrieval_query, key, value)
    }
    relevant_prefs = _clean_prefs(relevant_prefs, prefs, forgotten, forgotten_canonical)

    if followup:
        selected_recent = recent_raw
    else:
        selected_recent = [
            item
            for item in recent_raw
            if _recent_relevant(retrieval_query, str(item.get("content") or ""))
        ]
    clean_recent = _clean_recent(selected_recent, prefs, forgotten)

    # Existing helper composes profile + chunks + recent + structured knowledge
    # with forgetting/supersession/secret filters. We pass already-filtered
    # inputs and the follow-up-enriched query, then split + bound the result.
    block = await assemble_context_block(
        session, user_id, relevant_prefs, retrieval_query, clean_recent
    )
    profile, relevant_memory, recent_conversation = _split_context_block(block)

    profile = _scrub_lines(profile)
    relevant_memory = _scrub_lines(relevant_memory)
    recent_conversation = _scrub_lines(recent_conversation)

    project_context = _project_context_section(deps) if deps is not None else ""
    recent_tasks = await _recent_tasks_section(session, user_id)

    if max_chars > 0:
        profile = _trim_lines(profile, max_chars)
        relevant_memory = _trim_lines(relevant_memory, max_chars)
        recent_conversation = _trim_lines(recent_conversation, keep_tail=True, budget=max_chars)
        project_context = _trim_lines(project_context, max_chars)
        recent_tasks = _trim_lines(recent_tasks, max_chars)

    rendered = _render_bounded(
        profile,
        relevant_memory,
        recent_conversation,
        project_context,
        recent_tasks,
        max_chars,
        followup=followup,
    )
    return RoutingContext(
        text=text,
        profile=profile,
        relevant_memory=relevant_memory,
        recent_conversation=recent_conversation,
        project_context=project_context,
        recent_tasks=recent_tasks,
        rendered=rendered,
    )


async def build_routing_context(
    deps: Any,
    text: str,
    *,
    max_chars: int = 4000,
) -> RoutingContext:
    """Build owner-scoped, bounded routing context for ``deps``' owner.

    Returns an empty-ish :class:`RoutingContext` (original ``text`` only) when
    the owner cannot be resolved or any DB/memory read fails.
    """
    safe_text = _safe_text(text)
    limit = _safe_max_chars(max_chars)
    if limit <= 0:
        return RoutingContext(text=safe_text)
    try:
        factory = getattr(deps, "session_factory", None)
        if factory is None:
            return RoutingContext(text=safe_text)
        async with factory() as session:
            user_id = await _resolve_owner_user_id(deps, session)
            if user_id is None:
                return RoutingContext(text=safe_text)
            return await _build_with_session(
                session,
                user_id,
                safe_text,
                conversation_id=None,
                max_chars=limit,
                recent_limit=_recent_limit(deps),
                deps=deps,
            )
    except Exception as exc:
        log.warning("routing_context.build_failed", error=type(exc).__name__)
        return RoutingContext(text=safe_text)


async def build_router_context_for_owner(
    deps: Any,
    user_id: object,
    text: str,
    *,
    conversation_id: object | None = None,
    max_chars: int = 4000,
) -> RoutingContext:
    """DB-friendly wrapper when the caller already knows the owner ``user_id``.

    Accepts either a runtime ``deps`` object (with ``session_factory``) or an
    open ``AsyncSession`` as ``deps``. Still strictly owner-scoped and read-only.
    """
    safe_text = _safe_text(text)
    limit = _safe_max_chars(max_chars)
    owner = _coerce_user_id(user_id)
    if limit <= 0 or owner is None:
        return RoutingContext(text=safe_text)
    try:
        factory = getattr(deps, "session_factory", None)
        if factory is not None:
            async with factory() as session:
                return await _build_with_session(
                    session,
                    owner,
                    safe_text,
                    conversation_id=conversation_id,
                    max_chars=limit,
                    recent_limit=_recent_limit(deps),
                    deps=deps,
                )
        if hasattr(deps, "execute") and hasattr(deps, "scalar"):
            return await _build_with_session(
                deps,
                owner,
                safe_text,
                conversation_id=conversation_id,
                max_chars=limit,
                recent_limit=_recent_limit(deps),
                deps=deps,
            )
        return RoutingContext(text=safe_text)
    except Exception as exc:
        log.warning("routing_context.build_failed", error=type(exc).__name__)
        return RoutingContext(text=safe_text)


__all__ = [
    "RoutingContext",
    "build_router_context_for_owner",
    "build_routing_context",
]
