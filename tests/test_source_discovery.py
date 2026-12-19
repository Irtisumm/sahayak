"""Offline tests for deterministic Phase 7A source discovery.

No network is used: all HTTP responses come from an injected fake transport.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping
from urllib.parse import parse_qs, urlsplit

import pytest

from apps.source_discovery import (
    MAX_CANDIDATES,
    HttpResponse,
    discover_source_urls,
    extract_links,
    parse_robots_sitemaps,
    parse_sitemap,
    resolve_official_domains,
    score_link,
)

TU_TOPIC = "TU Darmstadt M.Sc. IT Security"
TU_APEX = "https://tu-darmstadt.de/"
TU_ROBOTS = "https://tu-darmstadt.de/robots.txt"
TU_WWW = "https://www.tu-darmstadt.de"
TU_SITEMAP = f"{TU_WWW}/sitemap.xml"
TU_LISTING = f"{TU_WWW}/studium/studienangebot/"
TU_PROGRAM = f"{TU_WWW}/studium/studienangebot/studiengang_341504.de.jsp"

TU_ROBOTS_TEXT = """# robots.txt
User-agent: *
Allow: /
Sitemap: https://www.tu-darmstadt.de/sitemap.xml
"""

TU_SITEMAP_XML = f"""<?xml version="1.0" encoding="UTF-8"?>
<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
  <url><loc>{TU_LISTING}</loc></url>
  <url><loc>{TU_WWW}/forschung/</loc></url>
  <url><loc>http://127.0.0.1/private</loc></url>
</urlset>
"""

TU_HOMEPAGE_HTML = """<!doctype html>
<html><head><title>TU Darmstadt</title></head>
<body>
  <nav>
    <a href="/studium/studienangebot/">Study programmes at TU Darmstadt</a>
    <a href="/forschung/">Research</a>
    <a href="/kontakt/">Contact</a>
    <a href="https://external.example/tu">External</a>
    <a href="http://127.0.0.1/secret">M.Sc. IT Security</a>
    <a href="http://localhost/it">M.Sc. IT Security</a>
    <a href="https://user:pass@www.tu-darmstadt.de/private">M.Sc. IT Security</a>
    <a href="file:///etc/passwd">M.Sc. IT Security</a>
  </nav>
</body></html>
"""

TU_LISTING_HTML = """<!doctype html>
<html><head><title>Study programmes</title></head>
<body>
  <h1>Study programmes at TU Darmstadt</h1>
  <ul>
    <li><a href="/studium/studienangebot/studiengang_341504.de.jsp">M.Sc. IT Security</a></li>
    <li><a href="/studium/studienangebot/studiengang_341505.de.jsp">M.Sc. Computer Science</a></li>
    <li><a href="/studium/studienangebot/studiengang_341506.de.jsp">M.Sc. Mechanical Engineering</a></li>
    <li><a href="/studium/studienangebot/studiengang_341507.de.jsp">M.Sc. Aerospace Engineering</a></li>
  </ul>
  <a href="/impressum/">Impressum</a>
  <a href="http://10.0.0.5/internal">M.Sc. IT Security</a>
