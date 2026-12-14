"""Replaceable embedding providers (Phase 02 Workstreams B/D).

Honesty rule: keyword-only retrieval MUST NOT be labelled as vector or semantic
search. Providers declare ``is_semantic``; a lexical hashing vector is explicitly
``is_semantic = False``, and the null provider (the default when no model is
configured) means "no embedding capability" so callers report DEGRADED mode.

``OllamaEmbeddingProvider`` implements the real local semantic path (default
``bge-m3``): 1024-dim, multilingual (Bengali-capable), MIT-licensed, and served by
the EXISTING local Ollama install. It never transmits data off-host, bounds its
timeout and concurrency, and documents that it must not be called inside a
database write transaction.
"""

from __future__ import annotations

import asyncio
import hashlib
import math
import os
import time
from typing import Protocol

import structlog

log = structlog.get_logger("core.memory.embeddings")


class EmbeddingProvider(Protocol):
    """Replaceable embedding seam."""

    name: str
    dim: int
    is_semantic: bool
    model_id: str

    @property
    def available(self) -> bool: ...

    async def ensure_available(self) -> bool:
        """Probe (cached) whether the provider can actually embed right now."""
        ...

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        """Return one vector per text, or None when unavailable (degraded)."""
        ...


class NullEmbeddingProvider:
    """Default: no embedding capability. Callers must report degraded mode."""

    name = "null"
    dim = 0
    is_semantic = False
    model_id = "none"

    @property
    def available(self) -> bool:
        return False

    async def ensure_available(self) -> bool:
        return False

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        return None


class LexicalHashingEmbeddingProvider:
    """Deterministic bag-of-words hashing vector.

    This is **lexical, not semantic**: identical tokens hash together, but it has
    no notion of meaning. ``is_semantic`` is False so nothing downstream may
    present its output as semantic/vector search.
    """

    name = "lexical-hash"
    is_semantic = False
    model_id = "lexical-hash-v1"

    def __init__(self, dim: int = 256) -> None:
        self.dim = dim

    @property
    def available(self) -> bool:
        return True

    async def ensure_available(self) -> bool:
        return True

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        from core.memory.facts import tokens

        out: list[list[float]] = []
        for text in texts:
            vec = [0.0] * self.dim
            for tok in tokens(text):
                h = int(hashlib.sha256(tok.lower().encode("utf-8")).hexdigest(), 16)
                vec[h % self.dim] += 1.0
            norm = math.sqrt(sum(v * v for v in vec)) or 1.0
            out.append([v / norm for v in vec])
        return out


