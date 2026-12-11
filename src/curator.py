"""Gemini 2.5 Flash article curation and safe Telegram HTML formatting."""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone

from google import genai
from google.genai import types
from pydantic import BaseModel, Field

from src.config import GEMINI_MODEL, MAX_CANDIDATES, MAX_PICKS, MAX_TELEGRAM_CHARS
from src.fetcher import ArticleCandidate


class CurationError(RuntimeError):
    """Raised when LLM curation fails or produces unusable output."""


class _CuratedPickSchema(BaseModel):
    candidate_id: int = Field(..., description="1-based ID of the chosen article")
    headline: str = Field(..., description="Clean, crisp headline for the article")
    summary: str = Field(
        ...,
        description=(
            "2-3 crisp sentences explaining the problem, technical approach, "
            "and engineering takeaway"
        ),
    )


class _DigestSelectionSchema(BaseModel):
    picks: list[_CuratedPickSchema] = Field(..., min_length=1, max_length=MAX_PICKS)


@dataclass(frozen=True)
class SelectedArticle:
    """A curated Top-N pick paired with its verified candidate metadata."""

    candidate: ArticleCandidate
    headline: str
    summary: str


@dataclass(frozen=True)
class CurationResult:
    """Formatted Telegram HTML digest and the selected articles."""

    picks: list[SelectedArticle]
    telegram_html: str
    used_fallback: bool = False


_SYSTEM_INSTRUCTION = """You are a senior staff software & AI systems engineer curating a concise technical digest.
From the provided list of recent engineering blog posts, AI research updates, and community discussions, select the TOP 3 highest-signal items (or fewer if fewer than 3 candidates exist).

Selection criteria:
- Prioritize deep technical postmortems, production architecture lessons, systems performance breakthroughs, distributed systems design, compiler/kernel/database internals, and substantive AI research or open-weights releases.
- Reject generic PR announcements, marketing fluff, superficial product launches without technical depth, funding news, and listicles.
- Prefer diversity across sources when quality is comparable.

For each pick:
- Return its exact 1-based candidate_id from the input list.
- Provide a clean, accurate headline (no clickbait, no emojis).
- Write a crisp 2-3 sentence summary covering: (1) the core problem or context, (2) the technical approach/architecture, and (3) the key engineering takeaway. Keep each summary concise (around 220-340 characters) so all 3 picks easily fit inside Telegram's message limits."""


_WHITESPACE_RE = re.compile(r"\s+")


def _clean_text(value: str) -> str:
    return _WHITESPACE_RE.sub(" ", value).strip()


def _truncate_text(text: str, max_len: int) -> str:
    if len(text) <= max_len:
        return text
    if max_len <= 3:
        return text[:max_len]
    cut = text[: max_len - 3].rstrip()
    if " " in cut and len(cut) > 40:
        cut = cut.rsplit(" ", 1)[0]
    return cut + "..."


def _render_html(
    picks: list[SelectedArticle],
    *,
    date_label: str,
    notice: str | None = None,
) -> str:
    lines: list[str] = [
        f"<b>Engineering &amp; AI Digest</b> · <i>{html.escape(date_label, quote=False)}</i>"
    ]
    if notice:
        lines.append(f"<i>{html.escape(notice, quote=False)}</i>")

    for idx, pick in enumerate(picks, start=1):
        escaped_url = html.escape(pick.candidate.url, quote=True)
        escaped_headline = html.escape(pick.headline, quote=False)
        escaped_source = html.escape(pick.candidate.source_name, quote=False)
        escaped_category = html.escape(pick.candidate.category_label, quote=False)
        escaped_summary = html.escape(pick.summary, quote=False)

        block = (
            f"\n<b>{idx}.</b> <a href=\"{escaped_url}\"><b>{escaped_headline}</b></a>\n"
            f"<i>{escaped_source} · {escaped_category}</i>\n"
            f"{escaped_summary}"
        )
        lines.append(block)

    return "\n".join(lines)


def format_digest_html(
    picks: list[SelectedArticle],
    *,
    now: datetime | None = None,
    notice: str | None = None,
    max_chars: int = MAX_TELEGRAM_CHARS,
) -> str:
    """Format curated picks into safe Telegram HTML strictly under max_chars."""
    current = now or datetime.now(timezone.utc)
    date_label = current.strftime("%b %d, %Y")

    if not picks:
        return (
            f"<b>Engineering &amp; AI Digest</b> · <i>{html.escape(date_label)}</i>\n\n"
            "No new high-signal engineering or AI articles were published in the last 4 days."
        )

    rendered = _render_html(picks, date_label=date_label, notice=notice)
    if len(rendered) <= max_chars:
        return rendered

    # Iteratively tighten summaries while preserving valid HTML tags and links.
    working = list(picks)
    for target_summary_len in (300, 220, 160, 110, 70):
        working = [
            SelectedArticle(
                candidate=p.candidate,
                headline=_truncate_text(p.headline, 120),
                summary=_truncate_text(p.summary, target_summary_len),
            )
            for p in working
        ]
        rendered = _render_html(working, date_label=date_label, notice=notice)
        if len(rendered) <= max_chars:
            return rendered

    # Extreme fallback if URLs themselves are unusually long: drop trailing pick(s).
    while len(working) > 1 and len(rendered) > max_chars:
        working.pop()
        rendered = _render_html(working, date_label=date_label, notice=notice)

    return rendered[:max_chars]