</body></html>
"""


def _response(body: str = "", *, url: str | None = None, status_code: int = 200) -> HttpResponse:
    return HttpResponse(url=url, status_code=status_code, text=body)


class FakeTransport:
    """Injected transport that records calls and serves canned responses."""

    def __init__(
        self,
        routes: Mapping[str, object] | None = None,
        *,
        handler: Callable[[str], object] | None = None,
    ) -> None:
        self.routes = dict(routes or {})
        self.handler = handler
        self.calls: list[tuple[str, int, float]] = []

    def __call__(self, url: str, *, max_bytes: int, timeout: float) -> object:
        self.calls.append((url, max_bytes, timeout))
        if url in self.routes:
            value = self.routes[url]
        elif self.handler is not None:
            value = self.handler(url)
        else:
            value = None
        if isinstance(value, BaseException):
            raise value
        return value

    @property
    def urls(self) -> list[str]:
        return [url for url, _max_bytes, _timeout in self.calls]


def _tu_routes() -> dict[str, object]:
    return {
        TU_ROBOTS: _response(
            TU_ROBOTS_TEXT,
            url=f"{TU_WWW}/robots.txt",
        ),
        TU_SITEMAP: _response(TU_SITEMAP_XML, url=TU_SITEMAP),
        TU_APEX: _response(TU_HOMEPAGE_HTML, url=f"{TU_WWW}/"),
        TU_LISTING: _response(TU_LISTING_HTML, url=TU_LISTING),
    }


def test_demo_discovers_tu_darmstadt_it_security_from_program_listing() -> None:
    transport = FakeTransport(_tu_routes())

    urls = discover_source_urls(TU_TOPIC, transport=transport)

    assert urls[0] == TU_PROGRAM
    assert "studiengang_341504" in urls[0]
    assert urls[1] == TU_LISTING
    assert len(urls) <= MAX_CANDIDATES
    assert all(url.startswith("https://") for url in urls)
    assert all(url.startswith(TU_WWW) for url in urls)

    # The program URL is discovered from the listing page (depth 2), not
    # fetched directly, and the listing page is fetched exactly once.
    assert TU_LISTING in transport.urls
    assert transport.urls.count(TU_LISTING) == 1
    assert TU_PROGRAM not in transport.urls
    assert TU_ROBOTS in transport.urls
    assert TU_SITEMAP in transport.urls

    # No private/unsafe or external URL was ever fetched and no Wikipedia
    # lookup was needed because the explicit registry matched.
    joined_calls = "\n".join(transport.urls)
    for forbidden in (
        "127.0.0.1",
        "localhost",
        "10.0.0.5",
        "user:pass",
        "external.example",
        "en.wikipedia.org",
    ):
        assert forbidden not in joined_calls
    for forbidden in ("127.0.0.1", "localhost", "10.0.0.5", "user:pass", "external.example"):
        assert all(forbidden not in url for url in urls)


def test_registry_resolution_is_deterministic_without_transport_calls() -> None:
    transport = FakeTransport()

    domains = resolve_official_domains("DAAD study in Germany", transport=transport)

    assert domains == ["daad.de", "study-in-germany.de"]
    assert transport.calls == []


def test_resolve_official_domains_uses_wikipedia_search_and_externallinks() -> None:
    seen_queries: list[dict[str, list[str]]] = []

    def handler(url: str) -> object:
        parsed = urlsplit(url)
        assert parsed.scheme == "https"
        assert parsed.hostname == "en.wikipedia.org"
        assert parsed.path == "/w/api.php"
        query = parse_qs(parsed.query)
        seen_queries.append(query)
        if query.get("list") == ["search"]:
            return HttpResponse(
                text=json.dumps({"query": {"search": [{"title": "University of Example"}]}})
            )
        if query.get("prop") == ["extlinks"]:
            assert query.get("titles") == ["University of Example"]
            payload = {
                "query": {
                    "pages": {
                        "1": {
                            "title": "University of Example",
                            "extlinks": [
                                {"*": "https://www.example.edu/"},
                                {"*": "https://www.example.edu/studies"},
                                {"*": "https://www.facebook.com/example"},
                                {"*": "http://127.0.0.1/admin"},
                                {"*": "https://www.example.edu/about"},
                            ],
                        }
                    }
                }
            }
            return HttpResponse(text=json.dumps(payload))
        raise AssertionError(f"unexpected URL: {url}")

    transport = FakeTransport(handler=handler)

    domains = resolve_official_domains("University of Example", transport=transport)

    assert domains == ["example.edu"]
    assert len(seen_queries) == 2
    assert len(transport.calls) == 2


def test_no_match_topic_returns_no_candidates() -> None:
    def handler(url: str) -> object:
        query = parse_qs(urlsplit(url).query)
        if query.get("list") == ["search"]:
            return HttpResponse(text=json.dumps({"query": {"search": []}}))
        raise AssertionError(f"unexpected URL: {url}")

    transport = FakeTransport(handler=handler)

    assert resolve_official_domains("Zzzq nonexistent topic", transport=transport) == []
    assert discover_source_urls("Zzzq nonexistent topic", transport=transport) == []
    assert len(transport.calls) == 2  # one resolve + one discovery search; no extlinks
    assert all("prop=extlinks" not in url for url in transport.urls)


def test_resolved_domain_with_no_topic_matching_links_returns_nothing() -> None:
    transport = FakeTransport(
        {
            TU_ROBOTS: _response("User-agent: *\nDisallow:\n"),
            TU_APEX: _response(
                '<a href="/forschung/">Research</a>'
                '<a href="/kontakt/">Contact</a>'
                '<a href="https://external.example/tu-darmstadt">External</a>',
                url=f"{TU_WWW}/",
            ),
        }
    )

    assert discover_source_urls("TU Darmstadt quantum basket weaving", transport=transport) == []
    assert all("external.example" not in url for url in transport.urls)


def test_extract_links_rejects_private_and_unsafe_urls() -> None:
    html_text = """
    <a href="/valid/page">Valid page</a>
    <a href="http://127.0.0.1/admin">Loopback</a>
    <a href="http://localhost/x">Localhost</a>
    <a href="http://10.0.0.5/">Private ten</a>
    <a href="http://169.254.169.254/latest/meta-data/">Link local</a>
    <a href="https://[::1]/">IPv6 loopback</a>
    <a href="file:///etc/passwd">File</a>
    <a href="javascript:alert(1)">JS</a>
    <a href="https://user:pass@www.tu-darmstadt.de/secret">Creds</a>
    <a href="//www.tu-darmstadt.de/proto-relative">Protocol relative</a>
    <a href="/search?q=a&amp;lang=en">Query</a>
    <a href="#section">Fragment</a>
    <img src="/image.png">
    """

    links = extract_links(html_text, f"{TU_WWW}/studium/")

    assert [(link.url, link.anchor) for link in links] == [
        ("https://www.tu-darmstadt.de/valid/page", "Valid page"),
        ("https://www.tu-darmstadt.de/proto-relative", "Protocol relative"),
        ("https://www.tu-darmstadt.de/search?q=a&lang=en", "Query"),
    ]


def test_unsafe_redirect_and_external_final_url_are_rejected() -> None:
    transport = FakeTransport(
        {
            "https://daad.de/robots.txt": _response(
                "Sitemap: https://evil.example/sitemap.xml",
                url="https://evil.example/robots.txt",
            ),
            "https://daad.de/": _response(
                '<a href="/scholarships/valid">Scholarships</a>',
                url="http://127.0.0.1/",
            ),
        }
    )

    assert discover_source_urls("DAAD scholarships", transport=transport) == []
    assert all("evil.example" not in url for url in transport.urls)
    assert all("127.0.0.1" not in url for url in transport.urls)


def test_parse_robots_and_sitemap_variants() -> None:
    robots = """# robots.txt
