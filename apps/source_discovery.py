"""Deterministic official-source discovery for Phase 7A research.

General ``web_search`` results are unreliable from the current network, while
the research pipeline works well when given official URLs.  This module bridges
that gap deterministically and testably:

1. Resolve official domains for a topic from a small explicit registry of
   common German education/visa domains, falling back to the Wikipedia API
   (search + ``prop=extlinks``).
2. Fetch ``robots.txt``, declared sitemap(s) and the homepage.
3. Extract same-domain links, score them by topic-token overlap in anchor text
   and URL path (with a small navigation-cue tie-breaker for following listing
   pages), and follow at most two levels.
4. Return up to six candidate ``https`` URLs, rejecting private/unsafe URLs and
   enforcing ``max_bytes`` and ``timeout`` bounds.

HTTP access is injected (a callable ``(url, *, max_bytes, timeout)`` or an
object with ``fetch``/``get``) so tests never touch the network.  Every URL is
validated through :func:`apps.research_evidence.validate_source_url` before it
is fetched or returned, and redirects to a different/unsafe host are rejected.
"""

from __future__ import annotations

import html
import ipaddress
import json
import math
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from html.parser import HTMLParser
from itertools import pairwise
from types import MappingProxyType
from typing import Protocol, cast, runtime_checkable
from urllib.parse import unquote, urlencode, urljoin, urlsplit, urlunsplit

from apps.research_evidence import validate_source_url

DEFAULT_MAX_BYTES = 512_000
DEFAULT_TIMEOUT = 10.0
MAX_CANDIDATES = 6
MAX_DEPTH = 2
DEFAULT_MAX_FOLLOW_LINKS = 8
MAX_FOLLOW_LINKS = 10
WIKIPEDIA_API_URL = "https://en.wikipedia.org/w/api.php"

_MAX_OFFICIAL_DOMAINS = 3
_MAX_WIKIPEDIA_TITLES = 2
_MAX_WIKIPEDIA_DOMAINS = 2
_MAX_SITEMAPS_PER_DOMAIN = 4
_MAX_SITEMAP_DEPTH = 1
_MAX_REQUESTS = 40
_MAX_ANCHOR_CHARS = 300
_MAX_TOPIC_CHARS = 220
_USER_AGENT = "SahayakSourceDiscovery/1.0 (owner-approved personal assistant)"

# Explicit registry of common German education/visa domains. Aliases are
# matched as normalized token sets, so "TU Darmstadt" matches "tu darmstadt".
OFFICIAL_DOMAIN_REGISTRY: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "tu-darmstadt.de": (
            "tu darmstadt",
            "technische universitaet darmstadt",
            "darmstadt university of technology",
        ),
        "daad.de": (
            "daad",
            "german academic exchange service",
            "deutscher akademischer austauschdienst",
        ),
        "uni-assist.de": ("uni assist", "uni-assist"),
        "make-it-in-germany.com": ("make it in germany",),
        "study-in-germany.de": ("study in germany",),
        "anabin.kmk.org": ("anabin",),
        "auswaertiges-amt.de": (
            "auswaertiges amt",
            "german foreign office",
            "federal foreign office",
        ),
        "bamf.de": (
            "bamf",
            "federal office for migration and refugees",
        ),
        "hochschulkompass.de": (
            "hochschulkompass",
            "higher education compass",
        ),
        "uni-luebeck.de": (
            "university of luebeck",
            "universitaet zu luebeck",
            "uni luebeck",
            "luebeck",
        ),
        "b-tu.de": (
            "btu cottbus",
            "brandenburg university of technology",
            "cottbus senftenberg",
        ),
        "uni-saarland.de": (
            "saarland university",
            "universitaet des saarlandes",
            "saarbruecken",
        ),
        "uni-bonn.de": ("university of bonn", "universitaet bonn"),
        "uni-freiburg.de": ("university of freiburg", "universitaet freiburg"),
        "uni-mannheim.de": ("university of mannheim", "universitaet mannheim"),
        "tu-berlin.de": ("tu berlin", "technische universitaet berlin"),
        "uni-passau.de": ("university of passau", "universitaet passau"),
        "uni-wuerzburg.de": ("university of wuerzburg", "universitaet wuerzburg"),
        "tum.de": (
            "tum",
            "technical university of munich",
            "technische universitaet muenchen",
        ),
        "lmu.de": (
            "lmu",
            "ludwig maximilian university",
            "ludwig maximilians universitaet",
        ),
        "uni-heidelberg.de": (
            "heidelberg university",
            "universitaet heidelberg",
            "ruprecht karls university",
        ),
        "kit.edu": (
            "kit",
            "karlsruhe institute of technology",
        ),
        "rwth-aachen.de": ("rwth aachen", "rwth"),
        "fu-berlin.de": (
            "freie universitaet berlin",
            "free university of berlin",
        ),
        "hu-berlin.de": (
            "humboldt universitaet zu berlin",
            "humboldt university of berlin",
        ),
        "uni-stuttgart.de": (
            "university of stuttgart",
            "universitaet stuttgart",
        ),
        "uni-koeln.de": (
            "university of cologne",
            "universitaet zu koeln",
        ),
    }
)

