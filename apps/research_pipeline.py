"""Generic source-grounded research pipeline for Phase 7A.

The pipeline is intentionally dependency-injected: search, page fetching and
optional LLM synthesis are callables supplied by the caller.  Tests use fakes,
so this module performs no network or model calls.  Evidence grading,
URL validation and JSONL persistence reuse :mod:`apps.research_evidence`.

Stages:

1. :func:`plan_queries` — 3–5 focused queries from a topic.
2. :func:`parse_search_results` — parse the existing ``web_search`` text format.
3. :func:`fetch_and_assess` — validate URL, fetch via injected fetcher, grade
   the page (rejecting empty, blocked, login and wrong-subject pages).
4. :func:`persist_evidence` — append evidence to ``<task_dir>/evidence.jsonl``.
5. :func:`build_synthesis_messages` — evidence-only synthesis prompt with full
   URLs, access dates and explicit gaps.
6. :func:`write_report_artifact` — atomic report file under the task dir.

:func:`run_research_pipeline` wires the stages together and returns an honest
partial result when fewer than two verified sources exist.
"""

from __future__ import annotations

import hashlib
import html
import json
import os
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TypedDict

from apps.research_evidence import (
    EMPTY_SHA256,
    EVIDENCE_FILENAME,
    SourceEvidence,
    append_evidence_jsonl,
    assess_source,
    load_verified_sources,
    render_source_list,
    validate_source_url,
)

RESEARCH_SCHEMA = "sahayak.phase07.research.v1"
REPORT_FILENAME = "research_report.md"
MIN_VERIFIED_SOURCES = 2
DEFAULT_MAX_FETCHES = 8
MAX_FETCHES_LIMIT = DEFAULT_MAX_FETCHES
_MAX_QUERY_CHARS = 300
_MAX_TOPIC_CHARS = 220

_BLOCKED_STATUS_CODES = frozenset({401, 403, 407, 429, 451})
_EMPTY_STATUS_CODES = frozenset({204, 404, 410})
_SOURCE_MARKER = " (source: "
_NEWS_PREFIX = "(news)"

_SYNTHESIS_SYSTEM_PROMPT = (
    "You are a careful research analyst. Write only claims supported by the "
    "verified sources provided by the user. Cite every factual statement with "
    "the source's full absolute URL and access date exactly as listed. Never "
    "invent sources, URLs, figures, quotes or page contents. Distinguish what "
    "the sources state from your own inference. If the evidence is incomplete, "
    "conflicting or uncertain, say so explicitly in a 'Gaps and uncertainties' "
    "section. Keep the report focused on the requested topic."
)


class SearchRecord(TypedDict):
    """One parsed search result in the ``web_search`` text format."""

    title: str
    snippet: str
    url: str


@dataclass(frozen=True)
class FetchedPage:
    """Page content returned by an injected fetcher.

    ``text`` is expected to be extracted readable text (not raw HTML).
    ``url`` is the final URL after redirects when available; otherwise the
    requested URL is used.  ``status_hint`` may be ``blocked``, ``empty``,
    ``irrelevant`` or ``verified``; ``status_code`` is used to infer a blocked
    or empty status when no explicit hint is supplied.
    """

    url: str | None = None
    title: str = ""
    text: str = ""
    status_hint: str | None = None
    status_code: int | None = None
    publisher: str = ""


@dataclass(frozen=True)
class ReportArtifact:
    """Verified metadata for the written Markdown report artifact."""

    path: str
    filename: str
    size: int
    sha256: str
    partial: bool
    verified_source_count: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "path": self.path,
            "filename": self.filename,
            "size": self.size,
            "sha256": self.sha256,
            "partial": self.partial,
            "verified_source_count": self.verified_source_count,
        }


Fetcher = Callable[[str], object]
Synthesizer = Callable[[list[dict[str, str]]], str]


def _clean_topic(topic: str) -> str:
    if not isinstance(topic, str):
        raise ValueError("research topic must be a string")
    cleaned = " ".join(topic.split())
    if not cleaned:
        raise ValueError("research topic must not be empty")
    return cleaned


def plan_queries(topic: str) -> list[str]:
    """Return 3–5 focused, de-duplicated search queries for ``topic``.

    The queries combine the topic with primary-source, requirements and data
    angles without calling any model or search service.
    """
    cleaned = _clean_topic(topic)
    base = cleaned[:_MAX_TOPIC_CHARS].rstrip()
    templates = (
        base,
        f"{base} official primary source",
        f"{base} official site",
        f"{base} requirements deadlines",
        f"{base} statistics data",
    )
    queries: list[str] = []
    seen: set[str] = set()
    for raw in templates:
        query = " ".join(raw.split())[:_MAX_QUERY_CHARS].rstrip()
        key = query.casefold()
        if query and key not in seen:
            seen.add(key)
            queries.append(query)
    return queries


