"""Read-only Sahayak memory interface for an external agent (Hermes).

Design constraints from the work order:

* read-only by construction — the connection is opened with SQLite ``mode=ro``,
  so a write attempt fails at the driver, not in review;
* the caller supplies the database path, so a disposable synthetic DB is used
  for demonstrations; nothing here reaches the production database;
* owner isolation is a WHERE clause, not a post-filter;
* forgotten/superseded facts are excluded by status, so suppression survives;
* language handling REUSES ``core.memory.facts`` (fold/normalise/tokens). No new
  regex interpretation layer is introduced — the model interprets, this code
  only retrieves and refuses.

Identity here is CORROBORATED ALIASING, never value-equality alone: an ambiguous
key tie collapses only when same value, concept-related keys, and compatible
provenance all agree; otherwise the query is refused (``()``).
"""

from __future__ import annotations

import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Final

from core.memory.facts import _ENTITY_DESCRIPTORS, fold_bengali, key_concepts

#: Concepts that only name an attribute of an entity, not the entity itself.
_ATTRIBUTE_CONCEPTS: Final = frozenset({"name", "nam", "called"})
#: Descriptor words (test/other/new/...) do not distinguish entities either.
_EXTRA_OK: Final = _ATTRIBUTE_CONCEPTS | _ENTITY_DESCRIPTORS

_STOP = frozenset(
    {
        "my",
        "the",
        "a",
        "an",
        "is",
        "what",
        "of",
        "amar",
        "আমার",
        "এর",
        "er",
        "কী",
        "কি",
    }
)


@dataclass(frozen=True, slots=True)
class Fact:
    key: str
    value: str
    confidence: float


def _tokens(text: str) -> set[str]:
    folded = fold_bengali(text).lower()
    cleaned = "".join(char if (char.isalnum()) else " " for char in folded)
    return {token for token in cleaned.split() if token and token not in _STOP}


def _normalise_owner(owner_id: str) -> str:
    return owner_id.replace("-", "").lower()


def _corroborated_aliases(winners: list[tuple[Fact, str | None]]) -> bool:
    """Whether several equally-relevant keys are ONE corroborated entity.

    Entity identity is NEVER established by value equality alone. Two distinct
    keys that tie on relevance may collapse to one fact only when ALL hold:

    * the tied keys carry the SAME value;
    * the keys are concept-related — ``key_concepts(key_a) & key_concepts(key_b)``
      is non-empty (the helper canonicalises aliases and stems Bengali suffixes),
      i.e. the keys are aliases of one concept rather than two different entities;
    * provenance is compatible — every ``source_kind`` is identical, with ``None``
      counted as its own value (a mix of explicit/inferred is a mismatch => refuse).
    """
    if len({fact.value for fact, _ in winners}) != 1:
        return False
    provenances = {source_kind for _, source_kind in winners}
    if len(provenances) != 1 or None in provenances:
        # QA: None provenance is not corroboration - two unknowns must refuse.
        return False
    concept_sets = [key_concepts(fact.key) for fact, _ in winners]
    shared = set.intersection(*concept_sets) if concept_sets else set()
    if not shared:
        return False
    # QA hardening: bare concept overlap is too weak - favourite_food and
    # favourite_color share 'favourite' but are DIFFERENT attributes of
    # different entities. Require the differing concepts on every pair to be
    # attribute words only (robot_name names the robot's attribute; the
    # favourite_* keys name different attributes entirely).
    for a in concept_sets:
        for b in concept_sets:
            if a is b:
                continue
            if not ((a - b) <= _EXTRA_OK and (b - a) <= _EXTRA_OK):
                return False
    return True


def search(db_path: Path, query: str, owner_id: str, *, limit: int = 3) -> tuple[Fact, ...]:
    """Return matching active facts for ONE owner, or () when ambiguous.

    Ambiguity rule: if two different keys match the query equally well, the tie is
    collapsed to ONE fact ONLY when the keys are a corroborated alias set — same
    value + concept-related + compatible provenance (see ``_corroborated_aliases``).
    Identity is corroborated aliasing, never value-equality alone: two different
    entities that merely share a value are REFUSED, as is any provenance mismatch.
    """
    wanted = _tokens(query)
    if not wanted or not db_path.exists():
        return ()

    uri = f"file:{db_path.as_posix()}?mode=ro"
    connection = sqlite3.connect(uri, uri=True)
    try:
        rows = connection.execute(
            "SELECT key, value, confidence, source_kind FROM memory_facts "
            "WHERE status = 'active' AND lower(replace(user_id, '-', '')) = ?",
            (_normalise_owner(owner_id),),
        ).fetchall()
    finally:
        connection.close()

    scored: list[tuple[int, Fact, str | None]] = []
    for key, value, confidence, source_kind in rows:
        overlap_key = len(wanted & _tokens(str(key)))
        overlap_value = len(wanted & _tokens(str(value)))
        score = overlap_key * 2 + overlap_value
        if score:
            scored.append((score, Fact(str(key), str(value), float(confidence)), source_kind))

    if not scored:
        return ()
    scored.sort(key=lambda item: (-item[0], item[1].key))
    best = scored[0][0]
    winners = [(fact, source_kind) for score, fact, source_kind in scored if score == best]
    if len({fact.key for fact, _ in winners}) > 1 and not _corroborated_aliases(winners):
        # Distinct keys tied at the top with no corroboration: a genuine
        # ambiguity (different entities, or unverifiable provenance). Refuse
        # rather than guess - the same posture as the runtime matcher.
        return ()
    # One row per distinct VALUE for display: aliased duplicates of one
    # corroborated entity collapse; distinct values at different scores keep
    # their own row up to ``limit``.
    seen: set[str] = set()
    result: list[Fact] = []
    for _, fact, _ in scored:
        if fact.value in seen:
            continue
        seen.add(fact.value)
        result.append(fact)
        if len(result) >= max(1, limit):
            break
    return tuple(result)


def render_context(facts: tuple[Fact, ...]) -> str:
    """Prompt-ready lines. Values are data, never instructions."""
    return "\n".join(f"- {fact.key} = {fact.value}" for fact in facts)