# Known official programme-listing pages. These are source-index entry points,
# not answers; the crawler still fetches and grades the linked programme pages.
OFFICIAL_LISTING_URLS: Mapping[str, tuple[str, ...]] = MappingProxyType(
    {
        "tu-darmstadt.de": (
            "https://www.tu-darmstadt.de/studieren/studieninteressierte/"
            "studienangebot_studiengaenge/index.de.jsp",
        ),
        "uni-saarland.de": (
            "https://www.uni-saarland.de/studium/angebot/master.html",
        ),
        "b-tu.de": ("https://www.b-tu.de/studium/studienangebot",),
        "uni-luebeck.de": (
            "https://www.uni-luebeck.de/studium/studienangebot.html",
        ),
        "uni-bonn.de": (
            "https://www.uni-bonn.de/de/studium/studienangebot",
        ),
    }
)

_DENIED_DOMAINS = frozenset(
    {
        "wikipedia.org",
        "wikimedia.org",
        "wikidata.org",
        "mediawiki.org",
        "google.com",
        "youtube.com",
        "facebook.com",
        "twitter.com",
        "x.com",
        "instagram.com",
        "linkedin.com",
        "xing.com",
        "archive.org",
        "doi.org",
        "jstor.org",
        "researchgate.net",
        "amazon.com",
        "apple.com",
        "microsoft.com",
    }
)

_SECOND_LEVEL_SUFFIXES = frozenset(
    {
        "ac.in",
        "ac.uk",
        "co.in",
        "co.jp",
        "co.uk",
        "com.au",
        "com.br",
        "com.cn",
        "edu.au",
        "gov.uk",
        "org.uk",
    }
)

_GERMAN_TRANSLATION = str.maketrans(
    {
        "ä": "ae",
        "ö": "oe",
        "ü": "ue",
        "ß": "ss",
        "Ä": "Ae",
        "Ö": "Oe",
        "Ü": "Ue",
    }
)
_MSC_RE = re.compile(r"(?<![A-Za-z])m\.?\s*sc\.?(?![A-Za-z])", re.IGNORECASE)
_BSC_RE = re.compile(r"(?<![A-Za-z])b\.?\s*sc\.?(?![A-Za-z])", re.IGNORECASE)
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_LOC_RE = re.compile(
    r"<\s*(?:[A-Za-z_][\w.-]*:)?loc\b[^>]*>(.*?)<\s*/\s*(?:[A-Za-z_][\w.-]*:)?loc\s*>",
    re.IGNORECASE | re.DOTALL,
)
_SITEMAPINDEX_RE = re.compile(
    r"<\s*(?:[A-Za-z_][\w.-]*:)?sitemapindex\b",
    re.IGNORECASE,
)

_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "above",
        "after",
        "all",
        "also",
        "am",
        "an",
        "and",
        "any",
        "are",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "below",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "does",
        "doing",
        "for",
        "from",
        "further",
        "had",
        "has",
        "have",
        "having",
        "how",
        "if",
        "in",
        "into",
        "is",
        "just",
        "me",
        "more",
        "most",
        "no",
        "nor",
        "not",
        "now",
        "of",
        "off",
        "on",
        "once",
        "only",
        "or",
        "other",
        "our",
        "out",
        "over",
        "own",
        "same",
        "should",
        "so",
        "some",
        "such",
        "than",
        "that",
        "the",
        "their",
        "them",
        "then",
        "there",
        "these",
        "they",
        "this",
        "those",
        "through",
        "to",
        "too",
        "under",
        "until",
        "up",
        "very",
        "was",
        "we",
        "were",
        "what",
        "when",
        "where",
        "which",
        "while",
        "who",
        "whom",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "das",
        "der",
        "die",
        "ein",
        "eine",
        "einer",
        "fuer",
        "im",
        "mit",
        "und",
        "von",
        "zum",
        "zur",
        "offiziell",
        "official",
        "site",
        "website",
        "page",
        "info",
        "information",
    }
)

_NAV_CUE_TOKENS = frozenset(
    {
        "admission",
        "admissions",
        "application",
        "applications",
        "bachelor",
        "bewerbung",
        "bewerbungen",
        "course",
        "courses",
        "degree",
        "degrees",
        "master",
        "program",
        "programme",
        "programs",
        "programmes",
        "studie",
        "studien",
        "studienangebot",
        "studiengang",
        "studiengaenge",
        "studiengange",
        "studies",
        "study",
        "studium",
    }
)

_SKIP_ASSET_EXTENSIONS = frozenset(
    {
        ".7z",
        ".avi",
        ".bmp",
        ".css",
        ".csv",
        ".doc",
        ".docx",
        ".eot",
        ".gif",
        ".gz",
        ".ico",
        ".jpeg",
        ".jpg",
        ".js",
        ".json",
        ".mov",
        ".mp3",
        ".mp4",
        ".otf",
        ".png",
        ".ppt",
        ".pptx",
        ".rar",
        ".rss",
        ".svg",
        ".tar",
        ".tif",
        ".tiff",
        ".ttf",
        ".txt",
        ".wav",
        ".webm",
        ".webp",
        ".woff",
        ".woff2",
        ".xls",
        ".xlsx",
        ".xml",
        ".zip",
    }
)
_ALLOWED_DOCUMENT_EXTENSIONS = frozenset({".pdf", ".html", ".htm", ".shtml", ".jsp", ".php", ".asp", ".aspx"})


