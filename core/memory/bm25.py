"""Small pure-Python BM25 scorer for memory recall ranking.

Technique adopted from AgentMemory (rohitg00/agentmemory, Apache-2.0): keyless
lexical ranking where rare query terms carry more weight and long documents
are length-normalised. It runs entirely in-process over rows already loaded
from SQLite — no service, daemon, vector store or external embedding call is
introduced, and Sahayak's existing tables remain the single source of truth.
"""

from __future__ import annotations

import math
from collections import Counter
from collections.abc import Sequence

from core.memory.facts import tokens


class Bm25Index:
    """BM25 over a small in-memory corpus of already-fetched memory texts."""

    def __init__(self, documents: Sequence[str], *, k1: float = 1.5, b: float = 0.75) -> None:
        self.k1 = k1
        self.b = b
        self._docs: list[Counter[str]] = []
        self._lengths: list[int] = []
        self._doc_freq: Counter[str] = Counter()
        for text in documents:
            counts = Counter(token.lower() for token in tokens(text) if token.strip())
            self._docs.append(counts)
            self._lengths.append(sum(counts.values()))
            for term in counts:
                self._doc_freq[term] += 1
        self._n = len(self._docs)
        self._avgdl = (sum(self._lengths) / self._n) if self._n else 0.0

    def _idf(self, term: str) -> float:
        df = self._doc_freq.get(term, 0)
        return math.log(1.0 + (self._n - df + 0.5) / (df + 0.5))

    def score(self, query: str, index: int) -> float:
        """Raw BM25 score of document ``index`` for ``query``."""

        if not (0 <= index < self._n) or self._avgdl <= 0:
            return 0.0
        counts = self._docs[index]
        length = self._lengths[index] or 1
        total = 0.0
        query_terms = {token.lower() for token in tokens(query) if token.strip()}
        for term in query_terms:
            tf = counts.get(term, 0)
            if tf <= 0:
                continue
            norm = (
                tf
                * (self.k1 + 1.0)
                / (tf + self.k1 * (1.0 - self.b + self.b * length / self._avgdl))
            )
            total += self._idf(term) * norm
        return total

    def normalised(self, query: str, index: int) -> float:
        """BM25 score mapped to 0..1 so it can blend with the other weights."""

        query_terms = {token.lower() for token in tokens(query) if token.strip()}
        if not query_terms or not (0 <= index < self._n):
            return 0.0
        ceiling = sum(self._idf(term) * (self.k1 + 1.0) for term in query_terms)
        if ceiling <= 0.0:
            return 0.0
        return min(1.0, self.score(query, index) / ceiling)
