"""Polite, read-only (GET-only) RSS/Atom feed fetcher with conditional caching."""

from __future__ import annotations

import calendar
import html
import logging
import re
import time
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Callable

import feedparser
import requests

from src.config import (
    LOOKBACK_DAYS,
    MAX_CANDIDATES,
    MAX_SNIPPET_CHARS,
    MIN_REQUEST_DELAY_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    FeedSource,
)
from src.state import DigestState, normalize_url

logger = logging.getLogger(__name__)

_WHITESPACE_RE = re.compile(r"\s+")


class _PlainTextExtractor(HTMLParser):
    """Strip HTML tags cleanly while skipping script/style blocks."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=False)
        self._chunks: list[str] = []
        self._skip_depth = 0

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag.lower() in {"script", "style"}:
            self._skip_depth += 1

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in {"script", "style"} and self._skip_depth > 0:
            self._skip_depth -= 1
        elif tag.lower() in {"p", "br", "li", "div", "h1", "h2", "h3", "h4"}:
            self._chunks.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(data)

    def handle_entityref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(html.unescape(f"&{name};"))

    def handle_charref(self, name: str) -> None:
        if self._skip_depth == 0:
            self._chunks.append(html.unescape(f"&#{name};"))

    def get_text(self) -> str:
        return "".join(self._chunks)


def clean_snippet(raw_html: str, max_chars: int = MAX_SNIPPET_CHARS) -> str:
    """Convert raw RSS summary HTML into plain text capped at max_chars."""
    if not raw_html:
        return ""

    extractor = _PlainTextExtractor()
    extractor.feed(raw_html)
    extractor.close()

    collapsed = _WHITESPACE_RE.sub(" ", html.unescape(extractor.get_text())).strip()
    if len(collapsed) <= max_chars:
        return collapsed
    if max_chars <= 3:
        return collapsed[:max_chars]
    return collapsed[: max_chars - 3].rstrip() + "..."


def _parse_entry_datetime(entry: object) -> datetime | None:
    """Extract a UTC-aware datetime from a feedparser entry."""
    for field_name in ("published_parsed", "updated_parsed", "created_parsed"):
        parsed_struct = getattr(entry, field_name, None)
        if parsed_struct is None and isinstance(entry, dict):
            parsed_struct = entry.get(field_name)
        if parsed_struct is not None:
            try:
                timestamp = calendar.timegm(parsed_struct)
                return datetime.fromtimestamp(timestamp, tz=timezone.utc)
            except (TypeError, ValueError, OverflowError):
                pass

    for str_field in ("published", "updated", "created"):
        raw_value = getattr(entry, str_field, None)
        if raw_value is None and isinstance(entry, dict):
            raw_value = entry.get(str_field)
        if not isinstance(raw_value, str) or not raw_value.strip():
            continue
        text = raw_value.strip()
        try:
            dt = parsedate_to_datetime(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except (TypeError, ValueError):
            pass
        try:
            iso_text = text.replace("Z", "+00:00")
            dt = datetime.fromisoformat(iso_text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.astimezone(timezone.utc)
        except ValueError:
            pass

    return None


@dataclass(frozen=True)
class ArticleCandidate:
    """Minimized article metadata passed to filtering and LLM curation."""

    title: str
    url: str
    normalized_url: str
    published_at: datetime
    snippet: str
    source_name: str
    category: str
    category_label: str


@dataclass
class FeedFetchResult:
    """Outcome of fetching a single feed."""

    feed: FeedSource
    status: str  # "ok" | "not_modified" | "rate_limited" | "error"
    status_code: int | None = None
    articles: list[ArticleCandidate] = field(default_factory=list)
    error: str | None = None


@dataclass
class FetchBatchResult:
    """Aggregated result across all configured feeds."""

    candidates: list[ArticleCandidate]
    feed_results: list[FeedFetchResult]
    total_recent_before_dedup: int
    total_unseen_before_cap: int


class PoliteFeedFetcher:
    """Strictly read-only (GET-only) RSS/Atom fetcher enforcing rate limits & caching."""

    def __init__(
        self,
        *,
        user_agent: str,
        request_delay_seconds: float = MIN_REQUEST_DELAY_SECONDS,
        timeout_seconds: int = REQUEST_TIMEOUT_SECONDS,
        max_snippet_chars: int = MAX_SNIPPET_CHARS,
        lookback_days: int = LOOKBACK_DAYS,
        session: requests.Session | None = None,
        clock_fn: Callable[[], float] = time.monotonic,
        sleep_fn: Callable[[float], None] = time.sleep,
        now_fn: Callable[[], datetime] | None = None,
    ) -> None:
        self.user_agent = user_agent
        self.request_delay_seconds = max(MIN_REQUEST_DELAY_SECONDS, request_delay_seconds)
        self.timeout_seconds = timeout_seconds
        self.max_snippet_chars = max_snippet_chars
        self.lookback_days = lookback_days
        self.session = session or requests.Session()
        self._clock_fn = clock_fn
        self._sleep_fn = sleep_fn
        self._now_fn = now_fn or (lambda: datetime.now(timezone.utc))
        self._last_request_at: float | None = None

    def _respect_rate_limit(self) -> None:
        """Enforce minimum inter-request delay before issuing an HTTP GET."""
        if self._last_request_at is None:
            return
        elapsed = self._clock_fn() - self._last_request_at
        remaining = self.request_delay_seconds - elapsed
        if remaining > 0:
            self._sleep_fn(remaining)

    def fetch_feed(self, feed: FeedSource, state: DigestState) -> FeedFetchResult:
        """Fetch a single feed via GET with conditional headers and safe parsing."""
        self._respect_rate_limit()

        headers: dict[str, str] = {
            "User-Agent": self.user_agent,
            "Accept": (
                "application/rss+xml, application/atom+xml, application/xml, "
                "text/xml;q=0.9, */*;q=0.8"
            ),
        }
        cache = state.get_feed_cache(feed.url)
        if cache.etag:
            headers["If-None-Match"] = cache.etag
        if cache.last_modified:
            headers["If-Modified-Since"] = cache.last_modified

        try:
            # Guardrail: strictly GET-only, fixed timeout, never scrape full HTML pages.
            response = self.session.get(
                feed.url,
                headers=headers,
                timeout=self.timeout_seconds,
                allow_redirects=True,
            )
        except requests.RequestException as exc:
            logger.warning("Network error fetching %s (%s): %s", feed.name, feed.url, exc)
            return FeedFetchResult(feed=feed, status="error", error=str(exc))
        finally:
            self._last_request_at = self._clock_fn()

        status_code = response.status_code

        if status_code == 304:
            logger.info("304 Not Modified: %s", feed.name)
            return FeedFetchResult(feed=feed, status="not_modified", status_code=304)

        if status_code in (429, 503):
            retry_after = response.headers.get("Retry-After", "unspecified")
            logger.warning(
                "Backing off and skipping %s for this run: HTTP %d (Retry-After: %s)",
                feed.name,
                status_code,
                retry_after,
            )
            return FeedFetchResult(
                feed=feed,
                status="rate_limited",
                status_code=status_code,
                error=f"HTTP {status_code}",
            )

        if status_code >= 400:
            logger.warning("Skipping %s (%s): HTTP %d", feed.name, feed.url, status_code)
            return FeedFetchResult(
                feed=feed,
                status="error",
                status_code=status_code,
                error=f"HTTP {status_code}",
            )

        state.update_feed_cache(
            feed.url,
            etag=response.headers.get("ETag"),
            last_modified=response.headers.get("Last-Modified"),
        )

        parsed = feedparser.parse(response.content)
        if getattr(parsed, "bozo", False) and not getattr(parsed, "entries", None):
            exc = getattr(parsed, "bozo_exception", "Malformed feed")
            logger.warning("Failed parsing feed %s: %s", feed.name, exc)
            return FeedFetchResult(
                feed=feed,
                status="error",
                status_code=status_code,
                error=str(exc),
            )

        now = self._now_fn()
        cutoff = now - timedelta(days=self.lookback_days)
        max_future = now + timedelta(days=1)

        articles: list[ArticleCandidate] = []
        for entry in getattr(parsed, "entries", []):
            raw_title = str(entry.get("title", "")).strip()
            title = _WHITESPACE_RE.sub(" ", html.unescape(raw_title)).strip()
            raw_link = str(entry.get("link", "")).strip()
            if not title or not (
                raw_link.startswith("https://") or raw_link.startswith("http://")
            ):
                continue

            published_at = _parse_entry_datetime(entry)
            if published_at is None:
                continue
            if published_at < cutoff or published_at > max_future:
                continue

            normalized = normalize_url(raw_link)
            if not normalized:
                continue

            raw_summary = str(
                entry.get("summary") or entry.get("description") or ""
            )
            snippet = clean_snippet(raw_summary, max_chars=self.max_snippet_chars)

            articles.append(
                ArticleCandidate(
                    title=title,
                    url=raw_link,
                    normalized_url=normalized,
                    published_at=published_at,
                    snippet=snippet,
                    source_name=feed.name,
                    category=feed.category,
                    category_label=feed.category_label,
                )
            )

        logger.info(
            "Fetched %s: %d recent articles within last %d days",
            feed.name,
            len(articles),
            self.lookback_days,
        )
        return FeedFetchResult(
            feed=feed,
            status="ok",
            status_code=status_code,
            articles=articles,
        )

    def fetch_all(
        self,
        feeds: list[FeedSource],
        state: DigestState,
        *,
        max_candidates: int = MAX_CANDIDATES,
    ) -> FetchBatchResult:
        """Fetch all feeds politely, deduplicate unseen entries, and cap candidates."""
        results: list[FeedFetchResult] = []
        raw_recent: list[ArticleCandidate] = []

        for feed in feeds:
            res = self.fetch_feed(feed, state)
            results.append(res)
            raw_recent.extend(res.articles)

        # Deduplicate across feeds and against previously sent URLs.
        seen_in_run: set[str] = set()
        unseen: list[ArticleCandidate] = []
        for article in sorted(raw_recent, key=lambda a: a.published_at, reverse=True):
            if article.normalized_url in seen_in_run:
                continue
            if state.is_sent(article.normalized_url):
                continue
            seen_in_run.add(article.normalized_url)
            unseen.append(article)

        capped = select_balanced_candidates(unseen, max_candidates=max_candidates)
        return FetchBatchResult(
            candidates=capped,
            feed_results=results,
            total_recent_before_dedup=len(raw_recent),
            total_unseen_before_cap=len(unseen),
        )


def select_balanced_candidates(
    candidates: list[ArticleCandidate],
    max_candidates: int = MAX_CANDIDATES,
) -> list[ArticleCandidate]:
    """Select up to max_candidates while preserving diversity across categories."""
    if len(candidates) <= max_candidates:
        return list(candidates)

    buckets: dict[str, list[ArticleCandidate]] = defaultdict(list)
    category_order: list[str] = []
    for item in sorted(candidates, key=lambda a: a.published_at, reverse=True):
        if item.category not in buckets:
            category_order.append(item.category)
        buckets[item.category].append(item)

    selected: list[ArticleCandidate] = []
    while len(selected) < max_candidates:
        progressed = False
        for category in category_order:
            bucket = buckets[category]
            if bucket:
                selected.append(bucket.pop(0))
                progressed = True
                if len(selected) >= max_candidates:
                    break
        if not progressed:
            break

    return sorted(selected, key=lambda a: a.published_at, reverse=True)