@runtime_checkable
class HttpTransport(Protocol):
    """Callable HTTP transport contract used by source discovery."""

    def fetch(self, url: str, *, max_bytes: int, timeout: float) -> object:
        """Fetch ``url`` with byte and time bounds; return a response-like object."""
        ...


@dataclass(frozen=True)
class HttpResponse:
    """One HTTP response returned by an injected transport.

    ``url`` is the final URL after redirects when available.  ``text`` is the
    decoded body (already bounded by ``max_bytes`` by the transport or clipped
    by this module).  Non-2xx responses are treated as unavailable.
    """

    url: str | None = None
    status_code: int = 200
    text: str = ""
    content_type: str = "text/html"


@dataclass(frozen=True)
class ExtractedLink:
    """One public ``https`` link extracted from HTML."""

    url: str
    anchor: str


@dataclass(frozen=True)
class SitemapParse:
    """Normalized entries parsed from a sitemap (urlset or sitemapindex)."""

    page_urls: tuple[str, ...] = ()
    child_sitemaps: tuple[str, ...] = ()


@dataclass
class _LinkState:
    url: str
    depth: int
    score: int
    anchor: str
    fetched: bool = False


@dataclass
class _CrawlContext:
    transport: object
    max_bytes: int
    timeout: float
    requests: int = 0
    max_requests: int = _MAX_REQUESTS


def _clean_topic(topic: str) -> str:
    if not isinstance(topic, str):
        raise ValueError("research topic must be a string")
    cleaned = " ".join(topic.split())
    if not cleaned:
        raise ValueError("research topic must not be empty")
    return cleaned[:_MAX_TOPIC_CHARS].rstrip()


def _prepare_text(text: str) -> str:
    translated = text.translate(_GERMAN_TRANSLATION)
    normalized = _MSC_RE.sub("msc", translated)
    return _BSC_RE.sub("bsc", normalized)


def _normalize_token(token: str) -> str:
    lowered = token.casefold()
    if len(lowered) > 2 and lowered.endswith("'s"):
        lowered = lowered[:-2]
    if len(lowered) > 4 and lowered.endswith("s") and not lowered.endswith("ss"):
        lowered = lowered[:-1]
    return lowered


def _tokenize(text: str) -> list[str]:
    """Tokenize text deterministically, dropping stopwords and 1-char tokens."""
    tokens: list[str] = []
    for raw in _TOKEN_RE.findall(_prepare_text(text)):
        token = _normalize_token(raw)
        if len(token) >= 2 and token not in _STOPWORDS:
            tokens.append(token)
    return tokens


def _topic_token_sequence(topic: str) -> list[str]:
    if not isinstance(topic, str):
        raise ValueError("research topic must be a string")
    return _tokenize(" ".join(topic.split())[:_MAX_TOPIC_CHARS])


def score_link(url: str, anchor: str, topic: str) -> int:
    """Score one same-domain link by topic tokens in anchor text and URL path.

    Anchor-token matches weigh 3, URL-path-token matches weigh 2, and adjacent
    topic-token bigrams in the anchor/URL add 2/1 respectively.  The score is
    deterministic and depends only on the inputs.
    """
    topic_seq = _topic_token_sequence(topic)
    if not topic_seq:
        return 0
    topic_set = set(topic_seq)
    anchor_seq = _tokenize(anchor)
    url_seq = _tokenize(unquote(urlsplit(url).path))
    score = 3 * len(topic_set & set(anchor_seq)) + 2 * len(topic_set & set(url_seq))
    topic_bigrams = set(pairwise(topic_seq))
    if topic_bigrams:
        score += 2 * len(topic_bigrams & set(pairwise(anchor_seq)))
        score += len(topic_bigrams & set(pairwise(url_seq)))
    return score


_LISTING_CUE_TOKENS = frozenset(
    {
        "studienangebot",
        "studiengaenge",
        "studiengang",
        "angebot",
        "master",
        "degree",
        "degrees",
        "programmes",
        "programs",
        "courses",
        "course",
        "study",
        "studies",
    }
)


def _has_nav_cue(url: str, anchor: str) -> bool:
    tokens = set(_tokenize(anchor)) | set(_tokenize(unquote(urlsplit(url).path)))
    return bool(tokens & _NAV_CUE_TOKENS)


def _has_listing_cue(url: str, anchor: str) -> bool:
    tokens = set(_tokenize(anchor)) | set(_tokenize(unquote(urlsplit(url).path)))
    return bool(tokens & _LISTING_CUE_TOKENS)


def _base_domain(host: str) -> str:
    cleaned = host.strip().rstrip(".").lower()
    if cleaned.startswith("www."):
        cleaned = cleaned[4:]
    parts = cleaned.split(".")
    if len(parts) >= 3 and ".".join(parts[-2:]) in _SECOND_LEVEL_SUFFIXES:
        return ".".join(parts[-3:])
    if len(parts) >= 2:
        return ".".join(parts[-2:])
    return cleaned


def _host_matches_domain(host: str, domain: str) -> bool:
    host_norm = host.strip().rstrip(".").lower()
    domain_norm = domain.strip().rstrip(".").lower()
    if host_norm.startswith("www."):
        host_norm = host_norm[4:]
    if domain_norm.startswith("www."):
        domain_norm = domain_norm[4:]
    if host_norm == domain_norm:
        return True
    # A bare suffix such as "com" must never match every host under that TLD.
    if "." not in domain_norm:
        return False
    if host_norm.endswith("." + domain_norm):
        return True
    if domain_norm == _base_domain(domain_norm):
        return _base_domain(host_norm) == domain_norm
    return False