def _build_candidate_prompt(candidates: list[ArticleCandidate]) -> str:
    lines = [
        f"Here are {len(candidates)} unseen candidate articles from the last 4 days.",
        "Select the TOP 3 highest-signal technical articles and return JSON matching the schema.\n",
    ]
    for idx, item in enumerate(candidates, start=1):
        snippet = item.snippet or "(No summary provided in RSS feed)"
        lines.append(
            f"[{idx}] Title: {item.title}\n"
            f"Source: {item.source_name} ({item.category_label})\n"
            f"Published: {item.published_at.strftime('%Y-%m-%d')}\n"
            f"URL: {item.url}\n"
            f"Snippet: {snippet}\n"
        )
    return "\n".join(lines)


def build_fallback_preview(
    candidates: list[ArticleCandidate],
    *,
    max_picks: int = MAX_PICKS,
    max_chars: int = MAX_TELEGRAM_CHARS,
    now: datetime | None = None,
) -> CurationResult:
    """Create a deterministic uncurated preview when --dry-run runs without GEMINI_API_KEY."""
    chosen: list[ArticleCandidate] = []
    seen_categories: set[str] = set()

    # First pass: pick newest item per distinct category for diversity.
    for item in candidates:
        if item.category not in seen_categories:
            seen_categories.add(item.category)
            chosen.append(item)
            if len(chosen) >= max_picks:
                break

    # Fill remaining slots newest-first.
    if len(chosen) < max_picks:
        chosen_urls = {c.normalized_url for c in chosen}
        for item in candidates:
            if item.normalized_url not in chosen_urls:
                chosen.append(item)
                chosen_urls.add(item.normalized_url)
                if len(chosen) >= max_picks:
                    break

    picks = [
        SelectedArticle(
            candidate=item,
            headline=item.title,
            summary=item.snippet
            or f"Recent post from {item.source_name}. (Summary unavailable in RSS feed.)",
        )
        for item in chosen
    ]
    telegram_html = format_digest_html(
        picks,
        now=now,
        notice="Dry-run preview: GEMINI_API_KEY not set — showing uncurated candidates.",
        max_chars=max_chars,
    )
    return CurationResult(picks=picks, telegram_html=telegram_html, used_fallback=True)


def curate_with_gemini(
    candidates: list[ArticleCandidate],
    *,
    api_key: str,
    model: str = GEMINI_MODEL,
    max_candidates: int = MAX_CANDIDATES,
    max_picks: int = MAX_PICKS,
    max_chars: int = MAX_TELEGRAM_CHARS,
    client: genai.Client | None = None,
    now: datetime | None = None,
) -> CurationResult:
    """Curate the Top 3 articles using Gemini 2.5 Flash and format Telegram HTML."""
    if not candidates:
        empty_html = format_digest_html([], now=now, max_chars=max_chars)
        return CurationResult(picks=[], telegram_html=empty_html)

    capped = candidates[:max_candidates]
    by_id = {idx: item for idx, item in enumerate(capped, start=1)}

    genai_client = client or genai.Client(api_key=api_key)
    config = types.GenerateContentConfig(
        system_instruction=_SYSTEM_INSTRUCTION,
        temperature=0.2,
        max_output_tokens=4096,
        response_mime_type="application/json",
        response_schema=_DigestSelectionSchema,
    )

    try:
        response = genai_client.models.generate_content(
            model=model,
            contents=_build_candidate_prompt(capped),
            config=config,
        )
    except Exception as exc:
        raise CurationError(f"Gemini API call failed: {exc}") from exc

    raw_text = (getattr(response, "text", None) or "").strip()
    if not raw_text:
        raise CurationError("Gemini returned an empty response")

    try:
        payload = json.loads(raw_text)
        selection = _DigestSelectionSchema.model_validate(payload)
    except Exception as exc:
        raise CurationError(f"Failed to parse Gemini JSON selection: {exc}") from exc

    picks: list[SelectedArticle] = []
    seen_ids: set[int] = set()
    for raw_pick in selection.picks:
        if raw_pick.candidate_id in seen_ids:
            continue
        candidate = by_id.get(raw_pick.candidate_id)
        if candidate is None:
            continue
        seen_ids.add(raw_pick.candidate_id)

        headline = _clean_text(raw_pick.headline) or candidate.title
        summary = _clean_text(raw_pick.summary)
        if not summary:
            summary = candidate.snippet or f"Published on {candidate.source_name}."

        picks.append(
            SelectedArticle(
                candidate=candidate,
                headline=headline,
                summary=summary,
            )
        )
        if len(picks) >= max_picks:
            break

    if not picks:
        raise CurationError("Gemini returned no valid candidate IDs from input pool")

    telegram_html = format_digest_html(picks, now=now, max_chars=max_chars)
    return CurationResult(picks=picks, telegram_html=telegram_html, used_fallback=False)
