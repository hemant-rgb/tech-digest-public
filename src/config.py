"""Configuration, guardrail constants, and feed config loader."""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from pathlib import Path

from dotenv import load_dotenv

DEFAULT_USER_AGENT = (
    "PersonalTechDigestBot/1.0 (+https://github.com/your-username/tech-digest)"
)
MIN_REQUEST_DELAY_SECONDS = 1.5
REQUEST_TIMEOUT_SECONDS = 10
MAX_SNIPPET_CHARS = 400
LOOKBACK_DAYS = 4
MAX_CANDIDATES = 50
MAX_PICKS = 3
MAX_TELEGRAM_CHARS = 3500
GEMINI_MODEL = "gemini-3.5-flash-lite"

ROOT_DIR = Path(__file__).resolve().parent.parent
DEFAULT_FEEDS_PATH = ROOT_DIR / "feeds.json"
DEFAULT_STATE_PATH = ROOT_DIR / "state.json"


@dataclass(frozen=True)
class FeedSource:
    """Single curated RSS/Atom feed definition."""

    name: str
    url: str
    category: str
    category_label: str


@dataclass(frozen=True)
class Settings:
    """Runtime settings enforcing mandatory safety and politeness bounds."""

    gemini_api_key: str | None
    telegram_bot_token: str | None
    telegram_chat_id: str | None
    user_agent: str
    request_delay_seconds: float = MIN_REQUEST_DELAY_SECONDS
    request_timeout_seconds: int = REQUEST_TIMEOUT_SECONDS
    max_snippet_chars: int = MAX_SNIPPET_CHARS
    lookback_days: int = LOOKBACK_DAYS
    max_candidates: int = MAX_CANDIDATES
    max_picks: int = MAX_PICKS
    max_telegram_chars: int = MAX_TELEGRAM_CHARS
    gemini_model: str = GEMINI_MODEL


def load_settings(env_path: Path | None = None) -> Settings:
    """Load environment variables from .env (if present) and enforce guardrails."""
    if env_path is not None:
        load_dotenv(dotenv_path=env_path, override=False)
    else:
        load_dotenv(dotenv_path=ROOT_DIR / ".env", override=False)

    user_agent = os.getenv("DIGEST_USER_AGENT", "").strip() or DEFAULT_USER_AGENT

    raw_delay = os.getenv("DIGEST_REQUEST_DELAY", "").strip()
    try:
        delay = float(raw_delay) if raw_delay else MIN_REQUEST_DELAY_SECONDS
    except ValueError:
        delay = MIN_REQUEST_DELAY_SECONDS
    # Never allow lowering below the mandatory 1.5s politeness floor.
    enforced_delay = max(MIN_REQUEST_DELAY_SECONDS, delay)

    return Settings(
        gemini_api_key=os.getenv("GEMINI_API_KEY", "").strip() or None,
        telegram_bot_token=os.getenv("TELEGRAM_BOT_TOKEN", "").strip() or None,
        telegram_chat_id=os.getenv("TELEGRAM_CHAT_ID", "").strip() or None,
        user_agent=user_agent,
        request_delay_seconds=enforced_delay,
        gemini_model=os.getenv("GEMINI_MODEL", "").strip() or GEMINI_MODEL,
    )


def load_feeds(feeds_path: Path = DEFAULT_FEEDS_PATH) -> list[FeedSource]:
    """Load and validate categorized RSS/Atom feeds from feeds.json."""
    if not feeds_path.exists():
        raise FileNotFoundError(f"Feeds configuration not found: {feeds_path}")

    with feeds_path.open("r", encoding="utf-8") as handle:
        payload = json.load(handle)

    categories = payload.get("categories")
    if not isinstance(categories, dict):
        raise ValueError("feeds.json must contain a top-level 'categories' object")

    sources: list[FeedSource] = []
    seen_urls: set[str] = set()

    for category_key, category_data in categories.items():
        if not isinstance(category_data, dict):
            raise ValueError(f"Category '{category_key}' must be an object")
        category_label = str(category_data.get("label") or category_key).strip()
        feeds = category_data.get("feeds", [])
        if not isinstance(feeds, list):
            raise ValueError(f"Category '{category_key}.feeds' must be a list")

        for item in feeds:
            name = str(item.get("name", "")).strip()
            url = str(item.get("url", "")).strip()
            if not name or not url:
                raise ValueError(f"Feed in '{category_key}' is missing 'name' or 'url'")
            if not (url.startswith("https://") or url.startswith("http://")):
                raise ValueError(f"Feed URL must use http(s): {url}")
            if url in seen_urls:
                continue
            seen_urls.add(url)
            sources.append(
                FeedSource(
                    name=name,
                    url=url,
                    category=category_key,
                    category_label=category_label,
                )
            )

    if not sources:
        raise ValueError("feeds.json contains no feeds")
    return sources