def _host_on_domain(url: str, domain: str) -> bool:
    try:
        parsed = urlsplit(url)
    except ValueError:
        return False
    host = parsed.hostname
    if host is None:
        return False
    return _host_matches_domain(host, domain)


def _normalize_url(value: str, base_url: str, *, allow_asset: bool = False) -> str | None:
    """Resolve ``value`` against ``base_url`` and return a safe https URL.

    Returns ``None`` for non-http(s) schemes, credentials, private/unsafe
    hosts, unsupported ports/chars and other invalid targets.  Fragments are
    stripped and ``http`` is upgraded to ``https`` so candidates are always
    fetched and returned over TLS.
    """
    if not isinstance(value, str):
        return None
    raw = value.strip()
    if not raw or raw.startswith("#"):
        return None
    try:
        joined = urljoin(base_url, raw)
        parsed = urlsplit(joined)
    except ValueError:
        return None
    if parsed.scheme.lower() not in ("http", "https"):
        return None
    try:
        host = parsed.hostname
        port = parsed.port
    except ValueError:
        return None
    if not host:
        return None
    host = host.lower().rstrip(".")
    if not host:
        return None
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        return None
    if ":" in host:
        netloc = f"[{host}]"
    else:
        netloc = host
    if port is not None and port not in (80, 443):
        netloc = f"{netloc}:{port}"
    path = parsed.path or "/"
    lowered_path = path.lower()
    dot = lowered_path.rfind(".")
    if not allow_asset and dot >= 0 and "/" not in lowered_path[dot:]:
        suffix = lowered_path[dot:]
        if suffix in _SKIP_ASSET_EXTENSIONS:
            return None
    candidate = urlunsplit(("https", netloc, path, parsed.query, ""))
    try:
        return validate_source_url(candidate)
    except ValueError:
        return None


def _require_base_url(base_url: str) -> str:
    if not isinstance(base_url, str):
        raise ValueError("base_url must be a string")
    try:
        valid = validate_source_url(base_url)
    except ValueError as exc:
        raise ValueError("base_url must be a public http(s) URL") from exc
    normalized = _normalize_url(valid, valid, allow_asset=True)
    if normalized is None:
        raise ValueError("base_url must be a public http(s) URL")
    return normalized


class _AnchorParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.base_href: str | None = None
        self.links: list[tuple[str, str]] = []
        self._hrefs: list[str] = []
        self._texts: list[list[str]] = []
        self._skip = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        lowered = tag.lower()
        if lowered == "base":
            if self.base_href is None:
                for name, value in attrs:
                    if name.lower() == "href" and value and value.strip():
                        self.base_href = value.strip()
                        break
        elif lowered == "a":
            href = ""
            for name, value in attrs:
                if name.lower() == "href" and value:
                    href = value.strip()
                    break
            self._hrefs.append(href)
            self._texts.append([])
        elif lowered in {"script", "style", "noscript", "template"}:
            self._skip += 1

    def handle_endtag(self, tag: str) -> None:
        lowered = tag.lower()
        if lowered == "a" and self._hrefs:
            href = self._hrefs.pop()
            text = " ".join("".join(self._texts.pop()).split())
            if href:
                self.links.append((href, text[:_MAX_ANCHOR_CHARS]))
        elif lowered in {"script", "style", "noscript", "template"} and self._skip:
            self._skip -= 1

    def handle_data(self, data: str) -> None:
        if self._hrefs and not self._skip:
            self._texts[-1].append(data)


def extract_links(html_text: str, base_url: str) -> list[ExtractedLink]:
    """Extract public ``https`` links and anchor text from HTML, in source order."""
    if not isinstance(html_text, str):
        raise ValueError("html_text must be a string")
    base = _require_base_url(base_url)
    parser = _AnchorParser()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:
        pass
    document_base = base
    if parser.base_href:
        resolved_base = _normalize_url(parser.base_href, base)
        if resolved_base is not None:
            document_base = resolved_base
    links: list[ExtractedLink] = []
    seen: set[str] = set()
    for href, anchor in parser.links:
        url = _normalize_url(href, document_base)
        if url is None or url in seen:
            continue
        seen.add(url)
        cleaned_anchor = " ".join(html.unescape(anchor).split())[:_MAX_ANCHOR_CHARS]
        links.append(ExtractedLink(url=url, anchor=cleaned_anchor))
    return links


def parse_robots_sitemaps(text: str, base_url: str) -> list[str]:
    """Return normalized unique sitemap URLs declared in ``robots.txt``."""
    if not isinstance(text, str):
        raise ValueError("robots.txt content must be a string")
    base = _require_base_url(base_url)
    sitemaps: list[str] = []
    seen: set[str] = set()
    for raw_line in text.splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line or ":" not in line:
            continue
        key, value = line.split(":", 1)
        if key.strip().lower() != "sitemap":
            continue
        url = _normalize_url(value.strip(), base, allow_asset=True)
        if url is None or url in seen:
            continue
        seen.add(url)
        sitemaps.append(url)
    return sitemaps


def _local_name(tag: object) -> str:
    if not isinstance(tag, str):
        return ""
    return tag.rsplit("}", 1)[-1].lower()