def parse_search_results(text: str) -> list[SearchRecord]:
    """Parse the existing ``core.tools.builtin.web_search`` text output.

    The tool emits a header followed by lines like::

        - Title: snippet (source: https://example.org/page)
        - (news) Headline (source: https://news.example.org/item)

    Only lines with a source URL are returned; malformed/header lines and the
    "no results" message are ignored.  Results are de-duplicated by URL while
    preserving order.
    """
    if not isinstance(text, str):
        raise ValueError("search results must be a string")
    records: list[SearchRecord] = []
    seen_urls: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line.startswith("- "):
            continue
        body = line[2:].strip()
        if not body:
            continue
        url = ""
        if _SOURCE_MARKER in body and body.endswith(")"):
            body_part, source_part = body.rsplit(_SOURCE_MARKER, 1)
            candidate = source_part[:-1].strip()
            if candidate:
                url = html.unescape(candidate).strip()
                body = body_part.strip()
        if not url:
            continue
        is_news = body.startswith(_NEWS_PREFIX)
        if is_news:
            body = body[len(_NEWS_PREFIX) :].strip()
        if is_news or ": " not in body:
            title = body
            snippet = ""
        else:
            title_part, _, snippet_part = body.partition(": ")
            title = title_part.strip()
            snippet = snippet_part.strip()
        title = html.unescape(title).strip()
        snippet = html.unescape(snippet).strip()
        if not title:
            title = url
        key = url.casefold()
        if key in seen_urls:
            continue
        seen_urls.add(key)
        records.append({"title": title, "snippet": snippet, "url": url})
    return records


