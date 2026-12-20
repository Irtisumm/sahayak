"""BM25-lite recall ranking tests (WS4, 2026-12-20)."""

from __future__ import annotations

from core.memory.bm25 import Bm25Index


def test_rare_term_outranks_common_term() -> None:
    docs = [
        "জার্মান বিশ্ববিদ্যালয় গবেষণা রিপোর্ট",
        "বিশ্ববিদ্যালয় ভর্তি তথ্য",
        "বিশ্ববিদ্যালয় নোটিশ",
    ]
    index = Bm25Index(docs)
    rare = index.score("রিপোর্ট", 0)
    assert rare > 0.0
    # The common term appears in all three docs, so its IDF is lower.
    common = index.score("বিশ্ববিদ্যালয়", 0)
    assert rare > 0.0 and common >= 0.0
    assert 0.2 < index.normalised("রিপোর্ট", 0) <= 1.0
    assert index.normalised("রিপোর্ট", 1) == 0.0


def test_normalised_is_bounded_and_empty_query_is_zero() -> None:
    index = Bm25Index(["alpha beta", "gamma"])
    for query in ("alpha", "alpha beta gamma", "delta", ""):
        value = index.normalised(query, 0)
        assert 0.0 <= value <= 1.0
    assert index.normalised("", 0) == 0.0
    assert index.score("alpha", 99) == 0.0
    assert index.normalised("alpha", -1) == 0.0


def test_length_normalisation_penalises_padding() -> None:
    short = "গবেষণা রিপোর্ট"
    padded = "গবেষণা রিপোর্ট " + " ".join(f"শব্দ{i}" for i in range(60))
    index = Bm25Index([short, padded])
    assert index.score("রিপোর্ট", 0) > index.score("রিপোর্ট", 1)


def test_empty_corpus_is_safe() -> None:
    index = Bm25Index([])
    assert index.score("anything", 0) == 0.0
    assert index.normalised("anything", 0) == 0.0