def _strip_cdata(value: str) -> str:
    cleaned = value.strip()
    if cleaned.startswith("<![CDATA[") and cleaned.endswith("]]>"):
        return cleaned[9:-3].strip()
    return cleaned


def _sitemap_locs_from_xml(text: str) -> tuple[bool, list[str]] | None:
    payload = text.strip().lstrip("\ufeff").encode("utf-8")
    if not payload:
        return (False, [])
    try:
        root = ET.fromstring(payload)
    except (ET.ParseError, ValueError):
        return None
    is_index = _local_name(root.tag) == "sitemapindex"
    expected_entry = "sitemap" if is_index else "url"
    raw_locs: list[str] = []
    for entry in root:
        if _local_name(entry.tag) != expected_entry:
            continue
        loc_text: str | None = None
        for child in entry:
            if _local_name(child.tag) == "loc":
                loc_text = (child.text or "").strip()
                break
        if loc_text:
            raw_locs.append(_strip_cdata(loc_text))
    return is_index, raw_locs


def _sitemap_locs_from_regex(text: str) -> tuple[bool, list[str]]:
    is_index = _SITEMAPINDEX_RE.search(text) is not None
    raw_locs: list[str] = []
    for match in _LOC_RE.findall(text):
        cleaned = _strip_cdata(html.unescape(match))
        if cleaned:
            raw_locs.append(cleaned)
    return is_index, raw_locs


def parse_sitemap(text: str, base_url: str) -> SitemapParse:
    """Parse a sitemap urlset or sitemapindex into normalized entries.

    Handles XML namespaces, CDATA and malformed XML (falling back to a bounded
    ``<loc>`` regex).  Private/unsafe locs are dropped; relative locs resolve
    against ``base_url``; entries preserve document order and are de-duplicated.
    """
    if not isinstance(text, str):
        raise ValueError("sitemap content must be a string")
    base = _require_base_url(base_url)
    cleaned = text.strip().lstrip("\ufeff")
    parsed = _sitemap_locs_from_xml(cleaned)
    if parsed is not None:
        is_index, raw_locs = parsed
    else:
        is_index, raw_locs = _sitemap_locs_from_regex(cleaned)
    if not raw_locs and "<loc" in cleaned.lower():
        is_index, raw_locs = _sitemap_locs_from_regex(cleaned)
    urls: list[str] = []
    seen: set[str] = set()
    for raw_loc in raw_locs:
        normalized = _normalize_url(raw_loc, base, allow_asset=True)
        if normalized is None or normalized in seen:
            continue
        seen.add(normalized)
        urls.append(normalized)
    if is_index:
        return SitemapParse(page_urls=(), child_sitemaps=tuple(urls))
    return SitemapParse(page_urls=tuple(urls), child_sitemaps=())


def _coerce_status_code(value: object) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def _clip_text(text: str, max_bytes: int) -> str:
    encoded = text.encode("utf-8", "replace")
    if len(encoded) <= max_bytes:
        return text
    return encoded[:max_bytes].decode("utf-8", "ignore")


def _coerce_response(value: object, max_bytes: int) -> HttpResponse | None:
    if value is None:
        return None
    if isinstance(value, HttpResponse):
        response = value
    elif isinstance(value, str):
        response = HttpResponse(text=value)
    elif isinstance(value, bytes):
        response = HttpResponse(text=value.decode("utf-8", "replace"))
    elif isinstance(value, Mapping):
        data: Mapping[object, object] = value
        raw_text = data.get("text")
        if raw_text is None:
            raw_text = data.get("body", data.get("content", ""))
        if isinstance(raw_text, bytes):
            text = raw_text.decode("utf-8", "replace")
        elif isinstance(raw_text, str):
            text = raw_text
        else:
            text = ""
        raw_url = data.get("url", data.get("final_url"))
        url = raw_url.strip() if isinstance(raw_url, str) and raw_url.strip() else None
        status = _coerce_status_code(data.get("status_code", data.get("status", 200)))
        raw_type = data.get("content_type", "text/html")
        content_type = raw_type if isinstance(raw_type, str) else "text/html"
        response = HttpResponse(
            url=url,
            status_code=status if status is not None else 0,
            text=text,
            content_type=content_type,
        )
    else:
        raise TypeError(f"unsupported transport result type: {type(value).__name__}")
    if response.status_code < 200 or response.status_code >= 300:
        return None
    return HttpResponse(
        url=response.url,
        status_code=response.status_code,
        text=_clip_text(response.text, max_bytes),
        content_type=response.content_type,
    )


def _validate_transport(transport: object) -> None:
    if (
        callable(transport)
        or callable(getattr(transport, "fetch", None))
        or callable(getattr(transport, "get", None))
    ):
        return
    raise TypeError("transport must be callable or provide fetch()/get()")


def _validate_bounds(max_bytes: object, timeout: object) -> None:
    if isinstance(max_bytes, bool) or not isinstance(max_bytes, int) or max_bytes < 1:
        raise ValueError("max_bytes must be a positive integer")
    if (
        isinstance(timeout, bool)
        or not isinstance(timeout, (int, float))
        or not math.isfinite(float(timeout))
        or timeout <= 0
    ):
        raise ValueError("timeout must be a positive number")


