"""Telegram-facing research task: real fetch -> evidence -> synthesis -> outbox.

This is the lead-owned integration around :mod:`apps.research_pipeline`. It is
deliberately separate from the Hermes worker: the current worker has no reliable
search tool, while the production app can fetch explicit official URLs and use
the existing owner-scoped LLM once for synthesis.

The command accepts a topic and an explicit list of official URLs:
``/research <topic> | <url1> <url2> ...``. Source discovery is therefore
caller-supplied; the pipeline still validates, fetches, grades and cites each
page, and reports an honest partial result when fewer than two sources verify.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import re
import urllib.error
import urllib.request
from collections.abc import Sequence
from html.parser import HTMLParser
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import urlsplit

import structlog

from apps import task_records
from apps.agent_tasks import AgentTaskConfig, _enqueue_payloads
from apps.research_evidence import load_verified_sources, render_source_list
from apps.research_pipeline import (
    MIN_VERIFIED_SOURCES,
    FetchedPage,
    build_synthesis_messages,
    run_research_pipeline,
    write_report_artifact,
)
from core.db.models import Outbox

if TYPE_CHECKING:
    from core.deps import Deps

log = structlog.get_logger("apps.research_task")

RESEARCH_ACK = "গবেষণা শুরু করেছি — যাচাইকৃত সূত্রসহ রিপোর্ট তৈরি হলে পাঠাব।"
RESEARCH_USAGE = (
    "ব্যবহার: /research <বিষয়> — অফিসিয়াল সূত্র স্বয়ংক্রিয়ভাবে খোঁজা হবে\n"
    "অথবা: /research <বিষয়> | <অফিসিয়াল_URL_১> <অফিসিয়াল_URL_২> ..."
)
_MAX_PAGE_BYTES = 2_000_000
_MAX_URLS = 6
_UA = "SahayakResearch/1.0 (owner-approved personal assistant)"
_RESEARCH_TASKS: set[asyncio.Task[None]] = set()


class _TextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self.parts: list[str] = []
        self._skip = 0
        self.title = ""
        self._in_title = False

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style", "noscript", "svg", "nav", "header", "footer"}:
            self._skip += 1
        elif lowered == "title":
            self._in_title = True

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered in {"script", "style", "noscript", "svg", "nav", "header", "footer"} and self._skip:
            self._skip -= 1
        elif lowered == "title":
            self._in_title = False

    def handle_data(self, data: str) -> None:
        text = " ".join(data.split())
        if not text:
            return
        if self._in_title:
            self.title = (self.title + " " + text).strip()
        elif not self._skip:
            self.parts.append(text)


def _safe_redirect(request: urllib.request.Request, timeout: float = 20.0) -> Any:
    """Open a URL while validating redirect targets before following them."""
    from apps.research_evidence import validate_source_url

    class _Handler(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, req, fp, code, msg, headers, newurl):  # type: ignore[no-untyped-def]
            validate_source_url(newurl)
            return super().redirect_request(req, fp, code, msg, headers, newurl)

    opener = urllib.request.build_opener(_Handler)
    return opener.open(request, timeout=timeout)


def fetch_official_page(url: str) -> FetchedPage:
    """Fetch one public URL and return extracted readable text.

    URLs are validated by the pipeline before this function is called; redirect
    targets are validated again. Size is bounded and non-HTML responses are
    treated as empty evidence.
    """
    request = urllib.request.Request(url, headers={"User-Agent": _UA})
    try:
        with _safe_redirect(request) as response:
            final_url = response.geturl()
            content_type = response.headers.get("content-type", "")
            if "html" not in content_type.lower() and "text" not in content_type.lower():
                return FetchedPage(url=final_url, text="", status_hint="empty")
            raw = response.read(_MAX_PAGE_BYTES + 1)
            if len(raw) > _MAX_PAGE_BYTES:
                raw = raw[:_MAX_PAGE_BYTES]
    except (urllib.error.URLError, TimeoutError, OSError, ValueError) as exc:
        log.info("research.fetch_failed", host=urlsplit(url).hostname, error=type(exc).__name__)
        return FetchedPage(url=url, text="", status_hint="empty")
    parser = _TextExtractor()
    try:
        parser.feed(raw.decode("utf-8", "replace"))
    except Exception:
        return FetchedPage(url=final_url, text="", status_hint="empty")
    text = re.sub(r"\s+", " ", " ".join(parser.parts)).strip()
    return FetchedPage(url=final_url, title=html.unescape(parser.title), text=text)


def _seed_search(urls: Sequence[str]):  # type: ignore[no-untyped-def]
    """Return a search callable that yields only the supplied official URLs."""
    lines = "\n".join(f"- Official source (source: {url})" for url in urls)

    def search(_query: str) -> str:
        return lines

    return search


def _slug(chat_id: str, topic: str, urls: Sequence[str]) -> str:
    digest = hashlib.sha256(
        f"{chat_id}\0{topic}\0{'|'.join(urls)}".encode()
    ).hexdigest()[:16]
    return f"research-{digest}"


def _clean_urls(raw: Sequence[str]) -> list[str]:
    cleaned: list[str] = []
    for item in raw:
        url = item.strip().rstrip(".,;)")
        if not url or url in cleaned:
            continue
        cleaned.append(url)
        if len(cleaned) >= _MAX_URLS:
            break
    return cleaned


def parse_research_command(text: str) -> tuple[str, list[str]]:
    """Parse ``/research <topic> | <url...>`` from the raw command text."""
    body = text.strip()
    if body.startswith("/research"):
        body = body[len("/research") :].strip()
    topic, separator, raw_urls = body.partition("|")
    if not separator:
        return topic.strip(), []
    return topic.strip(), _clean_urls(raw_urls.split())


async def _enqueue_text(deps: Deps, chat_id: str, text: str, key: str) -> None:
    async with deps.session_factory() as session:
        session.add(
            Outbox(
                channel="telegram",
                chat_id=chat_id,
                payload={"text": text},
                dedupe_key=key,
            )
        )
        await session.commit()
    await deps.queue.enqueue("dispatch_outbox")


async def _synthesize(
    deps: Deps, task_dir: Path, topic: str
) -> tuple[str | None, str | None]:
    """Run one synthesis call over verified evidence; return (markdown, error)."""
    evidence = load_verified_sources(task_dir)
    if len(evidence) < MIN_VERIFIED_SOURCES:
        return None, "fewer_than_two_verified_sources"
    messages = build_synthesis_messages(topic, evidence)
    try:
        result = await deps.llm.complete("smart", messages, max_tokens=2500)
    except Exception as exc:
        log.warning("research.synthesis_failed", error=type(exc).__name__)
        return None, "synthesis_unavailable"
    markdown = result.text.strip()
    if not markdown:
        return None, "empty_synthesis"
    missing = [item for item in evidence if item.url not in markdown]
    if missing:
        markdown += "\n\n## Verified sources\n\n" + render_source_list(evidence)
    return markdown, None


async def _run_research(
    deps: Deps, chat_id: str, topic: str, urls: Sequence[str], slug: str
) -> None:
    config = AgentTaskConfig.from_env(deps.settings)
    if not config.enabled:
        await _enqueue_text(deps, chat_id, "গবেষণা রানার এখন কনফিগার করা নেই।", f"research:{slug}:failed")
        return
    task_dir = config.results_dir / slug
    await _enqueue_text(deps, chat_id, RESEARCH_ACK, f"research:{slug}:ack")
    await task_records.safe(
        "create",
        task_records.create_or_touch(deps, slug, chat_id, f"Research: {topic}"),
    )
    discovered = False
    if not urls:
        discovered = True
        try:
            from apps.source_discovery import UrllibTransport, discover_source_urls

            urls = await asyncio.to_thread(
                discover_source_urls,
                topic,
                transport=UrllibTransport(),
                max_candidates=6,
                max_depth=2,
            )
        except Exception as exc:
            log.warning("research.discovery_failed", error=type(exc).__name__)
            urls = []
        if not urls:
            await task_records.safe(
                "failed",
                task_records.mark_failed(deps, slug, "source_discovery_empty"),
            )
            await _enqueue_text(
                deps,
                chat_id,
                "অফিসিয়াল সূত্র স্বয়ংক্রিয়ভাবে পাওয়া যায়নি। বিষয়টি আরও নির্দিষ্ট করুন, অথবা "
                "/research <বিষয়> | <URL1> <URL2> দিয়ে অফিসিয়াল লিংক দিন।",
                f"research:{slug}:failed",
            )
            return
    try:
        result = await asyncio.to_thread(
            run_research_pipeline,
            topic,
            task_dir,
            search=_seed_search(urls),
            fetcher=fetch_official_page,
            synthesizer=None,
            max_fetches=len(urls),
        )
    except Exception as exc:
        log.warning("research.pipeline_failed", error=type(exc).__name__)
        await task_records.safe("failed", task_records.mark_failed(deps, slug, "research_pipeline_failed"))
        await _enqueue_text(deps, chat_id, "গবেষণা সম্পন্ন করা যায়নি। পরে আবার চেষ্টা করুন।", f"research:{slug}:failed")
        return

    artifact = result.get("artifact") or {}
    verified_count = int(result.get("verified_source_count") or 0)
    partial = bool(result.get("partial"))
    llm_error: str | None = None
    if not partial:
        markdown, llm_error = await _synthesize(deps, task_dir, topic)
        if markdown is not None:
            artifact_obj = write_report_artifact(
                task_dir,
                markdown,
                partial=False,
                verified_source_count=verified_count,
            )
            artifact = artifact_obj.to_dict()
            partial = False
        else:
            partial = True

    path = Path(str(artifact.get("path") or task_dir / "research_report.md"))
    summary = (
        f"গবেষণা রিপোর্ট: {topic}\n"
        f"যাচাইকৃত সূত্র: {verified_count}\n"
        f"অবস্থা: {'অসম্পূর্ণ (partial)' if partial else 'সম্পন্ন'}\n"
    )
    if discovered:
        summary += "\nসূত্র: অফিসিয়াল ডোমেইন থেকে স্বয়ংক্রিয়ভাবে খুঁজে নেওয়া হয়েছে।"
    if result.get("gaps"):
        summary += "\nসীমাবদ্ধতা:\n" + "\n".join(f"- {gap}" for gap in result["gaps"][:4])
    if llm_error:
        summary += "\n- LLM সংশ্লেষণ unavailable; যাচাইকৃত সূত্রের ভিত্তিতে রিপোর্ট সংরক্ষিত।"
    summary += "\n\nরিপোর্টটি সংযুক্ত Markdown ফাইলে আছে।"

    report_exists = await asyncio.to_thread(path.is_file)
    entries: list[tuple[dict[str, Any], str]] = [
        ({"text": summary}, f"research:{slug}:summary")
    ]
    if report_exists:
        entries.append(
            (
                {
                    "type": "document",
                    "path": str(path),
                    "caption": f"গবেষণা রিপোর্ট: {topic[:100]}",
                },
                f"research:{slug}:artifact",
            )
        )
    await _enqueue_payloads(deps, chat_id, entries)
    if partial:
        await task_records.safe(
            "partial",
            task_records.mark_partial(
                deps,
                slug,
                [artifact] if report_exists else [],
                llm_error or "research_incomplete",
            ),
        )
    else:
        await task_records.safe(
            "succeeded",
            task_records.mark_succeeded(
                deps, slug, summary, [artifact] if report_exists else []
            ),
        )


def schedule_research(
    deps: Deps, chat_id: str, topic: str, urls: Sequence[str]
) -> asyncio.Task[None]:
    """Start a research task in the background and return the asyncio task."""
    slug = _slug(chat_id, topic, urls)
    task = asyncio.create_task(
        _run_research(deps, chat_id, topic, urls, slug),
        name=f"sahayak-research-{slug}",
    )
    _RESEARCH_TASKS.add(task)
    task.add_done_callback(_RESEARCH_TASKS.discard)
    return task


__all__ = [
    "RESEARCH_ACK",
    "RESEARCH_USAGE",
    "fetch_official_page",
    "parse_research_command",
    "schedule_research",
]