User-agent: *
Disallow: /private
Sitemap: https://www.tu-darmstadt.de/sitemap.xml
sitemap : /relative-sitemap.xml
Sitemap: http://127.0.0.1/private.xml
Sitemap: https://www.tu-darmstadt.de/sitemap.xml
"""
    assert parse_robots_sitemaps(robots, f"{TU_WWW}/robots.txt") == [
        "https://www.tu-darmstadt.de/sitemap.xml",
        "https://www.tu-darmstadt.de/relative-sitemap.xml",
    ]

    urlset = """<?xml version="1.0" encoding="UTF-8"?>
    <urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <url><loc>https://www.tu-darmstadt.de/a?x=1&amp;y=2</loc></url>
      <url><loc>/b</loc></url>
      <url><loc>http://127.0.0.1/x</loc></url>
      <url><loc>https://www.tu-darmstadt.de/a?x=1&amp;y=2</loc></url>
    </urlset>
    """
    parsed = parse_sitemap(urlset, TU_SITEMAP)
    assert parsed.page_urls == (
        "https://www.tu-darmstadt.de/a?x=1&y=2",
        "https://www.tu-darmstadt.de/b",
    )
    assert parsed.child_sitemaps == ()

    index = """<sitemapindex xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">
      <sitemap><loc>https://www.tu-darmstadt.de/pages.xml</loc></sitemap>
      <sitemap><loc>http://10.0.0.1/private.xml</loc></sitemap>
    </sitemapindex>"""
    parsed = parse_sitemap(index, TU_SITEMAP)
    assert parsed.page_urls == ()
    assert parsed.child_sitemaps == ("https://www.tu-darmstadt.de/pages.xml",)

    malformed_urlset = (
        "<sm:urlset><sm:url><sm:loc>https://www.tu-darmstadt.de/c</sm:loc></sm:url>"
    )
    assert parse_sitemap(malformed_urlset, TU_SITEMAP).page_urls == (
        "https://www.tu-darmstadt.de/c",
    )

    malformed_index = "<sitemapindex><sitemap><loc>/child.xml</loc></sitemap>"
    assert parse_sitemap(malformed_index, f"{TU_WWW}/sitemap-index.xml").child_sitemaps == (
        "https://www.tu-darmstadt.de/child.xml",
    )


def test_discovery_follows_sitemap_index_and_respects_depth_limit() -> None:
    topic = "TUM M.Sc. Informatics"
    index_url = "https://tum.de/sitemap-index.xml"
    pages_url = "https://tum.de/sitemap-pages.xml"
    listing_url = "https://tum.de/en/studies/degree-programs/"
    informatics_url = f"{listing_url}informatics"
    informatics_msc_url = f"{listing_url}informatics-msc"
    deeper_url = f"{listing_url}informatics/deep-module"
    evil_sitemap = "https://evil.example/sitemap.xml"

    transport = FakeTransport(
        {
            "https://tum.de/robots.txt": _response(f"Sitemap: {index_url}"),
            index_url: _response(
                f"<sitemapindex><sitemap><loc>{pages_url}</loc></sitemap>"
                f"<sitemap><loc>{evil_sitemap}</loc></sitemap></sitemapindex>"
            ),
            pages_url: _response(
                f"<urlset><url><loc>{informatics_url}</loc></url>"
                f"<url><loc>{listing_url}</loc></url>"
                f"<url><loc>https://tum.de/en/student-life/housing</loc></url></urlset>"
            ),
            listing_url: _response(
                '<a href="/en/studies/degree-programs/informatics-msc">M.Sc. Informatics</a>',
                url=listing_url,
            ),
            informatics_msc_url: _response(
                '<a href="/en/studies/degree-programs/informatics/deep-module">'
                "M.Sc. Informatics module</a>",
                url=informatics_msc_url,
            ),
        }
    )

    urls = discover_source_urls(topic, transport=transport)

    assert urls == [informatics_msc_url, informatics_url]
    assert evil_sitemap not in transport.urls
    assert pages_url in transport.urls
    # Depth-2 candidates are not fetched, so depth-3 links are not discovered.
    assert informatics_msc_url not in transport.urls
    assert deeper_url not in urls
    assert deeper_url not in transport.urls


def test_deterministic_ordering_and_candidate_cap() -> None:
    names = ["zeta", "alpha", "mike", "bravo", "yankee", "delta", "charlie", "echo"]
    links = [f"/scholarships/{name}" for name in names]

    def build_transport(order: list[str]) -> FakeTransport:
        html = "".join(f'<a href="{path}">Scholarships</a>' for path in order)
        return FakeTransport(
            {
                "https://daad.de/": _response(html, url="https://www.daad.de/"),
            }
        )

    first = discover_source_urls(
        "DAAD scholarships",
        transport=build_transport(links),
        max_candidates=10,
    )
    second = discover_source_urls(
        "DAAD scholarships",
        transport=build_transport(list(reversed(links))),
        max_candidates=10,
    )

    assert first == second
    assert len(first) == MAX_CANDIDATES
    assert first == sorted(first)
    assert first == [
        "https://www.daad.de/scholarships/alpha",
        "https://www.daad.de/scholarships/bravo",
        "https://www.daad.de/scholarships/charlie",
        "https://www.daad.de/scholarships/delta",
        "https://www.daad.de/scholarships/echo",
        "https://www.daad.de/scholarships/mike",
    ]


def test_score_link_uses_anchor_and_url_tokens() -> None:
    assert score_link(TU_PROGRAM, "M.Sc. IT Security", TU_TOPIC) > score_link(
        TU_PROGRAM,
        "M.Sc. Computer Science",
        TU_TOPIC,
    )
    assert score_link("https://example.edu/studies/it-security", "", TU_TOPIC) > 0
    assert score_link("https://example.edu/about", "Contact", TU_TOPIC) == 0


def test_max_bytes_timeout_and_transport_errors_are_bounded() -> None:
    big_homepage = " " * 200 + '<a href="/scholarships/found">Scholarships</a>'
    transport = FakeTransport(
        {
            "https://daad.de/": _response(big_homepage, url="https://www.daad.de/"),
        }
    )

    urls = discover_source_urls(
        "DAAD scholarships",
        transport=transport,
        max_bytes=128,
        timeout=3.5,
    )

    assert urls == []
    assert transport.calls
    assert all(max_bytes == 128 and timeout == 3.5 for _url, max_bytes, timeout in transport.calls)

    timeout_transport = FakeTransport({"https://daad.de/": TimeoutError("timed out")})
    assert (
        discover_source_urls(
            "DAAD scholarships",
            transport=timeout_transport,
            max_bytes=512,
            timeout=1.0,
        )
        == []
    )

    with pytest.raises(ValueError):
        discover_source_urls("DAAD scholarships", transport=FakeTransport(), max_bytes=0)
    with pytest.raises(ValueError):
        discover_source_urls("DAAD scholarships", transport=FakeTransport(), timeout=0)
    with pytest.raises(ValueError):
        discover_source_urls("   ", transport=FakeTransport())