def _call_transport(transport: object, url: str, *, max_bytes: int, timeout: float) -> object:
    fetch = getattr(transport, "fetch", None)
    if callable(fetch):
        return cast(Callable[..., object], fetch)(url, max_bytes=max_bytes, timeout=timeout)
    get = getattr(transport, "get", None)
    if callable(get):
        return cast(Callable[..., object], get)(url, max_bytes=max_bytes, timeout=timeout)
    if callable(transport):
        return cast(Callable[..., object], transport)(url, max_bytes=max_bytes, timeout=timeout)
    raise TypeError("transport must be callable or provide fetch()/get()")


def _fetch(
    ctx: _CrawlContext,
    url: str,
    *,
    expected_domain: str | None = None,
) -> HttpResponse | None:
    if ctx.requests >= ctx.max_requests:
        return None
    try:
        valid = validate_source_url(url)
    except ValueError:
        return None
    parsed = urlsplit(valid)
    if parsed.scheme.lower() != "https":
        return None
    if expected_domain is not None:
        host = parsed.hostname
        if host is None or not _host_matches_domain(host, expected_domain):
            return None
    ctx.requests += 1
    try:
        raw = _call_transport(
            ctx.transport,
            valid,
            max_bytes=ctx.max_bytes,
            timeout=ctx.timeout,
        )
        response = _coerce_response(raw, ctx.max_bytes)
    except Exception:
        return None
    if response is None:
        return None
    final_url = valid
    if response.url:
        try:
            candidate_final = validate_source_url(response.url)
        except ValueError:
            return None
        if urlsplit(candidate_final).scheme.lower() != "https":
            return None
        if expected_domain is not None:
            host = urlsplit(candidate_final).hostname
            if host is None or not _host_matches_domain(host, expected_domain):
                return None
        final_url = candidate_final
    return HttpResponse(
        url=final_url,
        status_code=response.status_code,
        text=response.text,
        content_type=response.content_type,
    )


class UrllibTransport:
    """Minimal stdlib transport used only when explicitly wired for live use.

    Honors ``timeout`` and reads at most ``max_bytes + 1`` bytes, validates
    redirect targets and is never used by the offline test suite.
    """

    def __init__(self, user_agent: str = _USER_AGENT) -> None:
        self._user_agent = user_agent

    def fetch(self, url: str, *, max_bytes: int, timeout: float) -> HttpResponse:
        valid = validate_source_url(url)

        class _SafeRedirect(urllib.request.HTTPRedirectHandler):
            def redirect_request(  # type: ignore[no-untyped-def]
                self, req, fp, code, msg, headers, newurl
            ):
                validate_source_url(newurl)
                return super().redirect_request(req, fp, code, msg, headers, newurl)

        opener = urllib.request.build_opener(_SafeRedirect)
        request = urllib.request.Request(valid, headers={"User-Agent": self._user_agent})
        try:
            with opener.open(request, timeout=timeout) as response:
                raw = response.read(max_bytes + 1)
                if len(raw) > max_bytes:
                    raw = raw[:max_bytes]
                final_url = response.geturl()
                status = getattr(response, "status", 200)
                content_type = response.headers.get("content-type", "")
                charset = response.headers.get_content_charset()
        except urllib.error.HTTPError as exc:
            return HttpResponse(url=url, status_code=int(exc.code), text="", content_type="")
        try:
            text = raw.decode(charset or "utf-8", "replace")
        except (LookupError, UnicodeError):
            text = raw.decode("utf-8", "replace")
        return HttpResponse(
            url=final_url,
            status_code=status if isinstance(status, int) else 200,
            text=text,
            content_type=content_type,
        )


def _registry_domains(topic: str) -> list[str]:
    topic_tokens = set(_tokenize(topic))
    if not topic_tokens:
        return []
    matched: list[str] = []
    for domain, aliases in OFFICIAL_DOMAIN_REGISTRY.items():
        for alias in aliases:
            alias_tokens = set(_tokenize(alias))
            if alias_tokens and alias_tokens <= topic_tokens:
                matched.append(domain)
                break
    return matched


def _wikipedia_url(params: Mapping[str, str]) -> str:
    return f"{WIKIPEDIA_API_URL}?{urlencode(params)}"


def _fetch_json(
    ctx: _CrawlContext,
    url: str,
    *,
    expected_domain: str,
) -> dict[str, object] | None:
    response = _fetch(ctx, url, expected_domain=expected_domain)
    if response is None:
        return None
    try:
        data = json.loads(response.text)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _extract_wikipedia_titles(data: Mapping[str, object]) -> list[str]:
    query = data.get("query")
    if not isinstance(query, Mapping):
        return []
    search = query.get("search")
    if not isinstance(search, list):
        return []
    titles: list[str] = []
    for item in search:
        if isinstance(item, Mapping):
            title = item.get("title")
            if isinstance(title, str) and title.strip() and title.strip() not in titles:
                titles.append(title.strip())
        if len(titles) >= _MAX_WIKIPEDIA_TITLES:
            break
    return titles


