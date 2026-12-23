"""Focused offline tests for the Phase 7A research pipeline.

No network, LLM or external service is used: search/fetch/synthesis are all
injected fakes and evidence/report files are written under ``tmp_path``.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from apps.research_evidence import (
    EVIDENCE_FILENAME,
    SourceEvidence,
    assess_source,
    load_verified_sources,
    render_source_list,
)
from apps.research_pipeline import (
    DEFAULT_MAX_FETCHES,
    MIN_VERIFIED_SOURCES,
    REPORT_FILENAME,
    FetchedPage,
    build_synthesis_messages,
    fetch_and_assess,
    parse_search_results,
    persist_evidence,
    plan_queries,
    run_research_pipeline,
    write_report_artifact,
)

TOPIC = "Germany master's applications"
GOOD_URL_1 = "https://www.daad.de/en/study-in-germany/applications/"
GOOD_URL_2 = "https://www.make-it-in-germany.com/en/study/application/"
WRONG_URL = "https://example.org/gardening"
EMPTY_URL = "https://example.org/empty"
BLOCKED_URL = "https://example.org/portal"
LOGIN_URL = "https://example.org/login"
FORBIDDEN_URL = "https://example.org/forbidden"

GOOD_TITLE_1 = "Master's programmes in Germany - DAAD"
GOOD_TEXT_1 = (
    "Applications for international students to master's programmes in Germany "
    "are submitted directly to each university. Check deadlines and language "
    "requirements before applying."
)
GOOD_TITLE_2 = "Applying for a master's degree in Germany"
GOOD_TEXT_2 = (
    "Germany universities publish master's application deadlines on their "
    "official websites. International applicants may need recognized certificates."
)
WRONG_TITLE = "Tomato gardening tips"
WRONG_TEXT = "Water your tomato plants daily and add compost in spring."


def _fixed_evidence(
    url: str,
    title: str,
    accessed_at: str,
    excerpt: str,
    digest_char: str = "a",
    claims: tuple[str, ...] = (),
    status: str = "verified",
) -> SourceEvidence:
    return SourceEvidence(
        url=url,
        title=title,
        accessed_at=accessed_at,
        status=status,
        content_sha256=digest_char * 64,
        excerpt=excerpt,
        claims=claims,
    )


def test_plan_queries_returns_three_to_five_focused_unique_queries() -> None:
    queries = plan_queries("  Germany master's applications  ")
    assert 3 <= len(queries) <= 5
    assert len(set(queries)) == len(queries)
    assert queries[0] == "Germany master's applications"
    for query in queries:
        assert "germany master's applications" in query.lower()
        assert len(query) <= 300

    with pytest.raises(ValueError):
        plan_queries("   ")
    with pytest.raises(ValueError):
        plan_queries(None)  # type: ignore[arg-type]


def test_parse_search_results_from_existing_web_search_format() -> None:
    raw = (
        "সার্চ ফলাফল (retrieved 2026-12-19 10:00 UTC; যাচাইকৃত নয় — সূত্র মিলিয়ে নিন):\n"
        f"- DAAD: Master's programmes in Germany — applications and deadlines "
        f"(source: {GOOD_URL_1})\n"
        "- (news) Germany: New visa rules for students "
        "(source: https://news.example.org/visa)\n"
        f"- Duplicate result: same URL (source: {GOOD_URL_1})\n"
        "- Missing URL line without a source\n"
        "\n"
    )
    records = parse_search_results(raw)
    assert len(records) == 2
    assert records[0] == {
        "title": "DAAD",
        "snippet": "Master's programmes in Germany — applications and deadlines",
        "url": GOOD_URL_1,
    }
    # News lines have no snippet delimiter; their whole body is the title.
    assert records[1] == {
        "title": "Germany: New visa rules for students",
        "snippet": "",
        "url": "https://news.example.org/visa",
    }

    assert parse_search_results("কোনো ফলাফল পাওয়া যায়নি।") == []
    assert parse_search_results("") == []

    entities = parse_search_results(
        "- A &amp; B: x &lt; y (source: https://example.com/a?x=1&amp;y=2)"
    )
    assert entities == [
        {
            "title": "A & B",
            "snippet": "x < y",
            "url": "https://example.com/a?x=1&y=2",
        }
    ]


def test_fetch_and_assess_rejects_empty_blocked_wrong_and_invalid_pages() -> None:
    pages: dict[str, Any] = {
        GOOD_URL_1: FetchedPage(title=GOOD_TITLE_1, text=GOOD_TEXT_1),
        WRONG_URL: FetchedPage(title=WRONG_TITLE, text=WRONG_TEXT),
        EMPTY_URL: FetchedPage(title="Empty page", text="  \n\t "),
        BLOCKED_URL: FetchedPage(
            title="Just a moment...",
            text="Checking your browser before accessing the site.",
        ),
        LOGIN_URL: {"title": "Portal", "content": "Please log in to continue."},
        FORBIDDEN_URL: {
            "title": "Forbidden",
            "text": "Some unrelated body",
            "status_code": 403,
        },
        "https://example.org/challenge": FetchedPage(
            title="Germany study information",
            text="Germany applications are discussed. Complete the security check to continue.",
        ),
    }
    calls: list[str] = []

    def fetcher(url: str) -> Any:
        calls.append(url)
        return pages[url]

    good = fetch_and_assess(GOOD_URL_1, TOPIC, fetcher)
    assert good.status == "verified"
    assert good.url == GOOD_URL_1
    assert good.title == GOOD_TITLE_1
    assert good.publisher == ""
    assert good.requested_url == GOOD_URL_1
    assert good.excerpt_sha256
    assert good.excerpt

    wrong = fetch_and_assess(WRONG_URL, TOPIC, fetcher)
    assert wrong.status == "irrelevant"

    empty = fetch_and_assess(EMPTY_URL, TOPIC, fetcher)
    assert empty.status == "empty"

    blocked = fetch_and_assess(BLOCKED_URL, TOPIC, fetcher)
    assert blocked.status == "blocked"

    login = fetch_and_assess(LOGIN_URL, TOPIC, fetcher)
    assert login.status == "blocked"

    forbidden = fetch_and_assess(FORBIDDEN_URL, TOPIC, fetcher)
    assert forbidden.status == "blocked"

    challenge = fetch_and_assess("https://example.org/challenge", TOPIC, fetcher)
    assert challenge.status == "blocked"
    assert challenge.classification == "unavailable"

    mapped = fetch_and_assess(
        GOOD_URL_1,
        TOPIC,
        lambda url: {
            "url": GOOD_URL_1,
            "title": GOOD_TITLE_1,
            "text": GOOD_TEXT_1,
            "publisher": "German Academic Exchange Service",
        },
    )
    assert mapped.publisher == "German Academic Exchange Service"

    def raising_fetcher(url: str) -> Any:
        raise RuntimeError("network unavailable")

    failed = fetch_and_assess(GOOD_URL_1, TOPIC, raising_fetcher)
    assert failed.status == "unavailable"
    assert failed.retrieval_status == "unavailable"
    assert failed.classification == "unavailable"
    assert failed.url == GOOD_URL_1

    before = len(calls)
    with pytest.raises(ValueError):
        fetch_and_assess("file:///etc/passwd", TOPIC, fetcher)
    with pytest.raises(ValueError):
        fetch_and_assess("http://127.0.0.1/secret", TOPIC, fetcher)
    assert len(calls) == before  # invalid URLs never reach the fetcher

    with pytest.raises(ValueError):
        fetch_and_assess(GOOD_URL_1, " ", fetcher)


def test_persist_evidence_jsonl_round_trip(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-123"
    verified = _fixed_evidence(
        GOOD_URL_1,
        GOOD_TITLE_1,
        "2026-12-19T10:00:00Z",
        "Applications go directly to each university.",
        digest_char="a",
        claims=("applications go to each university",),
    )
    blocked = _fixed_evidence(
        BLOCKED_URL,
        "Just a moment...",
        "2026-12-19T10:01:00Z",
        "Checking your browser.",
        digest_char="b",
        status="blocked",
    )
    empty = _fixed_evidence(
        EMPTY_URL,
        "Empty",
        "2026-12-19T10:02:00Z",
        "",
        digest_char="c",
        status="empty",
    )
    paths = [persist_evidence(task_dir, item) for item in (verified, blocked, empty)]
    assert all(path == paths[0] for path in paths)
    assert paths[0].parent == task_dir.resolve()
    assert paths[0].name == EVIDENCE_FILENAME

    lines = paths[0].read_text(encoding="utf-8").splitlines()
    assert len(lines) == 3
    assert [json.loads(line)["status"] for line in lines] == ["verified", "blocked", "empty"]

    loaded = load_verified_sources(task_dir)
    assert loaded == [verified]
    assert loaded[0].claims == ("applications go to each university",)


def test_build_synthesis_messages_uses_only_verified_sources_with_gaps() -> None:
    verified_1 = _fixed_evidence(
        GOOD_URL_1,
        GOOD_TITLE_1,
        "2026-12-19T10:00:00Z",
        "Applications go directly to each university.",
        digest_char="a",
        claims=("applications go to each university",),
    )
    verified_2 = _fixed_evidence(
        GOOD_URL_2,
        GOOD_TITLE_2,
        "2026-12-20T11:30:00Z",
        "Universities publish deadlines on official websites.",
        digest_char="b",
    )
    rejected = _fixed_evidence(
        WRONG_URL,
        WRONG_TITLE,
        "2026-12-19T10:05:00Z",
        "Water tomato plants.",
        digest_char="c",
        status="irrelevant",
    )
    messages = build_synthesis_messages(TOPIC, [verified_1, verified_2, rejected])
    assert [message["role"] for message in messages] == ["system", "user"]
    joined = "\n".join(message["content"] for message in messages)
    assert TOPIC in joined
    assert GOOD_URL_1 in joined
    assert GOOD_URL_2 in joined
    assert "2026-12-19T10:00:00Z" in joined
    assert "2026-12-20T11:30:00Z" in joined
    assert "applications go to each university" in joined
    assert "Gaps and uncertainties" in joined
    assert "does not establish claim truth" in joined
    assert "1 unverified or rejected record(s) were excluded" in joined
    assert "never invent" in joined.lower()
    assert WRONG_URL not in joined  # rejected pages are never cited

    one_source = "\n".join(
        message["content"] for message in build_synthesis_messages(TOPIC, [verified_1])
    )
    assert "Only 1 verified source(s)" in one_source
    assert f"at least {MIN_VERIFIED_SOURCES}" in one_source

    zero_sources = "\n".join(message["content"] for message in build_synthesis_messages(TOPIC, []))
    assert "No verified sources were provided" in zero_sources

    with pytest.raises(ValueError):
        build_synthesis_messages("  ", [verified_1])
    with pytest.raises(TypeError):
        build_synthesis_messages(TOPIC, ["not-evidence"])  # type: ignore[list-item]


def test_write_report_artifact_writes_atomic_metadata(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-artifact"
    markdown = "# Report\n\nEvidence-backed body.\n"
    artifact = write_report_artifact(task_dir, markdown)
    path = Path(artifact.path)
    assert path.is_absolute()
    assert path == (task_dir / REPORT_FILENAME).resolve()
    assert artifact.filename == REPORT_FILENAME
    assert artifact.size == len(markdown.encode("utf-8"))
    assert artifact.sha256 == hashlib.sha256(markdown.encode("utf-8")).hexdigest()
    assert artifact.partial is False
    assert artifact.verified_source_count == 0
    assert path.read_text(encoding="utf-8") == markdown

    partial_artifact = write_report_artifact(
        task_dir,
        "# Partial\n",
        partial=True,
        verified_source_count=1,
    )
    assert partial_artifact.partial is True
    assert partial_artifact.verified_source_count == 1
    assert path.read_text(encoding="utf-8") == "# Partial\n"

    with pytest.raises(ValueError):
        write_report_artifact(task_dir, "   ")
    with pytest.raises(ValueError):
        write_report_artifact("", "# Report\n")


def test_pipeline_partial_result_when_fewer_than_two_verified_sources(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-partial"
    search_calls: list[str] = []

    def search(query: str) -> str:
        search_calls.append(query)
        return (
            "সার্চ ফলাফল (retrieved 2026-12-19 10:00 UTC; যাচাইকৃত নয় — সূত্র মিলিয়ে নিন):\n"
            f"- DAAD: Germany master's applications (source: {GOOD_URL_1})\n"
            f"- Gardening: tomato tips (source: {WRONG_URL})\n"
        )

    fetched_urls: list[str] = []

    def fetcher(url: str) -> FetchedPage:
        fetched_urls.append(url)
        if url == GOOD_URL_1:
            return FetchedPage(
                title=GOOD_TITLE_1,
                text=GOOD_TEXT_1,
                publisher="German Academic Exchange Service",
            )
        return FetchedPage(title=WRONG_TITLE, text=WRONG_TEXT)

    def synthesizer(messages: list[dict[str, str]]) -> str:
        raise AssertionError("synthesizer must not run with fewer than two verified sources")

    result = run_research_pipeline(
        TOPIC,
        task_dir,
        search=search,
        fetcher=fetcher,
        synthesizer=synthesizer,
    )
    assert result["status"] == "partial"
    assert result["partial"] is True
    assert result["partial_reason"] == "fewer_than_two_verified_sources"
    assert result["verified_source_count"] == 1
    assert [source["url"] for source in result["sources"]] == [GOOD_URL_1]
    assert [source["url"] for source in result["rejected_sources"]] == [WRONG_URL]
    assert result["synthesis_mode"] is None
    assert len(search_calls) == len(plan_queries(TOPIC))
    assert sorted(fetched_urls) == sorted([GOOD_URL_1, WRONG_URL])

    artifact = Path(result["artifact"]["path"])
    assert artifact == (task_dir / REPORT_FILENAME).resolve()
    assert artifact.is_file()
    assert result["artifact"]["partial"] is True
    markdown = artifact.read_text(encoding="utf-8")
    assert "PARTIAL" in markdown
    assert "not a complete research report" in markdown
    assert GOOD_URL_1 in markdown
    assert result["sources"][0]["accessed_at"][:10] in markdown
    assert "[irrelevant - not used as a source]" in markdown
    assert f"minimum of {MIN_VERIFIED_SOURCES}" in markdown
    assert any("Only 1 verified source(s)" in gap for gap in result["gaps"])

    evidence_path = task_dir / EVIDENCE_FILENAME
    records = [json.loads(line) for line in evidence_path.read_text(encoding="utf-8").splitlines()]
    assert sorted(record["status"] for record in records) == ["irrelevant", "verified"]
    loaded = load_verified_sources(task_dir)
    assert [source.url for source in loaded] == [GOOD_URL_1]


@pytest.mark.parametrize("max_fetches", [DEFAULT_MAX_FETCHES + 1, 10**9])
def test_pipeline_rejects_max_fetches_above_hard_limit(tmp_path: Path, max_fetches: int) -> None:
    search_calls: list[str] = []
    fetch_calls: list[str] = []

    def search(_query: str) -> str:
        search_calls.append(_query)
        return ""

    def fetcher(url: str) -> FetchedPage:
        fetch_calls.append(url)
        raise AssertionError("fetcher must not run for an invalid limit")

    with pytest.raises(ValueError, match=f"1 to {DEFAULT_MAX_FETCHES}"):
        run_research_pipeline(
            TOPIC,
            tmp_path / "invalid-limit",
            search=search,
            fetcher=fetcher,
            max_fetches=max_fetches,
        )
    assert search_calls == []
    assert fetch_calls == []


def test_pipeline_caps_large_result_batches_and_returns_honest_partial(tmp_path: Path) -> None:
    task_dir = tmp_path / "bounded-results"
    urls = [f"https://research-{index}.example.org/page" for index in range(1, 30)]
    search_calls: list[str] = []
    fetch_calls: list[str] = []

    def search(query: str) -> str:
        search_calls.append(query)
        return "\n".join(
            f"- Germany applications result {index} (source: {url})"
            for index, url in enumerate(urls, start=1)
        )

    def fetcher(url: str) -> FetchedPage:
        fetch_calls.append(url)
        return FetchedPage(title=WRONG_TITLE, text=WRONG_TEXT)

    result = run_research_pipeline(
        TOPIC,
        task_dir,
        search=search,
        fetcher=fetcher,
        max_fetches=DEFAULT_MAX_FETCHES,
    )

    assert 1 <= len(search_calls) <= len(plan_queries(TOPIC))
    assert fetch_calls == urls[:DEFAULT_MAX_FETCHES]
    records = (task_dir / EVIDENCE_FILENAME).read_text(encoding="utf-8").splitlines()
    assert len(records) == DEFAULT_MAX_FETCHES
    assert result["status"] == "partial"
    assert result["partial"] is True
    assert result["verified_source_count"] == 0
    assert result["sources"] == []
    assert [source["url"] for source in result["rejected_sources"]] == urls[:DEFAULT_MAX_FETCHES]
    report = Path(result["artifact"]["path"]).read_text(encoding="utf-8")
    assert "PARTIAL" in report
    assert "No page passed the verified-source checks" in report
    assert any("Only 0 verified source(s)" in gap for gap in result["gaps"])


def test_pipeline_zero_verified_sources_still_returns_honest_partial(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-zero"

    def search(query: str) -> str:
        return f"সার্চ ফলাফল (retrieved 2026-12-19 10:00 UTC):\n- Empty page (source: {EMPTY_URL})\n"

    def fetcher(url: str) -> FetchedPage:
        return FetchedPage(title="Empty", text="")

    result = run_research_pipeline(TOPIC, task_dir, search=search, fetcher=fetcher)
    assert result["status"] == "partial"
    assert result["partial"] is True
    assert result["verified_source_count"] == 0
    assert result["sources"] == []
    markdown = Path(result["artifact"]["path"]).read_text(encoding="utf-8")
    assert "No page passed the verified-source checks" in markdown
    assert "[empty - not used as a source]" in markdown


def test_pipeline_verified_synthesis_prompt_and_artifact(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-full"

    def search(query: str) -> str:
        return (
            "সার্চ ফলাফল (retrieved 2026-12-19 10:00 UTC; যাচাইকৃত নয় — সূত্র মিলিয়ে নিন):\n"
            f"- DAAD: Germany master's applications (source: {GOOD_URL_1})\n"
            f"- Make it in Germany: master's application deadlines (source: {GOOD_URL_2})\n"
        )

    def fetcher(url: str) -> FetchedPage:
        if url == GOOD_URL_1:
            return FetchedPage(title=GOOD_TITLE_1, text=GOOD_TEXT_1)
        return FetchedPage(title=GOOD_TITLE_2, text=GOOD_TEXT_2)

    captured: list[list[dict[str, str]]] = []

    def synthesizer(messages: list[dict[str, str]]) -> str:
        captured.append(messages)
        # Deliberately omit URLs so the pipeline appends the required source list.
        return "# Research report\n\nApplications go directly to each university."

    result = run_research_pipeline(
        TOPIC,
        task_dir,
        search=search,
        fetcher=fetcher,
        synthesizer=synthesizer,
    )
    assert result["status"] == "completed"
    assert result["partial"] is False
    assert result["partial_reason"] is None
    assert result["synthesis_mode"] == "injected"
    assert result["verified_source_count"] == 2
    assert len(captured) == 1

    messages = captured[0]
    assert [message["role"] for message in messages] == ["system", "user"]
    prompt = "\n".join(message["content"] for message in messages)
    assert TOPIC in prompt
    assert GOOD_URL_1 in prompt
    assert GOOD_URL_2 in prompt
    for source in result["sources"]:
        assert source["url"] in prompt
        assert source["accessed_at"] in prompt
    assert "Gaps and uncertainties" in prompt
    assert "never invent" in prompt.lower()

    artifact = Path(result["artifact"]["path"])
    assert artifact.is_file()
    assert result["artifact"]["partial"] is False
    assert result["artifact"]["size"] == artifact.stat().st_size
    markdown = artifact.read_text(encoding="utf-8")
    assert "Applications go directly to each university." in markdown
    assert GOOD_URL_1 in markdown
    assert GOOD_URL_2 in markdown
    for source in result["sources"]:
        assert source["accessed_at"][:10] in markdown
        assert "(accessed " in markdown

    loaded = load_verified_sources(task_dir)
    assert sorted(source.url for source in loaded) == sorted([GOOD_URL_1, GOOD_URL_2])


def test_pipeline_does_not_refetch_previously_failed_urls(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-resume"
    prior = assess_source(
        BLOCKED_URL,
        "Just a moment...",
        "Checking your browser before accessing the site.",
        TOPIC,
    )
    assert prior.status == "blocked"
    persist_evidence(task_dir, prior)

    fetched: list[str] = []

    def search(query: str) -> str:
        return (
            "সার্চ ফলাফল (retrieved 2026-12-19 10:00 UTC):\n"
            f"- Blocked portal (source: {BLOCKED_URL})\n"
            f"- DAAD: Germany master's applications (source: {GOOD_URL_1})\n"
        )

    def fetcher(url: str) -> FetchedPage:
        fetched.append(url)
        return FetchedPage(title=GOOD_TITLE_1, text=GOOD_TEXT_1)

    result = run_research_pipeline(TOPIC, task_dir, search=search, fetcher=fetcher)
    assert BLOCKED_URL not in fetched
    assert fetched == [GOOD_URL_1]
    # Only one new verified source (plus the prior blocked record cannot count).
    assert result["status"] == "partial"
    assert result["verified_source_count"] == 1


def test_pipeline_does_not_refetch_unavailable_url_and_keeps_source_url(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-failed-resume"
    calls: list[str] = []

    def search(_query: str) -> str:
        return f"- Failed: Germany master's applications (source: {GOOD_URL_1})" + chr(10)

    def failed_fetcher(url: str) -> FetchedPage:
        calls.append(url)
        raise RuntimeError("offline")

    first = run_research_pipeline(TOPIC, task_dir, search=search, fetcher=failed_fetcher)
    assert first["status"] == "partial"
    assert calls == [GOOD_URL_1]

    def must_not_fetch(url: str) -> FetchedPage:
        raise AssertionError(f"previously failed URL was fetched again: {url}")

    second = run_research_pipeline(TOPIC, task_dir, search=search, fetcher=must_not_fetch)
    assert second["status"] == "partial"
    assert second["sources"] == []
    records = [
        json.loads(line)
        for line in (task_dir / EVIDENCE_FILENAME).read_text(encoding="utf-8").splitlines()
    ]
    assert len(records) == 1
    assert records[0]["url"] == GOOD_URL_1
    assert records[0]["requested_url"] == GOOD_URL_1
    assert records[0]["status"] == "unavailable"


def test_final_redirect_url_is_kept_without_inventing_or_rewriting_source_url() -> None:
    final_url = "https://www.daad.de/en/study-in-germany/applications/?from=search#deadlines"
    evidence = fetch_and_assess(
        GOOD_URL_1,
        TOPIC,
        lambda _url: {
            "url": final_url,
            "title": GOOD_TITLE_1,
            "text": GOOD_TEXT_1,
            "publisher": "DAAD",
        },
    )
    assert evidence.url == final_url
    assert evidence.requested_url == GOOD_URL_1
    rendered = render_source_list([evidence])
    assert final_url in rendered
    assert rendered.count("https://") == 1