def _coerce_status_code(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _coerce_fetched_page(result: object) -> FetchedPage:
    if isinstance(result, FetchedPage):
        return result
    if result is None:
        return FetchedPage(status_hint="empty")
    if isinstance(result, str):
        return FetchedPage(text=result)
    if isinstance(result, Mapping):
        data: Mapping[str, Any] = result
        title = data.get("title", "")
        publisher = data.get("publisher", data.get("site_name", ""))
        text = data.get("text")
        if text is None:
            text = data.get("content", data.get("body", ""))
        raw_url = data.get("url", data.get("final_url"))
        raw_hint = data.get("status_hint", data.get("status"))
        return FetchedPage(
            url=raw_url if isinstance(raw_url, str) and raw_url.strip() else None,
            title=title if isinstance(title, str) else "",
            text=text if isinstance(text, str) else "",
            status_hint=raw_hint if isinstance(raw_hint, str) else None,
            status_code=_coerce_status_code(data.get("status_code")),
            publisher=publisher if isinstance(publisher, str) else "",
        )
    if isinstance(result, tuple):
        if len(result) == 2:
            raw_title, raw_text = result
            return FetchedPage(
                title=raw_title if isinstance(raw_title, str) else "",
                text=raw_text if isinstance(raw_text, str) else "",
            )
        if len(result) == 3:
            raw_title, raw_text, raw_hint = result
            return FetchedPage(
                title=raw_title if isinstance(raw_title, str) else "",
                text=raw_text if isinstance(raw_text, str) else "",
                status_hint=raw_hint if isinstance(raw_hint, str) else None,
            )
        raise TypeError("fetcher tuple must be (title, text) or (title, text, status_hint)")
    raise TypeError(f"unsupported fetcher result type: {type(result).__name__}")


def _hint_from_status_code(status_code: int) -> str | None:
    if status_code in _BLOCKED_STATUS_CODES:
        return "blocked"
    if status_code in _EMPTY_STATUS_CODES:
        return "empty"
    if status_code in (408, 429) or status_code >= 500:
        return "unavailable"
    if status_code >= 400:
        return "empty"
    return None


def fetch_and_assess(url: str, topic: str, fetcher: Fetcher) -> SourceEvidence:
    """Fetch one URL with ``fetcher`` and grade it via ``assess_source``.

    The URL is validated before the fetcher is called.  Invalid URLs raise
    ``ValueError``.  Fetch failures are recorded honestly as ``empty`` evidence
    rather than crashing the pipeline.  Empty, blocked/login and wrong-subject
    pages are returned with their non-verified status so they can be persisted
    for provenance but never cited.
    """
    if not callable(fetcher):
        raise TypeError("fetcher must be callable")
    cleaned_topic = _clean_topic(topic)
    valid_url = validate_source_url(url)
    try:
        raw_page = fetcher(valid_url)
    except Exception:
        return assess_source(valid_url, "", "", cleaned_topic, status_hint="unavailable")
    page = _coerce_fetched_page(raw_page)

    evidence_url = valid_url
    if page.url:
        try:
            evidence_url = validate_source_url(page.url)
        except ValueError:
            evidence_url = valid_url

    status_hint = page.status_hint
    if status_hint is None and page.status_code is not None:
        status_hint = _hint_from_status_code(page.status_code)
    return assess_source(
        evidence_url,
        page.title,
        page.text,
        cleaned_topic,
        status_hint=status_hint,
        publisher=page.publisher,
        requested_url=valid_url,
    )


def persist_evidence(
    task_dir: str | os.PathLike[str],
    evidence: SourceEvidence,
) -> Path:
    """Persist one evidence record as JSONL under ``task_dir``."""
    return append_evidence_jsonl(task_dir, evidence)


def _is_usable_verified(evidence: SourceEvidence) -> bool:
    return (
        evidence.status == "verified"
        and bool(evidence.excerpt.strip())
        and evidence.content_sha256.lower() != EMPTY_SHA256
    )


def _evidence_to_dict(evidence: SourceEvidence) -> dict[str, Any]:
    return {
        "url": evidence.url,
        "title": evidence.title,
        "accessed_at": evidence.accessed_at,
        "status": evidence.status,
        "content_sha256": evidence.content_sha256,
        "excerpt": evidence.excerpt,
        "claims": list(evidence.claims),
        "publisher": evidence.publisher,
        "classification": evidence.classification,
        "retrieval_status": evidence.retrieval_status,
        "excerpt_sha256": evidence.excerpt_sha256,
        "requested_url": evidence.requested_url,
    }


def build_synthesis_messages(
    topic: str,
    verified_evidence: Iterable[SourceEvidence],
) -> list[dict[str, str]]:
    """Build chat messages for an evidence-grounded synthesis.

    Only verified, usable sources are listed, each with its full absolute URL
    and access date.  Non-verified records are never cited; their count is
    reported as an explicit gap.  The prompt also requires explicit reporting of
    missing/conflicting evidence and forbids fabricated citations.
    """
    cleaned = _clean_topic(topic)
    if isinstance(verified_evidence, (str, bytes)):
        raise TypeError("verified_evidence must be an iterable of SourceEvidence")
    items = list(verified_evidence)
    for item in items:
        if not isinstance(item, SourceEvidence):
            raise TypeError("verified_evidence must contain SourceEvidence entries")
    sources = [item for item in items if _is_usable_verified(item)]
    excluded_count = len(items) - len(sources)

    lines: list[str] = [f"Research topic: {cleaned}", ""]
    if sources:
        lines.append(f"Verified sources ({len(sources)}):")
    else:
        lines.append("Verified sources: none.")
    for index, item in enumerate(sources, start=1):
        title = " ".join(item.title.split()) or item.url
        lines.append(f"[{index}] {title}")
        lines.append(f"URL: {item.url}")
        lines.append(f"Publisher: {item.publisher or 'Unknown'}")
        lines.append(f"Accessed: {item.accessed_at}")
        lines.append(f"Retrieval status: {item.retrieval_status}")
        lines.append(f"Evidence classification: {item.classification}")
        excerpt = " ".join(item.excerpt.split())
        if excerpt:
            lines.append(f"Excerpt: {excerpt}")
        lines.append(f"Excerpt SHA-256: {item.excerpt_sha256}")
        claims = [claim.strip() for claim in item.claims if claim.strip()]
        if claims:
            lines.append("Claim labels: " + "; ".join(claims))
        lines.append("")

    lines.append("Explicit gaps and uncertainty instructions:")
    lines.append(
        "- Retrieval qualification means only that a page was retrieved and appeared relevant; it does not establish claim truth, accuracy, authority, or currency."
    )
    if not sources:
        lines.append(
            "- No verified sources were provided. Do not present any findings as "
            "established or cite any URL."
        )
    elif len(sources) < MIN_VERIFIED_SOURCES:
        lines.append(
            f"- Only {len(sources)} verified source(s) were provided; at least "
            f"{MIN_VERIFIED_SOURCES} are required for a full synthesis. Treat any "
            "finding as provisional and incomplete."
        )
    if excluded_count:
        lines.append(
            f"- {excluded_count} unverified or rejected record(s) were excluded and "
            "must not be cited."
        )
    lines.append(
        "- The excerpts may not cover every aspect of the topic. List unanswered "
        "sub-questions, conflicting evidence and stale or missing data explicitly "
        "under 'Gaps and uncertainties'."
    )
    lines.append(
        "- Do not add facts from general knowledge as if they were sourced, and "
        "never invent a citation, URL or access date."
    )
    lines.append("")
    lines.append(
        "Write the report in Markdown. Include a 'Sources' section listing every "
        "verified source with its full absolute URL and access date."
    )
    user_content = "\n".join(lines).strip()
    return [
        {"role": "system", "content": _SYNTHESIS_SYSTEM_PROMPT},
        {"role": "user", "content": user_content},
    ]


def _resolve_task_dir(task_dir: str | os.PathLike[str], *, create: bool) -> Path:
    if not isinstance(task_dir, (str, os.PathLike)):
        raise TypeError("task_dir must be a path")
    raw = os.fspath(task_dir)
    if isinstance(raw, bytes):
        raise ValueError("task_dir must be a text path")
    if not raw.strip():
        raise ValueError("task_dir must not be empty")
    root = Path(raw).expanduser().resolve()
    if root.exists() and not root.is_dir():
        raise ValueError("task_dir must be a directory")
    if create:
        root.mkdir(parents=True, exist_ok=True)
    return root


def write_report_artifact(
    task_dir: str | os.PathLike[str],
    markdown: str,
    *,
    partial: bool = False,
    verified_source_count: int = 0,
) -> ReportArtifact:
    """Atomically write ``research_report.md`` under ``task_dir``.

    The target path is confined to the task directory and is never followed
    through a symlink.  Returns the verified path, size and SHA-256 metadata.
    """
    if not isinstance(markdown, str) or not markdown.strip():
        raise ValueError("report markdown must not be empty")
    root = _resolve_task_dir(task_dir, create=True)
    target = root / REPORT_FILENAME
    if target.is_symlink():
        raise ValueError("report artifact must not be a symlink")
    resolved = target.resolve()
    if not resolved.is_relative_to(root) or resolved.parent != root:
        raise ValueError("report path escapes the task directory")
    if target.exists() and target.is_dir():
        raise ValueError("report artifact path is a directory")

    payload = markdown.encode("utf-8")
    digest = hashlib.sha256(payload).hexdigest()
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{REPORT_FILENAME}.",
        suffix=".tmp",
        dir=str(root),
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        try:
            tmp_path.unlink()
        except OSError:
            pass
        raise
    return ReportArtifact(
        path=str(resolved),
        filename=REPORT_FILENAME,
        size=len(payload),
        sha256=digest,
        partial=bool(partial),
        verified_source_count=max(0, int(verified_source_count)),
    )


def _evidence_details(evidence: Sequence[SourceEvidence]) -> list[str]:
    lines: list[str] = []
    for item in evidence:
        title = " ".join(item.title.split()) or item.url
        lines.append(f"### {title}")
        lines.append(f"- URL: {item.url}")
        lines.append(f"- Publisher: {item.publisher or 'Unknown'}")
        lines.append(f"- Accessed: {item.accessed_at}")
        lines.append(f"- Retrieval status: {item.retrieval_status}")
        lines.append(f"- Evidence classification: {item.classification}")
        excerpt = " ".join(item.excerpt.split())
        if excerpt:
            lines.append(f"- Excerpt: {excerpt}")
        lines.append(f"- Excerpt SHA-256: {item.excerpt_sha256}")
        claims = [claim.strip() for claim in item.claims if claim.strip()]
        if claims:
            lines.append("- Claim labels: " + "; ".join(claims))
        lines.append("")
    return lines


def _build_partial_markdown(
    topic: str,
    verified: Sequence[SourceEvidence],
    rejected: Sequence[SourceEvidence],
) -> str:
    lines = [
        f"# Research report (partial): {topic}",
        "",
        "**Status: PARTIAL — not a complete research report.**",
        "",
        (
            f"Only {len(verified)} relevant retrieved source(s) were found; at least "
            f"{MIN_VERIFIED_SOURCES} are required before synthesis. Retrieval relevance "
            "does not verify factual claims; no unsupported findings are presented."
        ),
        "",
        "## Verified sources",
        "",
    ]
    if verified:
        lines.extend(_evidence_details(verified))
        lines.append(render_source_list(verified))
    else:
        lines.append(
            "- None. No page passed the verified-source checks (non-empty, not "
            "blocked/login, subject-relevant); retrieval relevance would not verify "
            "factual claims."
        )
    lines.extend(
        [
            "",
            "## Evidence gaps",
            "",
            (
                f"- Verified source count is {len(verified)}, below the required "
                f"minimum of {MIN_VERIFIED_SOURCES}."
            ),
            "- No synthesis was generated from insufficient evidence; unanswered "
            "aspects and unsupported claims remain gaps.",
        ]
    )
    if rejected:
        lines.extend(
            [
                "",
                "## Rejected or unverified pages (not used as sources)",
                "",
                render_source_list(rejected, require_verified=False),
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def _build_deterministic_markdown(
    topic: str,
    verified: Sequence[SourceEvidence],
    rejected: Sequence[SourceEvidence],
) -> str:
    lines = [
        f"# Research report: {topic}",
        "",
        "## Retrieved relevant evidence (not fact-verified)",
        "",
        (
            "This report lists excerpts from retrieved, topic-relevant pages. "
            "Relevance is not fact verification; it was assembled deterministically "
            "without an LLM synthesis."
        ),
        "",
    ]
    lines.extend(_evidence_details(verified))
    lines.extend(
        [
            "## Sources",
            "",
            render_source_list(verified),
            "",
            "## Gaps and uncertainties",
            "",
            (
                "- This report was assembled from source excerpts without an LLM "
                "synthesis; conflicting evidence and unaddressed aspects of the "
                "topic may remain."
            ),
        ]
    )
    if rejected:
        lines.extend(
            [
                "",
                "## Rejected or unverified pages (not used as sources)",
                "",
                render_source_list(rejected, require_verified=False),
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def _ensure_verified_sources_in_report(
    markdown: str,
    verified: Sequence[SourceEvidence],
) -> str:
    body = markdown.strip()
    missing = [
        item for item in verified if item.url not in body or item.accessed_at[:10] not in body
    ]
    if not missing:
        return body + "\n"
    block = render_source_list(verified)
    return body + "\n\n## Verified sources (full URLs and access dates)\n\n" + block + "\n"


def _attempted_urls(task_dir: Path) -> set[str]:
    """Read URLs already attempted in this task dir (verified or rejected)."""
    path = task_dir / EVIDENCE_FILENAME
    if path.is_symlink() or not path.is_file():
        return set()
    urls: set[str] = set()
    try:
        with path.open("r", encoding="utf-8") as handle:
            for raw_line in handle:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    data = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    for key in ("url", "requested_url"):
                        url = data.get(key)
                        if isinstance(url, str) and url:
                            urls.add(url.casefold())
    except OSError:
        return set()
    return urls


def run_research_pipeline(
    topic: str,
    task_dir: str | os.PathLike[str],
    *,
    search: Callable[[str], str],
    fetcher: Fetcher,
    synthesizer: Synthesizer | None = None,
    max_fetches: int = DEFAULT_MAX_FETCHES,
) -> dict[str, Any]:
    """Run the injected research pipeline and return a result payload.

    ``search(query)`` returns ``web_search``-format text.  ``fetcher(url)``
    returns a :class:`FetchedPage` (or mapping/tuple/str/None).  ``synthesizer``
    receives the messages from :func:`build_synthesis_messages` and returns
    Markdown; when omitted, a deterministic evidence-only report is written.

    Every fetched page is persisted to JSONL, including rejected pages.  Only
    verified pages are used in synthesis.  When fewer than two verified sources
    exist, no synthesizer is called and an honest partial report/result is
    returned.  Already attempted URLs in the task dir are not fetched again.
    """
    if not callable(search):
        raise TypeError("search must be callable")
    if not callable(fetcher):
        raise TypeError("fetcher must be callable")
    if (
        isinstance(max_fetches, bool)
        or not isinstance(max_fetches, int)
        or not 1 <= max_fetches <= DEFAULT_MAX_FETCHES
    ):
        raise ValueError(f"max_fetches must be an integer from 1 to {DEFAULT_MAX_FETCHES}")
    cleaned_topic = _clean_topic(topic)
    root = _resolve_task_dir(task_dir, create=True)
    queries = plan_queries(cleaned_topic)

    attempted = _attempted_urls(root)
    search_errors: list[dict[str, str]] = []
    candidates: list[SearchRecord] = []
    seen_candidates: set[str] = set()
    for query in queries:
        try:
            raw_results = search(query)
        except Exception as exc:
            search_errors.append({"query": query, "error": type(exc).__name__})
            continue
        if not isinstance(raw_results, str):
            raw_results = "" if raw_results is None else str(raw_results)
        for record in parse_search_results(raw_results):
            url = record["url"]
            if url in seen_candidates or url.casefold() in attempted:
                continue
            try:
                validate_source_url(url)
            except ValueError:
                continue
            seen_candidates.add(url)
            candidates.append(record)
            if len(candidates) >= max_fetches:
                break
        if len(candidates) >= max_fetches:
            break

    fetched: list[SourceEvidence] = []
    for record in candidates:
        try:
            evidence = fetch_and_assess(record["url"], cleaned_topic, fetcher)
        except ValueError:
            continue
        persist_evidence(root, evidence)
        fetched.append(evidence)

    verified = load_verified_sources(root)
    rejected = [item for item in fetched if item.status != "verified"]

    gaps: list[str] = []
    if len(verified) < MIN_VERIFIED_SOURCES:
        gaps.append(
            f"Only {len(verified)} verified source(s) found; at least "
            f"{MIN_VERIFIED_SOURCES} are required for a full synthesis."
        )
    if search_errors:
        gaps.append(
            f"{len(search_errors)} search query/queries failed and may have reduced coverage."
        )
    if rejected:
        rejected_statuses = ", ".join(sorted({item.status for item in rejected}))
        gaps.append(
            f"{len(rejected)} fetched page(s) were rejected ({rejected_statuses}) and "
            "are not used as sources. Their claims remain unsupported."
        )
    gaps.append(
        "Evidence coverage is limited to the pages fetched; recent changes, "
        "conflicting data and unsearched aspects of the topic may be missing."
    )

    if len(verified) < MIN_VERIFIED_SOURCES:
        markdown = _build_partial_markdown(cleaned_topic, verified, rejected)
        artifact = write_report_artifact(
            root,
            markdown,
            partial=True,
            verified_source_count=len(verified),
        )
        return {
            "schema": RESEARCH_SCHEMA,
            "topic": cleaned_topic,
            "status": "partial",
            "partial": True,
            "partial_reason": "fewer_than_two_verified_sources",
            "queries": queries,
            "verified_source_count": len(verified),
            "sources": [_evidence_to_dict(item) for item in verified],
            "rejected_sources": [_evidence_to_dict(item) for item in rejected],
            "search_errors": search_errors,
            "gaps": gaps,
            "synthesis_mode": None,
            "artifact": artifact.to_dict(),
        }

    synthesis_mode = "deterministic"
    if synthesizer is not None:
        if not callable(synthesizer):
            raise TypeError("synthesizer must be callable or None")
        messages = build_synthesis_messages(cleaned_topic, verified)
        raw_markdown = synthesizer(messages)
        if not isinstance(raw_markdown, str) or not raw_markdown.strip():
            raise ValueError("synthesizer returned an empty report")
        markdown = _ensure_verified_sources_in_report(raw_markdown, verified)
        synthesis_mode = "injected"
    else:
        markdown = _build_deterministic_markdown(cleaned_topic, verified, rejected)

    artifact = write_report_artifact(
        root,
        markdown,
        partial=False,
        verified_source_count=len(verified),
    )
    return {
        "schema": RESEARCH_SCHEMA,
        "topic": cleaned_topic,
        "status": "completed",
        "partial": False,
        "partial_reason": None,
        "queries": queries,
        "verified_source_count": len(verified),
        "sources": [_evidence_to_dict(item) for item in verified],
        "rejected_sources": [_evidence_to_dict(item) for item in rejected],
        "search_errors": search_errors,
        "gaps": gaps,
        "synthesis_mode": synthesis_mode,
        "artifact": artifact.to_dict(),
    }


__all__ = [
    "DEFAULT_MAX_FETCHES",
    "MAX_FETCHES_LIMIT",
    "MIN_VERIFIED_SOURCES",
    "REPORT_FILENAME",
    "RESEARCH_SCHEMA",
    "FetchedPage",
    "ReportArtifact",
    "build_synthesis_messages",
    "fetch_and_assess",
    "parse_search_results",
    "persist_evidence",
    "plan_queries",
    "run_research_pipeline",
    "write_report_artifact",
]