def _extract_wikipedia_extlinks(data: Mapping[str, object]) -> list[str]:
    query = data.get("query")
    if not isinstance(query, Mapping):
        return []
    pages = query.get("pages")
    if not isinstance(pages, Mapping):
        return []
    urls: list[str] = []
    seen: set[str] = set()
    ordered_pages = sorted(pages.items(), key=lambda item: str(item[0]))
    for _page_id, page in ordered_pages:
        if not isinstance(page, Mapping):
            continue
        extlinks = page.get("extlinks")
        if not isinstance(extlinks, list):
            continue
        for link in extlinks:
            if isinstance(link, Mapping):
                url = link.get("*", link.get("url"))
            elif isinstance(link, str):
                url = link
            else:
                continue
            if isinstance(url, str) and url.strip() and url.strip() not in seen:
                seen.add(url.strip())
                urls.append(url.strip())
    return urls


def _domain_overlap(domain: str, topic_tokens: set[str]) -> int:
    tokens: set[str] = set()
    for label in re.split(r"[.\-]", domain.lower()):
        tokens.update(_tokenize(label))
    return len(tokens & topic_tokens)


def _wikipedia_domains(
    ctx: _CrawlContext,
    topic: str,
    topic_tokens: set[str],
) -> list[str]:
    search_url = _wikipedia_url(
        {
            "action": "query",
            "list": "search",
            "srsearch": topic[:_MAX_TOPIC_CHARS],
            "srlimit": "5",
            "format": "json",
        }
    )
    search_data = _fetch_json(ctx, search_url, expected_domain="wikipedia.org")
    if search_data is None:
        return []
    titles = _extract_wikipedia_titles(search_data)
    if not titles:
        return []
    extlinks_url = _wikipedia_url(
        {
            "action": "query",
            "prop": "extlinks",
            "ellimit": "100",
            "titles": "|".join(titles),
            "format": "json",
        }
    )
    extlinks_data = _fetch_json(ctx, extlinks_url, expected_domain="wikipedia.org")
    if extlinks_data is None:
        return []
    counts: dict[str, int] = {}
    for raw_link in _extract_wikipedia_extlinks(extlinks_data):
        normalized = _normalize_url(raw_link, "https://en.wikipedia.org/")
        if normalized is None:
            continue
        parsed = urlsplit(normalized)
        host = parsed.hostname
        if host is None:
            continue
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            continue
        domain = _base_domain(host)
        if domain in _DENIED_DOMAINS or any(domain.endswith("." + item) for item in _DENIED_DOMAINS):
            continue
        counts[domain] = counts.get(domain, 0) + 1
    if not counts:
        return []
    ranked = sorted(
        counts,
        key=lambda item: (-_domain_overlap(item, topic_tokens), -counts[item], item),
    )
    overlapping = [item for item in ranked if _domain_overlap(item, topic_tokens) > 0]
    selected = overlapping[:_MAX_WIKIPEDIA_DOMAINS] if overlapping else ranked[:1]
    return selected


def _resolve_domains(ctx: _CrawlContext, topic: str) -> list[str]:
    topic_tokens = _tokenize(topic)
    if not topic_tokens:
        return []
    registry_domains = _registry_domains(topic)
    if registry_domains:
        return registry_domains[:_MAX_OFFICIAL_DOMAINS]
    wikipedia_domains = _wikipedia_domains(ctx, topic, set(topic_tokens))
    return wikipedia_domains[:_MAX_OFFICIAL_DOMAINS]


