"""Source evidence for Phase 7A research tasks.

The failed research run saved empty/wrong pages as sources, and the runner
manifest only carried bare URL strings. This module records what was actually
retrieved, validates that a URL is a public ``http(s)`` address, grades the
page honestly (``verified`` / ``blocked`` / ``empty`` / ``irrelevant``) and
persists the result as JSONL under the task directory.

It is intentionally stdlib-only and performs no network access. Evidence is a
guard on provenance, not a claim that the page's content is true.
"""

from __future__ import annotations

import hashlib
import ipaddress
import json
import os
import re
import threading
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import urlsplit

EVIDENCE_FILENAME = "evidence.jsonl"
VALID_STATUSES = frozenset(
    {"verified", "blocked", "empty", "irrelevant", "incomplete", "unavailable"}
)
VALID_CLASSIFICATIONS = frozenset(
    {"verified", "calculated", "estimated", "unverified", "outdated", "unavailable"}
)
EMPTY_SHA256 = hashlib.sha256(b"").hexdigest()
EXCERPT_MAX_CHARS = 20000

_SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
_TOKEN_RE = re.compile(r"[^\W_]+", re.UNICODE)
_WRITE_LOCK = threading.Lock()

_PRIVATE_HOST_SUFFIXES = (
    ".localhost",
    ".local",
    ".internal",
    ".lan",
    ".home.arpa",
)

# English + a few Bengali function words. Generic research/report words are
# excluded so a topic like "research report on Germany" is judged on "germany".
_STOPWORDS = frozenset(
    {
        "a",
        "about",
        "after",
        "all",
        "also",
        "an",
        "and",
        "any",
        "are",
        "article",
        "as",
        "at",
        "be",
        "been",
        "before",
        "being",
        "between",
        "both",
        "but",
        "by",
        "can",
        "could",
        "did",
        "do",
        "document",
        "does",
        "for",
        "from",
        "guide",
        "had",
        "has",
        "have",
        "how",
        "if",
        "in",
        "info",
        "information",
        "into",
        "is",
        "it",
        "its",
        "latest",
        "may",
        "more",
        "news",
        "not",
        "of",
        "on",
        "online",
        "or",
        "our",
        "overview",
        "page",
        "please",
        "report",
        "research",
        "should",
        "site",
        "source",
        "sources",
        "study",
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
        "to",
        "was",
        "we",
        "web",
        "website",
        "were",
        "what",
        "when",
        "where",
        "which",
        "who",
        "why",
        "will",
        "with",
        "would",
        "you",
        "your",
        "এবং",
        "এর",
        "এই",
        "একটি",
        "করে",
        "জন্য",
        "থেকে",
        "সাথে",
        "সেই",
        "হয়",
    }
)

_BLOCKED_TITLE_MARKERS = (
    "access denied",
    "401 unauthorized",
    "403 forbidden",
    "are you a robot",
    "attention required",
    "captcha",
    "checking your browser",
    "just a moment",
    "log in",
    "login",
    "page blocked",
    "request blocked",
    "security check",
    "sign in",
    "unauthorized",
    "verify you are human",
)

_INCOMPLETE_TEXT_MARKERS = (
    "content could not be loaded",
    "content is unavailable",
    "enable javascript to view",
    "error loading page",
    "javascript is required to view",
    "page content not available",
    "unable to extract page content",
)

_CHALLENGE_TEXT_MARKERS = (
    "automated queries",
    "challenge-platform",
    "complete the security check",
    "enable cookies to continue",
    "performing security verification",
    "temporarily blocked",
)

_BLOCKED_TEXT_MARKERS = (
    "401 unauthorized",
    "403 forbidden",
    "access denied",
    "are you a robot",
    "authentication required",
    "captcha",
    "checking your browser",
    "enable javascript and cookies",
    "just a moment",
    "log in to continue",
    "log in to view",
    "login required",
    "please log in",
    "please sign in",
    "request blocked",
    "sign in to continue",
    "sign in to view",
    "unusual traffic",
    "verify you are human",
    "you must be logged in",
)


def _reject_non_public_ip(ip: ipaddress.IPv4Address | ipaddress.IPv6Address) -> None:
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        ip = ip.ipv4_mapped
    if (
        ip.is_private
        or ip.is_loopback
        or ip.is_link_local
        or ip.is_reserved
        or ip.is_multicast
        or ip.is_unspecified
    ):
        raise ValueError(
            "source URL must not target a private, loopback, link-local or reserved address"
        )


