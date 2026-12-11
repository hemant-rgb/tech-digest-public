"""CLI entry point for the Engineering & AI Blog Digest pipeline."""

from __future__ import annotations

import argparse
import logging
import sys
from pathlib import Path

from src.config import DEFAULT_FEEDS_PATH, DEFAULT_STATE_PATH, Settings, load_feeds, load_settings
from src.curator import (
    CurationError,
    CurationResult,
    build_fallback_preview,
    curate_with_gemini,
)
from src.fetcher import PoliteFeedFetcher
from src.notifier import TelegramDeliveryError, send_telegram_message, send_test_ping
from src.state import DigestState, load_state, save_state


def _configure_logging(verbose: bool = False) -> None:
    level = logging.DEBUG if verbose else logging.INFO
    logging.basicConfig(
        level=level,
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )


def run_digest(
    *,
    dry_run: bool,
    feeds_path: Path = DEFAULT_FEEDS_PATH,
    state_path: Path = DEFAULT_STATE_PATH,
    settings: Settings | None = None,
    fetcher: PoliteFeedFetcher | None = None,
) -> int:
    """Execute the feed fetch, curation, and delivery pipeline."""
    cfg = settings or load_settings()
    feeds = load_feeds(feeds_path)
    state: DigestState = load_state(state_path)

    if not dry_run:
        if not cfg.gemini_api_key:
            print(
                "Error: GEMINI_API_KEY is required when running without --dry-run.",
                file=sys.stderr,
            )
            return 1
        if not cfg.telegram_bot_token or not cfg.telegram_chat_id:
            print(
                "Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are required when running without --dry-run.",
                file=sys.stderr,
            )
            return 1

    active_fetcher = fetcher or PoliteFeedFetcher(
        user_agent=cfg.user_agent,
        request_delay_seconds=cfg.request_delay_seconds,
        timeout_seconds=cfg.request_timeout_seconds,
        max_snippet_chars=cfg.max_snippet_chars,
        lookback_days=cfg.lookback_days,
    )

    batch = active_fetcher.fetch_all(
        feeds,
        state,
        max_candidates=cfg.max_candidates,
    )

    ok_count = sum(1 for r in batch.feed_results if r.status == "ok")
    cached_count = sum(1 for r in batch.feed_results if r.status == "not_modified")
    throttled_count = sum(1 for r in batch.feed_results if r.status == "rate_limited")
    error_count = sum(1 for r in batch.feed_results if r.status == "error")

    print(
        f"Feeds summary: {ok_count} fetched, {cached_count} cached (304), "
        f"{throttled_count} rate-limited (skipped), {error_count} errored."
    )
    print(
        f"Candidates: {batch.total_recent_before_dedup} within last {cfg.lookback_days}d, "
        f"{batch.total_unseen_before_cap} unseen, {len(batch.candidates)} passed to curator "
        f"(cap={cfg.max_candidates})."
    )

    if not batch.candidates:
        print("No unseen recent articles found; skipping Telegram delivery.")
        if dry_run:
            # Update only HTTP cache metadata in dry-run; never mutate sent_urls.
            save_state(state, state_path)
        else:
            save_state(state, state_path)
        return 0

    try:
        if cfg.gemini_api_key:
            curation: CurationResult = curate_with_gemini(
                batch.candidates,
                api_key=cfg.gemini_api_key,
                model=cfg.gemini_model,
                max_candidates=cfg.max_candidates,
                max_picks=cfg.max_picks,
                max_chars=cfg.max_telegram_chars,
            )
        elif dry_run:
            curation = build_fallback_preview(
                batch.candidates,
                max_picks=cfg.max_picks,
                max_chars=cfg.max_telegram_chars,
            )
        else:
            raise CurationError("GEMINI_API_KEY is missing")
    except CurationError as exc:
        print(f"Error during curation: {exc}", file=sys.stderr)
        return 1

    if dry_run:
        print("\n--- DRY-RUN TELEGRAM DIGEST (HTML) ---")
        print(curation.telegram_html)
        print("--- END DRY-RUN DIGEST ---")
        print(
            f"Character count: {len(curation.telegram_html)}/{cfg.max_telegram_chars} "
            "| sent_urls unchanged."
        )
        # Preserve sent_urls untouched; persist updated feed ETags/Last-Modified.
        save_state(state, state_path)
        return 0

    try:
        send_telegram_message(
            bot_token=cfg.telegram_bot_token or "",
            chat_id=cfg.telegram_chat_id or "",
            html_text=curation.telegram_html,
            timeout_seconds=cfg.request_timeout_seconds,
        )
    except TelegramDeliveryError as exc:
        print(f"Error sending Telegram digest: {exc}", file=sys.stderr)
        return 1

    picked_urls = [pick.candidate.url for pick in curation.picks]
    added = state.mark_sent(picked_urls)
    save_state(state, state_path)
    print(f"Sent Top {len(curation.picks)} picks to Telegram; recorded {len(added)} sent URLs.")
    return 0


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Automated engineering & AI blog digest pipeline."
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help=(
            "Fetch feeds, respect caching, run curation, and print the formatted "
            "digest without sending to Telegram or mutating sent_urls."
        ),
    )
    parser.add_argument(
        "--test-telegram",
        action="store_true",
        help="Send a test ping to Telegram to verify bot token and chat ID.",
    )
    parser.add_argument(
        "--feeds-file",
        type=Path,
        default=DEFAULT_FEEDS_PATH,
        help="Path to feeds.json configuration file.",
    )
    parser.add_argument(
        "--state-file",
        type=Path,
        default=DEFAULT_STATE_PATH,
        help="Path to state.json persistence file.",
    )
    parser.add_argument(
        "--verbose",
        action="store_true",
        help="Enable debug logging.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    _configure_logging(verbose=args.verbose)

    settings = load_settings()

    if args.test_telegram:
        if not settings.telegram_bot_token or not settings.telegram_chat_id:
            print(
                "Error: TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID must be set in .env or environment.",
                file=sys.stderr,
            )
            return 1
        try:
            send_test_ping(
                bot_token=settings.telegram_bot_token,
                chat_id=settings.telegram_chat_id,
                timeout_seconds=settings.request_timeout_seconds,
            )
        except TelegramDeliveryError as exc:
            print(f"Telegram test failed: {exc}", file=sys.stderr)
            return 1
        print("Telegram test message sent successfully!")
        return 0

    return run_digest(
        dry_run=args.dry_run,
        feeds_path=args.feeds_file,
        state_path=args.state_file,
        settings=settings,
    )


if __name__ == "__main__":
    raise SystemExit(main())