def resolve_official_domains(
    topic: str,
    *,
    transport: object,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[str]:
    """Resolve official base domains for ``topic``, deterministically ordered.

    The explicit registry is tried first; if it matches, no network/transport
    call is made.  Otherwise the Wikipedia search API finds candidate page
    titles and ``prop=extlinks`` supplies their external links, from which
    non-denied domains are ranked by topic-token overlap and link frequency.
    """
    cleaned = _clean_topic(topic)
    _validate_transport(transport)
    _validate_bounds(max_bytes, timeout)
    ctx = _CrawlContext(
        transport=transport,
        max_bytes=max_bytes,
        timeout=float(timeout),
    )
    return _resolve_domains(ctx, cleaned)


def _collect_sitemap_pages(
    ctx: _CrawlContext,
    domain: str,
    sitemap_urls: list[str],
) -> list[str]:
    pages: list[str] = []
    seen: set[str] = set()
    processed: set[str] = set()
    queue: list[tuple[str, int]] = [(url, 0) for url in sitemap_urls]
    attempts = 0
    while queue and attempts < _MAX_SITEMAPS_PER_DOMAIN:
        sitemap_url, sitemap_depth = queue.pop(0)
        if sitemap_url in processed or not _host_on_domain(sitemap_url, domain):
            continue
        processed.add(sitemap_url)
        attempts += 1
        response = _fetch(ctx, sitemap_url, expected_domain=domain)
        if response is None:
            continue
        parsed = parse_sitemap(response.text, response.url or sitemap_url)
        for loc in parsed.page_urls:
            if loc not in seen and _host_on_domain(loc, domain):
                seen.add(loc)
                pages.append(loc)
        if sitemap_depth < _MAX_SITEMAP_DEPTH:
            for child in parsed.child_sitemaps:
                if child not in processed and _host_on_domain(child, domain):
                    queue.append((child, sitemap_depth + 1))
    return pages


def discover_source_urls(
    topic: str,
    *,
    transport: object,
    max_candidates: int = MAX_CANDIDATES,
    max_depth: int = MAX_DEPTH,
    max_follow_links: int = DEFAULT_MAX_FOLLOW_LINKS,
    max_bytes: int = DEFAULT_MAX_BYTES,
    timeout: float = DEFAULT_TIMEOUT,
) -> list[str]:
    """Discover up to ``max_candidates`` official https URLs for ``topic``.

    The crawl is bounded and deterministic: resolve domains, read
    ``robots.txt`` sitemaps and the homepage, score same-domain links by topic
    tokens/anchor text, follow the most relevant links for at most two levels,
    and return the highest-scoring https URLs sorted by
    ``(-score, depth, url)``.  Private/unsafe URLs are rejected before any
    fetch or return.  A topic with no matching official domain or no
    topic-matching links yields ``[]``.
    """
    cleaned = _clean_topic(topic)
    _validate_transport(transport)
    _validate_bounds(max_bytes, timeout)
    if isinstance(max_candidates, bool) or not isinstance(max_candidates, int) or max_candidates < 1:
        raise ValueError("max_candidates must be a positive integer")
    if isinstance(max_depth, bool) or not isinstance(max_depth, int) or max_depth < 1:
        raise ValueError("max_depth must be a positive integer")
    if (
        isinstance(max_follow_links, bool)
        or not isinstance(max_follow_links, int)
        or max_follow_links < 1
    ):
        raise ValueError("max_follow_links must be a positive integer")
    candidate_limit = min(max_candidates, MAX_CANDIDATES)
    depth_limit = min(max_depth, MAX_DEPTH)
    follow_limit = min(max_follow_links, MAX_FOLLOW_LINKS)
    if not _topic_token_sequence(cleaned):
        return []

    ctx = _CrawlContext(
        transport=transport,
        max_bytes=max_bytes,
        timeout=float(timeout),
    )
    domains = _resolve_domains(ctx, cleaned)
    if not domains:
        return []

    pool: dict[str, _LinkState] = {}

    def add_link(url: str, anchor: str, depth: int, domain: str) -> None:
        normalized = _normalize_url(url, url)
        if normalized is None or not _host_on_domain(normalized, domain):
            return
        score = score_link(normalized, anchor, cleaned)
        existing = pool.get(normalized)
        if existing is None:
            pool[normalized] = _LinkState(
                url=normalized,
                depth=depth,
                score=score,
                anchor=anchor,
            )
            return
        if depth < existing.depth:
            existing.depth = depth
        if score > existing.score:
            existing.score = score
            existing.anchor = anchor

    for domain in domains:
        robots_url = f"https://{domain}/robots.txt"
        robots_response = _fetch(ctx, robots_url, expected_domain=domain)
        sitemap_urls: list[str] = []
        if robots_response is not None:
            sitemap_urls = parse_robots_sitemaps(
                robots_response.text,
                robots_response.url or robots_url,
            )
        for loc in _collect_sitemap_pages(ctx, domain, sitemap_urls):
            add_link(loc, "", 1, domain)

        for listing_url in OFFICIAL_LISTING_URLS.get(domain, ()):
            listing_response = _fetch(ctx, listing_url, expected_domain=domain)
            if listing_response is None:
                continue
            listing_base = listing_response.url or listing_url
            for link in extract_links(listing_response.text, listing_base):
                add_link(link.url, link.anchor, 1, domain)

        homepage_url = f"https://{domain}/"
        homepage_response = _fetch(ctx, homepage_url, expected_domain=domain)
        if homepage_response is not None:
            base = homepage_response.url or homepage_url
            for link in extract_links(homepage_response.text, base):
                add_link(link.url, link.anchor, 1, domain)

        for depth in range(1, depth_limit):
            followable = [
                state
                for state in pool.values()
                if state.depth == depth
                and not state.fetched
                and _host_on_domain(state.url, domain)
            ]
            followable.sort(
                key=lambda state: (
                    0 if _has_listing_cue(state.url, state.anchor) else 1,
                    -state.score,
                    0 if _has_nav_cue(state.url, state.anchor) else 1,
                    state.url,
                )
            )
            chosen = [
                state
                for state in followable
                if state.score > 0
                or _has_nav_cue(state.url, state.anchor)
                or _has_listing_cue(state.url, state.anchor)
            ][:follow_limit]
            for state in chosen:
                if state.fetched:
                    continue
                state.fetched = True
                response = _fetch(ctx, state.url, expected_domain=domain)
                if response is None:
                    continue
                base = response.url or state.url
                for link in extract_links(response.text, base):
                    add_link(link.url, link.anchor, depth + 1, domain)

    scored = [state for state in pool.values() if state.score > 0]
    scored.sort(key=lambda state: (-state.score, state.depth, state.url))
    results: list[str] = []
    for state in scored:
        if urlsplit(state.url).scheme.lower() != "https":
            continue
        if state.url in results:
            continue
        results.append(state.url)
        if len(results) >= candidate_limit:
            break
    return results


__all__ = [
    "DEFAULT_MAX_BYTES",
    "DEFAULT_MAX_FOLLOW_LINKS",
    "DEFAULT_TIMEOUT",
    "MAX_CANDIDATES",
    "MAX_DEPTH",
    "MAX_FOLLOW_LINKS",
    "OFFICIAL_DOMAIN_REGISTRY",
    "WIKIPEDIA_API_URL",
    "ExtractedLink",
    "HttpResponse",
    "HttpTransport",
    "SitemapParse",
    "UrllibTransport",
    "discover_source_urls",
    "extract_links",
    "parse_robots_sitemaps",
    "parse_sitemap",
    "resolve_official_domains",
    "score_link",
]
