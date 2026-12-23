"""Focused tests for Phase 7A research evidence (stdlib-only, no network)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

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

TOPIC = "Germany master's applications"
GOOD_URL = "https://www.daad.de/en/study-in-germany/applications/"
GOOD_TITLE = "Master's programmes in Germany - DAAD"
GOOD_TEXT = (
    "Applications for international students to master's programmes in Germany "
    "are submitted directly to each university. Check deadlines and language "
    "requirements before applying."
)


def test_valid_source_is_verified_with_full_evidence() -> None:
    evidence = assess_source(GOOD_URL, GOOD_TITLE, GOOD_TEXT, TOPIC)
    assert evidence.status == "verified"
    assert evidence.url == GOOD_URL
    assert evidence.title == GOOD_TITLE
    assert evidence.accessed_at.endswith("Z")
    assert len(evidence.content_sha256) == 64
    assert evidence.content_sha256 != EMPTY_SHA256
    assert evidence.excerpt
    assert evidence.claims == ()
    assert evidence.classification == "unverified"
    assert evidence.retrieval_status == "verified"
    assert (
        evidence.excerpt_sha256
        == __import__("hashlib").sha256(evidence.excerpt.encode()).hexdigest()
    )


def test_empty_body_is_not_verified() -> None:
    empty = assess_source(GOOD_URL, GOOD_TITLE, "", TOPIC)
    assert empty.status == "empty"
    assert empty.excerpt == ""
    assert empty.content_sha256 == EMPTY_SHA256

    whitespace = assess_source(GOOD_URL, GOOD_TITLE, "   \n\t  ", TOPIC)
    assert whitespace.status == "empty"
    assert whitespace.excerpt == ""

    hinted = assess_source(GOOD_URL, GOOD_TITLE, GOOD_TEXT, TOPIC, status_hint="empty")
    assert hinted.status == "empty"


def test_blocked_status_and_blocked_page_markers() -> None:
    hinted = assess_source(GOOD_URL, GOOD_TITLE, GOOD_TEXT, TOPIC, status_hint="blocked")
    assert hinted.status == "blocked"

    captcha = assess_source(
        "https://example.org/search",
        "Just a moment...",
        "Checking your browser before accessing the site.",
        TOPIC,
    )
    assert captcha.status == "blocked"

    login = assess_source(
        "https://example.org/portal",
        "Example Portal",
        "Please log in to continue to your account.",
        TOPIC,
    )
    assert login.status == "blocked"


def test_wrong_subject_page_is_irrelevant() -> None:
    evidence = assess_source(
        "https://example.org/gardening",
        "Tomato gardening tips",
        "Water your tomato plants daily and add compost in spring.",
        TOPIC,
    )
    assert evidence.status == "irrelevant"

    empty_topic = assess_source(GOOD_URL, GOOD_TITLE, GOOD_TEXT, "")
    assert empty_topic.status == "irrelevant"


@pytest.mark.parametrize(
    "bad_url",
    [
        "file:///etc/passwd",
        "data:text/html,<h1>hi</h1>",
        "javascript:alert(1)",
        "ftp://example.com/file.txt",
        "/relative/path",
        "//example.com/path",
        "https://user:pass@example.com/",
        "https://user@example.com/",
        "http://localhost/",
        "http://localhost:8080/",
        "http://foo.localhost/",
        "http://127.0.0.1/",
        "http://10.0.0.5/",
        "http://192.168.1.20/",
        "http://172.16.0.1/",
        "http://169.254.169.254/latest/meta-data/",
        "http://[::1]/",
        "http://[fe80::1]/",
        "http://[::ffff:127.0.0.1]/",
        "http://0.0.0.0/",
        "http://intranet/",
        "http://printer.local/",
        "https://example.com/with space",
        "http://127.1/",
        "http://0x7f000001/",
        "http://0177.0.0.1/",
        "http://example.999/",
        "http://example.com:0/",
        "http://a..example.com/",
        "http://-bad.example.com/",
    ],
)
def test_private_and_non_http_urls_are_rejected(bad_url: str) -> None:
    with pytest.raises(ValueError):
        validate_source_url(bad_url)


def test_public_urls_are_accepted_and_preserved() -> None:
    assert validate_source_url(GOOD_URL) == GOOD_URL
    assert validate_source_url("http://example.com/a?b=1#c") == "http://example.com/a?b=1#c"
    assert validate_source_url("https://8.8.8.8/dns") == "https://8.8.8.8/dns"
    assert validate_source_url("https://bücher.de/research") == "https://bücher.de/research"
    assert (
        validate_source_url("https://xn--bcher-kva.de/research")
        == "https://xn--bcher-kva.de/research"
    )

    with pytest.raises(ValueError):
        assess_source("http://127.0.0.1/secret", "Title", GOOD_TEXT, TOPIC)
    with pytest.raises(ValueError):
        SourceEvidence(
            url="file:///tmp/x.html",
            title="x",
            accessed_at="2026-12-19T00:00:00Z",
            status="verified",
            content_sha256="a" * 64,
            excerpt="x",
            claims=(),
        )


def test_jsonl_round_trip_and_verified_filtering(tmp_path: Path) -> None:
    task_dir = tmp_path / "task-123"
    verified = SourceEvidence(
        url=GOOD_URL,
        title=GOOD_TITLE,
        accessed_at="2026-12-19T10:00:00Z",
        status="verified",
        content_sha256="a" * 64,
        excerpt="Applications for international students...",
        claims=("applications go to each university",),
    )
    empty = assess_source("https://example.org/empty", "Empty", "", TOPIC)
    blocked = assess_source(GOOD_URL, GOOD_TITLE, GOOD_TEXT, TOPIC, status_hint="blocked")
    irrelevant = assess_source(
        "https://example.org/garden",
        "Gardening",
        "Tomatoes need water.",
        TOPIC,
    )

    for item in (verified, empty, blocked, irrelevant):
        written = append_evidence_jsonl(task_dir, item)
        assert written.parent == task_dir.resolve()
        assert written.name == EVIDENCE_FILENAME

    loaded = load_verified_sources(task_dir)
    assert loaded == [verified]
    assert loaded[0].claims == ("applications go to each university",)

    rendered = render_source_list(loaded)
    assert GOOD_URL in rendered
    assert "2026-12-19" in rendered
    assert "example.org/empty" not in rendered
    assert "example.org/garden" not in rendered

    full = render_source_list([*loaded, empty, blocked, irrelevant], require_verified=False)
    assert GOOD_URL in full
    assert "example.org/empty" in full
    assert "[empty - not used as a source]" in full
    assert "[blocked - not used as a source]" in full
    assert "[irrelevant - not used as a source]" in full

    # A hand-edited line with a non-public URL or empty excerpt must not load.
    with (task_dir / EVIDENCE_FILENAME).open("a", encoding="utf-8") as handle:
        handle.write(
            json.dumps(
                {
                    "url": "file:///etc/passwd",
                    "title": "bad",
                    "accessed_at": "2026-12-19T10:00:00Z",
                    "status": "verified",
                    "content_sha256": "b" * 64,
                    "excerpt": "bad",
                    "claims": [],
                }
            )
            + "\n"
        )
        handle.write(
            json.dumps(
                {
                    "url": "https://example.org/no-text",
                    "title": "no text",
                    "accessed_at": "2026-12-19T10:00:00Z",
                    "status": "verified",
                    "content_sha256": EMPTY_SHA256,
                    "excerpt": "",
                    "claims": [],
                }
            )
            + "\n"
        )
    assert load_verified_sources(task_dir) == [verified]


def test_no_fabricated_url(tmp_path: Path) -> None:
    url = "https://www.daad.de/en/study-in-germany/applications/?lang=en#deadlines"
    evidence = assess_source(url, GOOD_TITLE, GOOD_TEXT, TOPIC)
    assert evidence.status == "verified"
    assert evidence.url == url

    rendered = render_source_list([evidence])
    assert url in rendered
    assert rendered.count("http") == 1
    assert "example.com" not in rendered

    # Failed/rejected assessments still keep only the supplied URL, never a guess.
    empty = assess_source(url, GOOD_TITLE, "", TOPIC)
    assert empty.url == url
    assert render_source_list([empty]) == ""

    assert load_verified_sources(tmp_path / "missing") == []
    assert render_source_list([]) == ""

    with pytest.raises(ValueError):
        assess_source("not a url", GOOD_TITLE, GOOD_TEXT, TOPIC)


def test_evidence_metadata_and_excerpt_hash_round_trip(tmp_path: Path) -> None:
    evidence = assess_source(
        GOOD_URL,
        GOOD_TITLE,
        GOOD_TEXT,
        TOPIC,
        publisher="  German Academic Exchange Service  ",
    )
    append_evidence_jsonl(tmp_path, evidence)
    record = json.loads((tmp_path / EVIDENCE_FILENAME).read_text(encoding="utf-8"))
    assert record["publisher"] == "German Academic Exchange Service"
    assert record["classification"] == "unverified"
    assert record["retrieval_status"] == "verified"
    assert record["requested_url"] == GOOD_URL
    assert (
        record["excerpt_sha256"]
        == __import__("hashlib").sha256(record["excerpt"].encode()).hexdigest()
    )
    loaded = load_verified_sources(tmp_path)
    assert loaded[0].publisher == evidence.publisher
    assert loaded[0].excerpt_sha256 == evidence.excerpt_sha256


@pytest.mark.parametrize(
    "challenge_text",
    [
        "Germany applications information. Complete the security check to continue.",
        "Germany study details. Enable cookies to continue.",
        "Germany study overview. Performing security verification.",
        "Germany application notes. Temporary block due to automated queries.",
    ],
)
def test_challenge_pages_are_blocked_not_verified(challenge_text: str) -> None:
    evidence = assess_source(GOOD_URL, GOOD_TITLE, challenge_text, TOPIC)
    assert evidence.status == "blocked"
    assert evidence.classification == "unavailable"


def test_incomplete_extraction_is_not_verified() -> None:
    evidence = assess_source(
        GOOD_URL,
        GOOD_TITLE,
        "Germany applications are outlined here. JavaScript is required to view the full content.",
        TOPIC,
    )
    assert evidence.status == "incomplete"
    assert evidence.classification == "unavailable"
    assert evidence not in load_verified_sources(Path("nonexistent-evidence-directory"))