def validate_source_url(url: str) -> str:
    """Return the cleaned URL if it is a public absolute http(s) URL.

    Rejects relative URLs, non-http(s) schemes (``file:``, ``data:``,
    ``javascript:``), credentials, localhost, private/link-local IP literals
    and single-label/private-suffix hostnames. Raises ``ValueError`` otherwise.
    """
    if not isinstance(url, str):
        raise ValueError("source URL must be a string")
    candidate = url.strip()
    if not candidate:
        raise ValueError("source URL is empty")
    if any(ch.isspace() or ord(ch) < 0x20 or ord(ch) == 0x7F for ch in candidate):
        raise ValueError("source URL contains whitespace or control characters")
    if "\\" in candidate:
        raise ValueError("source URL contains a backslash")

    parsed = urlsplit(candidate)
    if parsed.scheme.lower() not in ("http", "https"):
        raise ValueError("source URL must be an absolute http(s) URL")
    if not parsed.netloc:
        raise ValueError("source URL must include a host")
    if parsed.username is not None or parsed.password is not None or "@" in parsed.netloc:
        raise ValueError("source URL must not contain credentials")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ValueError("source URL has an invalid port") from exc
    if port == 0:
        raise ValueError("source URL port must be between 1 and 65535")

    host = parsed.hostname
    if host is None or not host:
        raise ValueError("source URL must include a host")
    if "%" in host:
        raise ValueError("source URL must not include an IPv6 zone identifier")
    host = host.rstrip(".").lower()
    if not host:
        raise ValueError("source URL host is empty")
    if host == "localhost" or host == "localhost.localdomain":
        raise ValueError("source URL must not target localhost")
    if any(host.endswith(suffix) for suffix in _PRIVATE_HOST_SUFFIXES):
        raise ValueError("source URL must not target a private hostname")

    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        ip = None
    if ip is not None:
        _reject_non_public_ip(ip)
    else:
        try:
            ascii_host = host.encode("idna").decode("ascii").lower()
        except UnicodeError as exc:
            raise ValueError("source URL host is not valid IDNA") from exc
        labels = ascii_host.split(".")
        if "." not in ascii_host:
            raise ValueError("source URL host must be a public hostname")
        if len(ascii_host) > 253 or any(
            not label
            or len(label) > 63
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?", label)
            for label in labels
        ):
            raise ValueError("source URL host is not a valid public hostname")
        if all(re.fullmatch(r"[0-9]+|0[xX][0-9a-fA-F]+|0[0-7]+", label) for label in labels):
            raise ValueError("source URL host must be a public hostname")
        if labels[-1].isdigit():
            raise ValueError("source URL host must be a public hostname")
    return candidate


def _normalize_token(token: str) -> str:
    lowered = token.lower()
    if len(lowered) > 2 and lowered.endswith("'s"):
        lowered = lowered[:-2]
    if len(lowered) > 4 and lowered.endswith("s") and not lowered.endswith("ss"):
        lowered = lowered[:-1]
    return lowered


def _subject_tokens(text: str) -> set[str]:
    tokens: set[str] = set()
    for raw in _TOKEN_RE.findall(text):
        token = _normalize_token(raw)
        if len(token) >= 2 and token not in _STOPWORDS:
            tokens.add(token)
    return tokens


def _looks_blocked(title: str, text: str) -> bool:
    title_lower = " ".join(title.lower().split())
    head_lower = " ".join(text[:3000].casefold().split())
    if any(marker in title_lower for marker in _BLOCKED_TITLE_MARKERS):
        return True
    if any(marker in head_lower for marker in _BLOCKED_TEXT_MARKERS):
        return True
    if any(marker in head_lower for marker in _CHALLENGE_TEXT_MARKERS):
        return True
    stripped = text.strip()
    if len(stripped) <= 3000 and any(
        marker in head_lower for marker in ("log in", "sign in", "login")
    ):
        return True
    return False


def _looks_incomplete(text: str) -> bool:
    normalized = " ".join(text[:3000].casefold().split())
    return any(marker in normalized for marker in _INCOMPLETE_TEXT_MARKERS)


