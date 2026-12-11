"""URL normalization, deduplication, and atomic state.json persistence."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

TRACKING_QUERY_PARAMS = frozenset(
    {
        "fbclid",
        "gclid",
        "igshid",
        "mc_cid",
        "mc_eid",
        "mkt_tok",
        "ref",
        "ref_src",
        "source",
        "_hsenc",
        "_hsmi",
    }
)
MAX_SENT_URLS_HISTORY = 2000


def normalize_url(raw_url: str) -> str:
    """Return a canonical URL stripped of tracking parameters and fragments."""
    cleaned = raw_url.strip()
    if not cleaned:
        return ""

    parts = urlsplit(cleaned)
    scheme = parts.scheme.lower()
    netloc = parts.netloc.lower()

    if scheme == "http" and netloc.endswith(":80"):
        netloc = netloc[:-3]
    elif scheme == "https" and netloc.endswith(":443"):
        netloc = netloc[:-4]

    path = parts.path or "/"
    if len(path) > 1 and path.endswith("/"):
        path = path.rstrip("/")

    filtered_query = [
        (k, v)
        for k, v in parse_qsl(parts.query, keep_blank_values=True)
        if not (k.lower().startswith("utm_") or k.lower() in TRACKING_QUERY_PARAMS)
    ]
    query = urlencode(filtered_query, doseq=True)

    return urlunsplit((scheme, netloc, path, query, ""))


def url_digest(raw_url: str) -> str:
    """Return a deterministic SHA-256 hex digest of the normalized URL."""
    canonical = normalize_url(raw_url)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


@dataclass
class FeedCacheEntry:
    """Stored HTTP conditional caching headers for one feed."""

    etag: str | None = None
    last_modified: str | None = None

    def to_dict(self) -> dict[str, str]:
        data: dict[str, str] = {}
        if self.etag:
            data["etag"] = self.etag
        if self.last_modified:
            data["last_modified"] = self.last_modified
        return data


@dataclass
class DigestState:
    """Persisted deduplication and HTTP caching state."""

    sent_urls: list[str] = field(default_factory=list)
    feeds: dict[str, FeedCacheEntry] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self._sent_normalized: set[str] = {
            normalize_url(u) for u in self.sent_urls if normalize_url(u)
        }

    def is_sent(self, url: str) -> bool:
        """Return True if the normalized URL was previously sent."""
        normalized = normalize_url(url)
        return bool(normalized and normalized in self._sent_normalized)

    def mark_sent(self, urls: list[str]) -> list[str]:
        """Record newly sent normalized URLs and return the ones newly added."""
        added: list[str] = []
        for raw_url in urls:
            normalized = normalize_url(raw_url)
            if not normalized or normalized in self._sent_normalized:
                continue
            self._sent_normalized.add(normalized)
            self.sent_urls.append(normalized)
            added.append(normalized)

        if len(self.sent_urls) > MAX_SENT_URLS_HISTORY:
            trimmed = self.sent_urls[-MAX_SENT_URLS_HISTORY:]
            self.sent_urls = trimmed
            self._sent_normalized = set(trimmed)

        return added

    def get_feed_cache(self, feed_url: str) -> FeedCacheEntry:
        """Return stored ETag/Last-Modified metadata for a feed."""
        return self.feeds.get(feed_url, FeedCacheEntry())

    def update_feed_cache(
        self,
        feed_url: str,
        *,
        etag: str | None = None,
        last_modified: str | None = None,
    ) -> None:
        """Update stored conditional caching headers for a feed."""
        existing = self.feeds.get(feed_url, FeedCacheEntry())
        new_etag = etag.strip() if isinstance(etag, str) and etag.strip() else existing.etag
        new_last_mod = (
            last_modified.strip()
            if isinstance(last_modified, str) and last_modified.strip()
            else existing.last_modified
        )
        if new_etag or new_last_mod:
            self.feeds[feed_url] = FeedCacheEntry(
                etag=new_etag,
                last_modified=new_last_mod,
            )

    def to_dict(self) -> dict[str, object]:
        return {
            "sent_urls": list(self.sent_urls),
            "feeds": {
                url: entry.to_dict()
                for url, entry in self.feeds.items()
                if entry.etag or entry.last_modified
            },
        }


def load_state(state_path: Path) -> DigestState:
    """Load state.json from disk, returning empty state if missing."""
    if not state_path.exists():
        return DigestState()

    with state_path.open("r", encoding="utf-8") as handle:
        raw = json.load(handle)

    if not isinstance(raw, dict):
        raise ValueError(f"Invalid state file format in {state_path}")

    raw_sent = raw.get("sent_urls", [])
    if not isinstance(raw_sent, list):
        raise ValueError("state.json 'sent_urls' must be a list")

    sent_urls: list[str] = []
    seen: set[str] = set()
    for item in raw_sent:
        norm = normalize_url(str(item))
        if norm and norm not in seen:
            seen.add(norm)
            sent_urls.append(norm)

    raw_feeds = raw.get("feeds", {})
    if not isinstance(raw_feeds, dict):
        raise ValueError("state.json 'feeds' must be an object")

    feeds: dict[str, FeedCacheEntry] = {}
    for feed_url, meta in raw_feeds.items():
        if not isinstance(meta, dict):
            continue
        etag = meta.get("etag")
        last_modified = meta.get("last_modified")
        feeds[str(feed_url)] = FeedCacheEntry(
            etag=str(etag).strip() if etag else None,
            last_modified=str(last_modified).strip() if last_modified else None,
        )

    return DigestState(sent_urls=sent_urls, feeds=feeds)


def save_state(state: DigestState, state_path: Path) -> None:
    """Atomically persist state.json to disk."""
    state_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(state.to_dict(), indent=2, sort_keys=False) + "\n"

    fd, tmp_name = tempfile.mkstemp(
        prefix=".state-",
        suffix=".tmp",
        dir=str(state_path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as tmp_file:
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_name, state_path)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise
