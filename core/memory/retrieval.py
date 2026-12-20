"""Hybrid memory retrieval (Phase 02 Workstream D).

Combines, in one ranked list:

1. exact canonical-key lookup (structured facts),
2. keyword/overlap scoring over facts and episodes,
3. optional semantic similarity, and
4. confidence + recency weighting.

Honesty: the retrieval ``mode`` reports exactly what ran. When no semantic
embedding provider is available the mode is ``keyword+structured`` and
``degraded`` is True. Lexical vectors are never reported as semantic.

Only ``active`` facts that are not expired are eligible, and forgotten keys stay
excluded, so nothing here can resurrect suppressed memory.
"""

from __future__ import annotations

import asyncio
import math
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Protocol

import structlog
from sqlalchemy.ext.asyncio import AsyncSession

from core.memory.bm25 import Bm25Index
from core.memory.embeddings import EmbeddingProvider, build_default_embedding_provider
from core.memory.facts import canonical_key, concept_tokens, key_matches_query, tokens
from core.memory.store import EpisodeRow, FactRow, MemoryStore, build_default_store

log = structlog.get_logger("core.memory.retrieval")

MODE_STRUCTURED_KEYWORD = "keyword+structured"
MODE_HYBRID_SEMANTIC = "hybrid+semantic"

_W_KEYWORD = 0.55
_W_CONFIDENCE = 0.20
_W_RECENCY = 0.15
_W_EXACT = 0.10
_W_SEMANTIC = 0.35
# A fact with no key-concept match is admitted only on a STRONG semantic match.
# Measured: 0.50 admitted unrelated queries ("what should I eat for dinner" ->
# favorite_food, "weather in Dhaka" -> city); 0.62 keeps the paraphrase wins
# ("what food do I love" -> favorite_food) while dropping those.
_SEMANTIC_MIN = 0.62


def _utcnow() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


@dataclass(slots=True)
class RetrievalItem:
    kind: str  # "fact" | "episode"
    text: str
    score: float
    key: str | None = None
    value: str | None = None
    confidence: float | None = None
    status: str | None = None
    source_text: str | None = None
    source_message_id: int | None = None
    provenance: str = ""


@dataclass(slots=True)
class RetrievalResult:
    items: list[RetrievalItem] = field(default_factory=list)
    mode: str = MODE_STRUCTURED_KEYWORD
    degraded: bool = True
    embedding_provider: str = "null"
    semantic_available: bool = False
    semantic_vectors_used: int = 0
    # Why semantic scoring did not run (disabled / tool request / exact match /
    # budget exceeded / …). Kept explicit so the mode is never over-claimed.
    degraded_reason: str | None = None

    def render(self, heading: str = "[Knowledge Base]") -> str:
        """Render for prompt injection, carrying provenance and confidence."""
        if not self.items:
            return ""
        lines = [heading]
        for item in self.items:
            if item.kind == "fact" and item.key:
                prov = f" (সূত্র: {item.provenance})" if item.provenance else ""
                conf = f" [{item.confidence:.2f}]" if item.confidence is not None else ""
                lines.append(f"- {item.key} = {item.value}{conf}{prov}")
            else:
                # Episode provenance is explicit: tool-verified outcomes are
                # distinguished from the user's own account of an experience.
                tag = (
                    " (tool-verified)" if item.provenance == "task_outcome" else " (user-reported)"
                )
                lines.append(f"- {item.text}{tag}")
        if self.degraded:
            lines.append(f"(retrieval mode: {self.mode} — semantic search unavailable)")
        return "\n".join(lines)


@dataclass(slots=True)
class RetrievalPolicy:
    """When (and how long) semantic retrieval may run.

    The deterministic paths are always free and always tried first: exact
    structured recall never needs an embedding, clock/calculator-style requests
    never touch memory embeddings, and a request with no personal-memory signal is
    not worth an embedding call. Semantic scoring then runs inside a hard
    interactive budget; if it does not fit, retrieval degrades to
    structured+keyword rather than stalling the reply.
    """

    semantic_enabled: bool = True
    interactive_budget_ms: int = 800

    @property
    def interactive_budget_seconds(self) -> float:
        return max(0.05, self.interactive_budget_ms / 1000.0)


def _is_tool_request(query: str) -> bool:
    """Clock/calculator/weather/search requests must not trigger embeddings."""
    try:
        from core.agent.executor import realtime_hint

        return realtime_hint(query) is not None
    except Exception:
        return False


def _relates_to_memory(query: str, facts: list[FactRow]) -> bool:
    """True when the query shares a concept with stored memory or is possessive.

    This is what stops an embedding call firing on unrelated questions: a bare
    pronoun is not a signal, but a shared concept (e.g. "food" vs a stored
    ``favorite_food``) or an explicit possession ("my", "আমার", "amar") is.
    """
    concepts = concept_tokens(query)
    if concepts:
        for fact in facts:
            if {t.lower() for t in tokens(fact.key)} & concepts:
                return True
            if {t.lower() for t in tokens(fact.value)} & concepts:
                return True
    lowered = query.lower()
    possession = (
        "my",
        "mine",
        "amar",
        "আমার",
        "আমাকে",
        "amake",
        "amader",
        "do i",
        "am i",
        "did i",
        "kothay",
        "keno",
        "kobe",
    )
    return any(m in lowered for m in possession)