def _excerpt(text: str, topic: str = "") -> str:
    """Return a bounded, relevance-windowed excerpt.

    A plain prefix of a university page is mostly navigation. Pick windows
    around the topic words and common programme-fact words so the synthesizer
    sees tuition, deadline, language and duration sections instead of the menu.
    """
    collapsed = " ".join(text.split())
    if len(collapsed) <= EXCERPT_MAX_CHARS:
        return collapsed
    lowered = collapsed.casefold()
    keywords = set(_subject_tokens(topic))
    keywords.update(
        {
            "tuition",
            "fee",
            "fees",
            "deadline",
            "application",
            "language",
            "english",
            "semester",
            "duration",
            "admission",
            "requirement",
        }
    )
    windows: list[tuple[int, int]] = []
    for keyword in sorted(keywords, key=len, reverse=True):
        start = 0
        found = 0
        while found < 3:
            index = lowered.find(keyword.casefold(), start)
            if index < 0:
                break
            begin = max(0, index - 260)
            end = min(len(collapsed), index + 620)
            if not any(
                begin < existing_end and end > existing_start
                for existing_start, existing_end in windows
            ):
                windows.append((begin, end))
            start = index + len(keyword)
            found += 1
    if not windows:
        return collapsed[:EXCERPT_MAX_CHARS].rstrip() + "..."
    windows.sort()
    merged: list[tuple[int, int]] = []
    for begin, end in windows:
        if merged and begin <= merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((begin, end))
    parts: list[str] = []
    used = 0
    for begin, end in merged:
        chunk = collapsed[begin:end].strip()
        if not chunk:
            continue
        if used + len(chunk) > EXCERPT_MAX_CHARS:
            chunk = chunk[: max(0, EXCERPT_MAX_CHARS - used)].rstrip()
        if chunk:
            parts.append(chunk)
            used += len(chunk)
        if used >= EXCERPT_MAX_CHARS:
            break
    return " … ".join(parts).rstrip()