class OllamaEmbeddingProvider:
    """Local-only semantic embeddings via the EXISTING Ollama install.

    Safety properties:

    - **Local only:** talks to ``OLLAMA_BASE_URL`` (default 127.0.0.1); nothing is
      sent to an external provider.
    - **Bounded:** a hard per-request timeout and a concurrency semaphore. The
      default timeout is generous (90 s) because the FIRST call must load a 1.2 GB
      model from disk on this hardware - measured cold-start exceeded 20 s and
      produced ReadTimeouts at that limit.
    - **Versioned identity:** ``model_id`` + ``dim`` travel with every vector, so a
      model change is a reindex, never a silent dimension mismatch.
    - **Degraded-safe:** any error returns ``None`` so callers fall back to
      keyword-only and label the mode honestly.
    - **Transaction discipline:** performs network I/O, so callers MUST NOT invoke
      it inside a database write transaction.
    """

    is_semantic = True
    name = "ollama"

    def __init__(
        self,
        model_id: str = "bge-m3:latest",
        dim: int = 1024,
        *,
        base_url: str | None = None,
        timeout: float = 90.0,
        max_concurrency: int = 1,
        probe_ttl_seconds: float = 60.0,
    ) -> None:
        self.model_id = model_id
        self.dim = dim
        self.base_url = (
            base_url or os.environ.get("OLLAMA_BASE_URL") or "http://127.0.0.1:11434"
        ).rstrip("/")
        self.timeout = timeout
        self._sem = asyncio.Semaphore(max_concurrency)
        self._probe_ttl = probe_ttl_seconds
        self._probe_at = 0.0
        self._probe_ok = False
        self.last_error: str | None = None

    @property
    def available(self) -> bool:
        return self._probe_ok

    async def ensure_available(self) -> bool:
        now = time.monotonic()
        if now - self._probe_at < self._probe_ttl:
            return self._probe_ok
        self._probe_at = now
        try:
            import httpx

            async with httpx.AsyncClient(timeout=5.0) as client:
                resp = await client.get(f"{self.base_url}/api/tags")
                models = {m.get("name") for m in (resp.json().get("models") or [])}
            self._probe_ok = self.model_id in models or self.model_id.split(":")[0] in {
                (m or "").split(":")[0] for m in models
            }
            if not self._probe_ok:
                self.last_error = f"model {self.model_id} not present in Ollama"
        except Exception as exc:
            self._probe_ok = False
            self.last_error = f"ollama probe failed: {type(exc).__name__}"
        return self._probe_ok

    async def embed(self, texts: list[str]) -> list[list[float]] | None:
        if not texts:
            return []
        try:
            import httpx

            async with self._sem:
                async with httpx.AsyncClient(timeout=self.timeout) as client:
                    resp = await client.post(
                        f"{self.base_url}/api/embed",
                        json={"model": self.model_id, "input": texts},
                    )
                    resp.raise_for_status()
                    payload = resp.json()
            vectors = payload.get("embeddings")
            if not isinstance(vectors, list) or len(vectors) != len(texts):
                self.last_error = "unexpected embed payload shape"
                return None
            for vec in vectors:
                if not isinstance(vec, list) or len(vec) != self.dim:
                    self.last_error = f"dimension mismatch: expected {self.dim}"
                    return None
            self.last_error = None
            return vectors
        except Exception as exc:
            self.last_error = f"embed failed: {type(exc).__name__}"
            log.warning("embeddings.ollama_failed", error=self.last_error)
            return None


def _env_flag(name: str) -> bool:
    return (os.environ.get(name) or "").strip().lower() in {"1", "true", "yes", "on"}


def semantic_enabled() -> bool:
    """Semantic memory is opt-in via ``MEMORY_SEMANTIC_ENABLED`` (or the older
    ``SAHAYAK_EMBEDDINGS=ollama``). Default OFF keeps the deterministic path."""
    if _env_flag("MEMORY_SEMANTIC_ENABLED"):
        return True
    return (os.environ.get("SAHAYAK_EMBEDDINGS") or "").strip().lower() == "ollama"


def interactive_budget_ms() -> int:
    try:
        return max(50, int(os.environ.get("MEMORY_INTERACTIVE_BUDGET_MS") or 800))
    except (TypeError, ValueError):
        return 800


def build_default_embedding_provider() -> EmbeddingProvider:
    """Default provider.

    Returns the real local semantic provider only when explicitly enabled;
    otherwise the null provider, so the system runs in the honest degraded
    (keyword + structured) mode by default.
    """
    if not semantic_enabled():
        return NullEmbeddingProvider()
    try:
        dim = int(os.environ.get("MEMORY_EMBEDDING_DIM") or 1024)
        timeout = float(os.environ.get("MEMORY_EMBED_TIMEOUT_SECONDS") or 90.0)
    except (TypeError, ValueError):
        dim, timeout = 1024, 90.0
    return OllamaEmbeddingProvider(
        model_id=os.environ.get("MEMORY_EMBEDDING_MODEL") or "bge-m3:latest",
        dim=dim,
        timeout=timeout,
    )


# Documented local options (bge-m3 installed; nomic NOT installed).
LOCAL_EMBEDDING_OPTIONS: tuple[dict[str, object], ...] = (
    {
        "provider": "ollama:bge-m3:latest",
        "dim": 1024,
        "semantic": True,
        "installed": True,
        "size": "1.2 GB (F16, 566.7M params)",
        "licence": "MIT (verified from the Ollama model card)",
        "notes": "multilingual, Bengali-capable; needs the 1024-dim memory_embeddings store",
    },
    {
        "provider": "ollama:nomic-embed-text",
        "dim": 768,
        "semantic": True,
        "installed": False,
        "size": "~275 MB",
        "licence": "Apache-2.0 (verify at adoption time)",
        "notes": "lighter alternative; English-leaning, Bengali support weaker than bge-m3",
    },
)