class MemoryRetriever(Protocol):
    """Replaceable retrieval seam."""

    name: str

    async def retrieve(
        self, session: AsyncSession, user_id: object, query: str, *, limit: int = 5
    ) -> RetrievalResult: ...


def _overlap(query_tokens: set[str], text: str) -> float:
    if not query_tokens:
        return 0.0
    cand = {t.lower() for t in tokens(text)}
    if not cand:
        return 0.0
    return len(query_tokens & cand) / len(query_tokens)


def _recency(observed: datetime | None) -> float:
    if observed is None:
        return 0.5
    age_days = max(0.0, (_utcnow() - observed).total_seconds() / 86400.0)
    return 1.0 / (1.0 + age_days / 30.0)


def _cosine(a: list[float], b: list[float]) -> float:
    if not a or not b or len(a) != len(b):
        return 0.0
    dot = sum(x * y for x, y in zip(a, b, strict=False))
    na = math.sqrt(sum(x * x for x in a)) or 1.0
    nb = math.sqrt(sum(y * y for y in b)) or 1.0
    return dot / (na * nb)


class HybridMemoryRetriever:
    """Default retriever: structured + keyword, with optional bounded semantic blend."""

    name = "hybrid"

    def __init__(
        self,
        *,
        store: MemoryStore | None = None,
        embeddings: EmbeddingProvider | None = None,
        min_confidence: float = 0.0,
        policy: RetrievalPolicy | None = None,
    ) -> None:
        self.store = store or build_default_store()
        self.embeddings = embeddings or build_default_embedding_provider()
        self.min_confidence = min_confidence
        self.policy = policy or RetrievalPolicy(semantic_enabled=self.embeddings.is_semantic)

    def _semantic_worth_it(self, query: str, facts: list[FactRow]) -> tuple[bool, str]:
        """Decide whether an embedding call can materially help. Returns (go, reason)."""
        if not self.policy.semantic_enabled:
            return False, "disabled"
        if not query.strip():
            return False, "empty_query"
        if _is_tool_request(query):
            return False, "deterministic_tool_request"
        # Exact structured recall already answers it - an embedding adds nothing.
        if any(key_matches_query(query, f.key) for f in facts):
            return False, "exact_structured_match"
        # Only embed when the query actually relates to stored memory (or is
        # clearly personal). A bare pronoun like "I" is NOT enough: "what should I
        # eat for dinner tonight" must not trigger an embedding call.
        if not _relates_to_memory(query, facts):
            return False, "no_memory_signal"
        return True, "semantic_worthwhile"

    async def _semantic_context(
        self, session: AsyncSession, user_id: object, query: str
    ) -> tuple[list[float] | None, dict[int, list[float]], dict[int, list[float]], int, str | None]:
        """Embed the query + load vectors inside the interactive budget.

        Returns (query_vector, fact_vectors, episode_vectors, used, degraded_reason).
        Any budget overrun/timeout degrades to keyword-only instead of stalling a
        reply; the provider itself never retries, so this cannot loop.
        """
        try:
            return await asyncio.wait_for(
                self._semantic_context_inner(session, user_id, query),
                timeout=self.policy.interactive_budget_seconds,
            )
        except TimeoutError:
            log.warning(
                "memory.semantic_budget_exceeded", budget_ms=self.policy.interactive_budget_ms
            )
            return None, {}, {}, 0, "interactive_budget_exceeded"

    async def _semantic_context_inner(
        self, session: AsyncSession, user_id: object, query: str
    ) -> tuple[list[float] | None, dict[int, list[float]], dict[int, list[float]], int, str | None]:
        embedded = await self.embeddings.embed([query])
        if not embedded:
            return None, {}, {}, 0, "embedding_unavailable"
        fact_vecs = await self.store.load_vectors(
            session, user_id, self.embeddings.model_id, "fact"
        )
        episode_vecs = await self.store.load_vectors(
            session, user_id, self.embeddings.model_id, "episode"
        )
        return embedded[0], fact_vecs, episode_vecs, 0, None

    async def retrieve(
        self, session: AsyncSession, user_id: object, query: str, *, limit: int = 5
    ) -> RetrievalResult:
        query_tokens = {t.lower() for t in tokens(query)}
        canon_query = canonical_key(query) if query.strip() else ""

        facts: list[FactRow] = await self.store.active_facts(session, user_id, limit=200)
        episodes: list[EpisodeRow] = await self.store.episodes(session, user_id, limit=100)

        # Semantic capability requires a genuinely SEMANTIC provider that is
        # reachable now (cached probe), AND a policy decision that it is worth it.
        provider_ready = bool(
            self.embeddings.is_semantic and await self.embeddings.ensure_available()
        )
        worth_it, reason = self._semantic_worth_it(query, facts)
        semantic_available = bool(provider_ready and worth_it)
        degraded_reason: str | None = None if semantic_available else reason

        q_vec: list[float] | None = None
        fact_vecs: dict[int, list[float]] = {}
        episode_vecs: dict[int, list[float]] = {}
        semantic_vectors_used = 0
        if semantic_available:
            q_vec, fact_vecs, episode_vecs, _, overrun = await self._semantic_context(
                session, user_id, query
            )
            if overrun is not None:
                # Budget blown mid-flight: finish with structured+keyword only.
                semantic_available = False
                degraded_reason = overrun
                q_vec, fact_vecs, episode_vecs = None, {}, {}

        # BM25-lite (AgentMemory technique): rare query terms weigh more and
        # long documents are normalised. Built over the rows already loaded —
        # no extra query, no service, no duplicate store.
        fact_texts = [f"{fact.key} {fact.value}" for fact in facts]
        episode_texts = [f"{episode.keywords or ''} {episode.summary}" for episode in episodes]
        fact_bm25 = Bm25Index(fact_texts)
        episode_bm25 = Bm25Index(episode_texts)

        scored: list[RetrievalItem] = []
        for fact_index, fact in enumerate(facts):
            if fact.confidence < self.min_confidence:
                continue
            exact = 1.0 if (canon_query and fact.key == canon_query) else 0.0
            kw = max(
                _overlap(query_tokens, f"{fact.key} {fact.value}"),
                fact_bm25.normalised(query, fact_index),
            )
            sem = 0.0
            if semantic_available and q_vec is not None:
                stored = fact_vecs.get(int(fact.id))
                if stored:
                    semantic_vectors_used += 1
                    sem = _cosine(q_vec, stored)
            # Precision guard: require the fact key to match the query concepts, OR
            # a strong semantic match (paraphrase / cross-language recall). Without
            # any guard the confidence+recency terms alone made unrelated facts match.
            if not key_matches_query(query, fact.key) and sem < _SEMANTIC_MIN:
                continue
            score = (
                _W_KEYWORD * kw
                + _W_CONFIDENCE * fact.confidence
                + _W_RECENCY * _recency(fact.observed_at)
                + _W_EXACT * exact
                + _W_SEMANTIC * sem
            )
            if score <= 0.0:
                continue
            prov = (fact.source_text or "").strip()
            scored.append(
                RetrievalItem(
                    kind="fact",
                    text=f"{fact.key} = {fact.value}",
                    key=fact.key,
                    value=fact.value,
                    confidence=fact.confidence,
                    status=fact.status,
                    score=score,
                    source_text=prov[:160] or None,
                    source_message_id=fact.source_message_id,
                    provenance=(prov[:60] if prov else ""),
                )
            )

        for episode_index, episode in enumerate(episodes):
            kw = max(
                _overlap(query_tokens, f"{episode.keywords or ''} {episode.summary}"),
                episode_bm25.normalised(query, episode_index),
            )
            sem = 0.0
            if semantic_available and q_vec is not None:
                stored = episode_vecs.get(int(episode.id))
                if stored:
                    semantic_vectors_used += 1
                    sem = _cosine(q_vec, stored)
            if kw <= 0.0 and sem <= 0.0:
                continue
            score = (
                _W_KEYWORD * kw
                + _W_CONFIDENCE * episode.salience
                + _W_RECENCY * _recency(episode.occurred_at)
                + _W_SEMANTIC * sem
            )
            scored.append(
                RetrievalItem(
                    kind="episode",
                    text=episode.summary,
                    confidence=episode.salience,
                    score=score,
                    source_message_id=episode.source_message_id,
                    provenance=episode.kind,
                )
            )

        scored.sort(key=lambda i: i.score, reverse=True)
        mode = MODE_HYBRID_SEMANTIC if semantic_available else MODE_STRUCTURED_KEYWORD
        return RetrievalResult(
            items=scored[:limit],
            mode=mode,
            degraded=not semantic_available,
            embedding_provider=self.embeddings.name,
            semantic_available=semantic_available,
            semantic_vectors_used=semantic_vectors_used,
            degraded_reason=degraded_reason,
        )


def build_default_retriever(
    *,
    embeddings: EmbeddingProvider | None = None,
    store: MemoryStore | None = None,
    policy: RetrievalPolicy | None = None,
) -> MemoryRetriever:
    """Default retriever. When no policy is given, the interactive budget comes
    from ``MEMORY_INTERACTIVE_BUDGET_MS`` and semantic use follows the provider."""
    from core.memory.embeddings import interactive_budget_ms

    provider = embeddings or build_default_embedding_provider()
    return HybridMemoryRetriever(
        store=store,
        embeddings=provider,
        policy=policy
        or RetrievalPolicy(
            semantic_enabled=provider.is_semantic,
            interactive_budget_ms=interactive_budget_ms(),
        ),
    )