def _utc_now_iso() -> str:
    return datetime.now(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")


@dataclass(frozen=True)
class SourceEvidence:
    """Provenance record for one retrieved (or rejected) source page."""

    url: str
    title: str
    accessed_at: str
    status: str
    content_sha256: str
    excerpt: str
    claims: tuple[str, ...]
    publisher: str = ""
    classification: str = "unverified"
    retrieval_status: str | None = None
    excerpt_sha256: str | None = None
    requested_url: str | None = None

    def __post_init__(self) -> None:
        validate_source_url(self.url)
        if self.requested_url is not None:
            validate_source_url(self.requested_url)
        if self.status not in VALID_STATUSES:
            raise ValueError(f"invalid source status: {self.status!r}")
        if self.classification not in VALID_CLASSIFICATIONS:
            raise ValueError(f"invalid evidence classification: {self.classification!r}")
        if self.retrieval_status is not None and self.retrieval_status != self.status:
            raise ValueError("retrieval_status must match status")
        object.__setattr__(self, "retrieval_status", self.status)
        for field_name, value in (
            ("title", self.title),
            ("accessed_at", self.accessed_at),
            ("content_sha256", self.content_sha256),
            ("excerpt", self.excerpt),
            ("publisher", self.publisher),
        ):
            if not isinstance(value, str):
                raise ValueError(f"{field_name} must be a string")
        if not self.accessed_at.strip():
            raise ValueError("accessed_at must not be empty")
        try:
            datetime.fromisoformat(self.accessed_at.replace("Z", "+00:00"))
        except ValueError as exc:
            raise ValueError("accessed_at must be an ISO-8601 timestamp") from exc
        if not _SHA256_RE.match(self.content_sha256):
            raise ValueError("content_sha256 must be a 64-character hex digest")
        excerpt_digest = hashlib.sha256(self.excerpt.encode("utf-8")).hexdigest()
        if self.excerpt_sha256 is None:
            object.__setattr__(self, "excerpt_sha256", excerpt_digest)
        elif not _SHA256_RE.match(self.excerpt_sha256):
            raise ValueError("excerpt_sha256 must be a 64-character hex digest")
        elif self.excerpt_sha256.lower() != excerpt_digest:
            raise ValueError("excerpt_sha256 does not match excerpt")
        claims = self.claims
        if isinstance(claims, str) or not isinstance(claims, (tuple, list)):
            raise ValueError("claims must be a tuple of strings")
        cleaned_claims: list[str] = []
        for claim in claims:
            if not isinstance(claim, str):
                raise ValueError("claims must be a tuple of strings")
            cleaned_claims.append(claim)
        object.__setattr__(self, "claims", tuple(cleaned_claims))


def assess_source(
    url: str,
    title: str,
    text: str,
    topic: str,
    status_hint: str | None = None,
    publisher: str = "",
    classification: str | None = None,
    requested_url: str | None = None,
) -> SourceEvidence:
    """Grade one retrieved page and return its evidence record.

    ``status_hint`` may be ``blocked``, ``empty`` or ``irrelevant`` from the
    fetcher; ``verified`` is only ever a hint and still requires non-empty text
    and at least one subject-token overlap with ``topic``.
    """
    valid_url = validate_source_url(url)
    requested = validate_source_url(requested_url) if requested_url is not None else valid_url
    if status_hint is not None and status_hint not in VALID_STATUSES:
        raise ValueError(f"invalid status_hint: {status_hint!r}")

    title_text = title if isinstance(title, str) else ""
    body_text = text if isinstance(text, str) else ""
    topic_text = topic if isinstance(topic, str) else ""
    digest = hashlib.sha256(body_text.encode("utf-8")).hexdigest()
    collapsed = " ".join(body_text.split())

    if status_hint == "blocked":
        status = "blocked"
    elif status_hint == "unavailable":
        status = "unavailable"
    elif status_hint == "incomplete":
        status = "incomplete"
    elif status_hint == "empty":
        status = "empty"
    elif status_hint == "irrelevant":
        status = "irrelevant"
    elif _looks_blocked(title_text, body_text):
        status = "blocked"
    elif not collapsed:
        status = "empty"
    elif _looks_incomplete(body_text):
        status = "incomplete"
    else:
        topic_tokens = _subject_tokens(topic_text)
        page_tokens = _subject_tokens(f"{title_text}\n{body_text}")
        if topic_tokens and (topic_tokens & page_tokens):
            status = "verified"
        else:
            status = "irrelevant"

    if classification is None:
        classification = (
            "unavailable"
            if status in {"blocked", "empty", "incomplete", "unavailable"}
            else "unverified"
        )
    return SourceEvidence(
        url=valid_url,
        title=" ".join(title_text.split()),
        accessed_at=_utc_now_iso(),
        status=status,
        content_sha256=digest,
        excerpt=_excerpt(body_text, topic_text),
        claims=(),
        publisher=" ".join(publisher.split()),
        classification=classification,
        requested_url=requested,
    )


def _evidence_path(task_dir: str | os.PathLike[str], *, create: bool) -> Path:
    root = Path(task_dir).resolve()
    if create:
        root.mkdir(parents=True, exist_ok=True)
    target = root / EVIDENCE_FILENAME
    if target.is_symlink():
        raise ValueError("evidence file must not be a symlink")
    resolved = target.resolve()
    if not resolved.is_relative_to(root) or resolved.parent != root:
        raise ValueError("evidence path escapes the task directory")
    if resolved.name != EVIDENCE_FILENAME:
        raise ValueError("evidence path has an unexpected name")
    return resolved


def _evidence_to_dict(evidence: SourceEvidence) -> dict[str, object]:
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


def _evidence_from_dict(data: dict[str, object]) -> SourceEvidence:
    url = data.get("url")
    title = data.get("title", "")
    accessed_at = data.get("accessed_at")
    status = data.get("status")
    content_sha256 = data.get("content_sha256")
    excerpt = data.get("excerpt", "")
    claims = data.get("claims", [])
    publisher = data.get("publisher", "")
    classification = data.get("classification", "unverified")
    retrieval_status = data.get("retrieval_status", status)
    excerpt_sha256 = data.get("excerpt_sha256")
    requested_url = data.get("requested_url")
    publisher = data.get("publisher", "")
    classification = data.get("classification", "unverified")
    retrieval_status = data.get("retrieval_status", status)
    excerpt_sha256 = data.get("excerpt_sha256")
    requested_url = data.get("requested_url")
    if not isinstance(url, str):
        raise ValueError("evidence url must be a string")
    if not isinstance(title, str):
        raise ValueError("evidence title must be a string")
    if not isinstance(accessed_at, str):
        raise ValueError("evidence accessed_at must be a string")
    if not isinstance(status, str):
        raise ValueError("evidence status must be a string")
    if not isinstance(content_sha256, str):
        raise ValueError("evidence content_sha256 must be a string")
    if not isinstance(excerpt, str):
        raise ValueError("evidence excerpt must be a string")
    if not isinstance(publisher, str) or not isinstance(classification, str):
        raise ValueError("evidence publisher and classification must be strings")
    if not isinstance(retrieval_status, str):
        raise ValueError("evidence retrieval_status must be a string")
    if excerpt_sha256 is not None and not isinstance(excerpt_sha256, str):
        raise ValueError("evidence excerpt_sha256 must be a string")
    if requested_url is not None and not isinstance(requested_url, str):
        raise ValueError("evidence requested_url must be a string")
    if not isinstance(claims, (list, tuple)) or not all(isinstance(item, str) for item in claims):
        raise ValueError("evidence claims must be a list of strings")
    return SourceEvidence(
        url=url,
        title=title,
        accessed_at=accessed_at,
        status=status,
        content_sha256=content_sha256,
        excerpt=excerpt,
        claims=tuple(claims),
        publisher=publisher,
        classification=classification,
        retrieval_status=retrieval_status,
        excerpt_sha256=excerpt_sha256,
        requested_url=requested_url,
    )


def append_evidence_jsonl(
    task_dir: str | os.PathLike[str],
    evidence: SourceEvidence,
) -> Path:
    """Append one evidence record to ``<task_dir>/evidence.jsonl``.

    The target path is confined to ``task_dir`` and is never followed through a
    symlink. Returns the resolved JSONL path.
    """
    if not isinstance(evidence, SourceEvidence):
        raise TypeError("evidence must be a SourceEvidence")
    path = _evidence_path(task_dir, create=True)
    if path.is_dir():
        raise ValueError("evidence path is a directory")
    line = json.dumps(_evidence_to_dict(evidence), ensure_ascii=False, separators=(",", ":"))
    payload = (line + "\n").encode("utf-8")
    with _WRITE_LOCK:
        if path.is_symlink():
            raise ValueError("evidence file must not be a symlink")
        flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
        if hasattr(os, "O_NOFOLLOW"):
            flags |= os.O_NOFOLLOW
        fd = os.open(path, flags, 0o600)
        try:
            view = memoryview(payload)
            while view:
                written = os.write(fd, view)
                if written <= 0:
                    raise OSError("failed to write evidence record")
                view = view[written:]
            os.fsync(fd)
        finally:
            os.close(fd)
    return path


def _is_usable_verified(evidence: SourceEvidence) -> bool:
    return (
        evidence.status == "verified"
        and bool(evidence.excerpt.strip())
        and evidence.content_sha256.lower() != EMPTY_SHA256
    )


def load_verified_sources(task_dir: str | os.PathLike[str]) -> list[SourceEvidence]:
    """Return verified evidence records persisted under ``task_dir``.

    Missing files return an empty list. Malformed lines and non-verified or
    unusable records are skipped so a failed or partial page can never become a
    cited source.
    """
    path = _evidence_path(task_dir, create=False)
    if not path.exists():
        return []
    if not path.is_file():
        raise ValueError("evidence path must be a regular file")
    verified: list[SourceEvidence] = []
    seen: set[tuple[str, str]] = set()
    with path.open("r", encoding="utf-8") as handle:
        for raw_line in handle:
            line = raw_line.strip()
            if not line:
                continue
            try:
                data = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(data, dict):
                continue
            if data.get("status") != "verified":
                continue
            try:
                evidence = _evidence_from_dict(data)
            except (TypeError, ValueError):
                continue
            if not _is_usable_verified(evidence):
                continue
            key = (evidence.url, evidence.content_sha256)
            if key in seen:
                continue
            seen.add(key)
            verified.append(evidence)
    return verified


def render_source_list(
    evidence: Iterable[SourceEvidence],
    require_verified: bool = True,
) -> str:
    """Render a source list with full absolute URLs and access dates.

    When ``require_verified`` is true (the default), only verified records are
    included. With false, rejected pages are shown with their honest status so
    the gap is visible instead of silently citing them.
    """
    lines: list[str] = []
    for item in evidence:
        if not isinstance(item, SourceEvidence):
            raise TypeError("render_source_list expects SourceEvidence entries")
        if require_verified and item.status != "verified":
            continue
        if item.status == "verified" and not _is_usable_verified(item):
            continue
        url = validate_source_url(item.url)
        title = " ".join(item.title.split()) or url
        accessed = item.accessed_at.strip()
        date = accessed[:10] if len(accessed) >= 10 else accessed
        publisher = f" — {item.publisher}" if item.publisher else ""
        suffix = "" if item.status == "verified" else f" [{item.status} - not used as a source]"
        lines.append(f"- {title}{publisher} — {url} (accessed {date}){suffix}")
    return "\n".join(lines)
