"""Unit tests verifying guardrails, caching, deduplication, curation, and CLI flags."""

from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from email.utils import format_datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

from main import main as cli_main
from main import run_digest
from src.config import (
    DEFAULT_FEEDS_PATH,
    MIN_REQUEST_DELAY_SECONDS,
    REQUEST_TIMEOUT_SECONDS,
    FeedSource,
    Settings,
    load_feeds,
    load_settings,
)
from src.curator import curate_with_gemini, format_digest_html, SelectedArticle
from src.fetcher import ArticleCandidate, PoliteFeedFetcher, clean_snippet
from src.state import DigestState, load_state, normalize_url, save_state


def _rss_bytes(items: list[tuple[str, str, datetime, str]]) -> bytes:
    """Build a minimal valid RSS 2.0 XML payload for testing."""
    item_xml = []
    for title, link, pub_dt, summary in items:
        pub_str = format_datetime(pub_dt)
        item_xml.append(
            f"""
            <item>
              <title>{title}</title>
              <link>{link}</link>
              <pubDate>{pub_str}</pubDate>
              <description><![CDATA[{summary}]]></description>
            </item>
            """
        )
    xml = f"""<?xml version="1.0" encoding="UTF-8"?>
    <rss version="2.0">
      <channel>
        <title>Test Engineering Blog</title>
        <link>https://example.com</link>
        <description>Test feed</description>
        {"".join(item_xml)}
      </channel>
    </rss>"""
    return xml.encode("utf-8")


def _fake_response(
    status_code: int,
    *,
    content: bytes = b"",
    headers: dict[str, str] | None = None,
    text: str = "",
) -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.content = content
    resp.headers = headers or {}
    resp.text = text or content.decode("utf-8", errors="ignore")
    return resp


class TestGuardrailsAndConfig(unittest.TestCase):
    def test_real_feeds_json_loads_all_categories(self) -> None:
        feeds = load_feeds(DEFAULT_FEEDS_PATH)
        categories = {f.category for f in feeds}
        self.assertEqual(
            categories,
            {"big_tech_engineering", "ai_research_labs", "community_signal"},
        )
        self.assertGreaterEqual(len(feeds), 14)

    def test_delay_floor_cannot_be_bypassed(self) -> None:
        with patch.dict("os.environ", {"DIGEST_REQUEST_DELAY": "0.1"}, clear=False):
            settings = load_settings(env_path=Path("/nonexistent/.env"))
        self.assertGreaterEqual(settings.request_delay_seconds, MIN_REQUEST_DELAY_SECONDS)

    def test_snippet_strips_html_and_caps_at_400_chars(self) -> None:
        long_html = (
            "<script>alert(1)</script><p>Distributed &amp; resilient "
            + ("architecture " * 60)
            + "</p>"
        )
        snippet = clean_snippet(long_html, max_chars=400)
        self.assertNotIn("<", snippet)
        self.assertNotIn("alert(1)", snippet)
        self.assertIn("Distributed & resilient", snippet)
        self.assertLessEqual(len(snippet), 400)
        self.assertTrue(snippet.endswith("..."))

    def test_url_normalization_strips_tracking_params_and_fragments(self) -> None:
        u1 = "https://Example.COM/blog/post/?utm_source=hn&id=42&fbclid=xyz#section"
        u2 = "https://example.com/blog/post?id=42"
        self.assertEqual(normalize_url(u1), normalize_url(u2))


class TestPoliteFeedFetcher(unittest.TestCase):
    def test_get_only_user_agent_timeout_and_rate_limit(self) -> None:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        feeds = [
            FeedSource("Feed A", "https://a.example.com/rss", "big_tech", "Big Tech"),
            FeedSource("Feed B", "https://b.example.com/rss", "ai", "AI"),
        ]
        rss_a = _rss_bytes([("Post A", "https://a.example.com/1", now - timedelta(days=1), "Summary A")])
        rss_b = _rss_bytes([("Post B", "https://b.example.com/2", now - timedelta(days=2), "Summary B")])

        session = MagicMock()
        session.get.side_effect = [
            _fake_response(200, content=rss_a, headers={"ETag": '"etag-a"'}),
            _fake_response(200, content=rss_b, headers={"Last-Modified": "Fri, 11 Dec 2026 00:00:00 GMT"}),
        ]

        clock_value = [100.0]
        sleeps: list[float] = []

        def fake_clock() -> float:
            return clock_value[0]

        def fake_sleep(seconds: float) -> None:
            sleeps.append(seconds)
            clock_value[0] += seconds

        fetcher = PoliteFeedFetcher(
            user_agent="PersonalTechDigestBot/1.0 (+https://github.com/test/tech-digest)",
            request_delay_seconds=1.5,
            timeout_seconds=10,
            session=session,
            clock_fn=fake_clock,
            sleep_fn=fake_sleep,
            now_fn=lambda: now,
        )
        state = DigestState()
        batch = fetcher.fetch_all(feeds, state)

        self.assertEqual(len(batch.candidates), 2)
        self.assertEqual(session.get.call_count, 2)
        self.assertFalse(session.post.called)
        self.assertFalse(session.put.called)
        self.assertFalse(session.delete.called)

        # Verify User-Agent and timeout=10 on every GET call.
        for call in session.get.call_args_list:
            self.assertEqual(call.kwargs["timeout"], REQUEST_TIMEOUT_SECONDS)
            self.assertEqual(
                call.kwargs["headers"]["User-Agent"],
                "PersonalTechDigestBot/1.0 (+https://github.com/test/tech-digest)",
            )

        # Verify >= 1.5s sleep between the 2 sequential requests.
        self.assertEqual(len(sleeps), 1)
        self.assertGreaterEqual(sleeps[0], 1.5)

    def test_conditional_caching_and_304_not_modified(self) -> None:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        feed = FeedSource("Feed A", "https://a.example.com/rss", "big_tech", "Big Tech")
        rss_a = _rss_bytes([("Post A", "https://a.example.com/1", now - timedelta(hours=6), "Body")])

        session = MagicMock()
        session.get.side_effect = [
            _fake_response(
                200,
                content=rss_a,
                headers={"ETag": '"v1"', "Last-Modified": "Fri, 11 Dec 2026 06:00:00 GMT"},
            ),
            _fake_response(304),
        ]

        fetcher = PoliteFeedFetcher(
            user_agent="TestBot/1.0",
            session=session,
            sleep_fn=lambda _: None,
            now_fn=lambda: now,
        )
        state = DigestState()

        first = fetcher.fetch_feed(feed, state)
        self.assertEqual(first.status, "ok")
        self.assertEqual(len(first.articles), 1)
        self.assertEqual(state.get_feed_cache(feed.url).etag, '"v1"')

        second = fetcher.fetch_feed(feed, state)
        self.assertEqual(second.status, "not_modified")
        self.assertEqual(len(second.articles), 0)

        second_headers = session.get.call_args_list[1].kwargs["headers"]
        self.assertEqual(second_headers["If-None-Match"], '"v1"')
        self.assertEqual(second_headers["If-Modified-Since"], "Fri, 11 Dec 2026 06:00:00 GMT")

    def test_429_and_503_skip_without_retry(self) -> None:
        feeds = [
            FeedSource("Rate Limited", "https://rl.example.com/rss", "big_tech", "Big Tech"),
            FeedSource("Unavailable", "https://down.example.com/rss", "ai", "AI"),
        ]
        session = MagicMock()
        session.get.side_effect = [
            _fake_response(429, headers={"Retry-After": "60"}),
            _fake_response(503),
        ]

        fetcher = PoliteFeedFetcher(
            user_agent="TestBot/1.0",
            session=session,
            sleep_fn=lambda _: None,
        )
        batch = fetcher.fetch_all(feeds, DigestState())

        self.assertEqual(session.get.call_count, 2)
        self.assertEqual([r.status for r in batch.feed_results], ["rate_limited", "rate_limited"])
        self.assertEqual(batch.candidates, [])

    def test_4_day_cutoff_dedup_and_50_candidate_cap(self) -> None:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        items = []
        # 55 recent items + 2 stale items (older than 4 days)
        for i in range(55):
            items.append(
                (
                    f"Article {i}",
                    f"https://blog.example.com/post-{i}?utm_source=rss",
                    now - timedelta(hours=i + 1),
                    f"Summary {i}",
                )
            )
        items.append(("Old Article", "https://blog.example.com/old", now - timedelta(days=5), "Too old"))

        session = MagicMock()
        session.get.return_value = _fake_response(200, content=_rss_bytes(items))

        state = DigestState(sent_urls=["https://blog.example.com/post-0"])
        fetcher = PoliteFeedFetcher(
            user_agent="TestBot/1.0",
            session=session,
            sleep_fn=lambda _: None,
            now_fn=lambda: now,
        )
        feed = FeedSource("Blog", "https://blog.example.com/rss", "big_tech", "Big Tech")
        batch = fetcher.fetch_all([feed], state, max_candidates=50)

        self.assertEqual(batch.total_recent_before_dedup, 55)
        self.assertEqual(batch.total_unseen_before_cap, 54)
        self.assertEqual(len(batch.candidates), 50)
        urls = {c.normalized_url for c in batch.candidates}
        self.assertNotIn("https://blog.example.com/post-0", urls)
        self.assertNotIn("https://blog.example.com/old", urls)


class TestCurationAndTelegramFormatting(unittest.TestCase):
    def _make_candidates(self, count: int) -> list[ArticleCandidate]:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        return [
            ArticleCandidate(
                title=f"Deep Dive <Systems> & Scaling #{i}",
                url=f"https://eng.example.com/article-{i}",
                normalized_url=f"https://eng.example.com/article-{i}",
                published_at=now - timedelta(hours=i),
                snippet=f"Technical approach {i} with <tags> & details.",
                source_name="Example Engineering",
                category="big_tech_engineering",
                category_label="Big Tech Engineering",
            )
            for i in range(1, count + 1)
        ]

    def test_gemini_curation_validates_ids_and_escapes_html(self) -> None:
        candidates = self._make_candidates(60)
        fake_client = MagicMock()
        fake_response = MagicMock()
        fake_response.text = json.dumps(
            {
                "picks": [
                    {
                        "candidate_id": 2,
                        "headline": "Zero-Copy <IO> & Buffers",
                        "summary": "Handled 10M req/s using io_uring & zero-copy buffers. Cut p99 latency by 45%.",
                    },
                    {
                        "candidate_id": 999,  # Invalid ID must be ignored
                        "headline": "Hallucinated Pick",
                        "summary": "Should be skipped.",
                    },
                    {
                        "candidate_id": 5,
                        "headline": "Raft Consensus Sharding",
                        "summary": "Split metadata clusters across regions. Eliminated leader bottlenecks.",
                    },
                ]
            }
        )
        fake_client.models.generate_content.return_value = fake_response

        result = curate_with_gemini(
            candidates,
            api_key="test-key",
            client=fake_client,
            now=datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc),
        )

        # Ensure <= 50 candidates were sent in prompt and model was gemini-3.5-flash-lite.
        call_kwargs = fake_client.models.generate_content.call_args.kwargs
        self.assertEqual(call_kwargs["model"], "gemini-3.5-flash-lite")
        self.assertIn("[50]", call_kwargs["contents"])
        self.assertNotIn("[51]", call_kwargs["contents"])

        self.assertEqual(len(result.picks), 2)
        self.assertEqual(result.picks[0].candidate.url, "https://eng.example.com/article-2")
        self.assertIn("Zero-Copy &lt;IO&gt; &amp; Buffers", result.telegram_html)
        self.assertIn('<a href="https://eng.example.com/article-2">', result.telegram_html)
        self.assertLessEqual(len(result.telegram_html), 3500)

    def test_formatter_enforces_3500_char_limit(self) -> None:
        candidates = self._make_candidates(3)
        picks = [
            SelectedArticle(
                candidate=c,
                headline=c.title,
                summary=("Detailed engineering explanation word " * 80).strip(),
            )
            for c in candidates
        ]
        html_out = format_digest_html(picks, max_chars=3500)
        self.assertLessEqual(len(html_out), 3500)
        self.assertIn("<b>1.</b>", html_out)
        self.assertIn("<b>3.</b>", html_out)


class TestCLIBehavior(unittest.TestCase):
    def test_dry_run_does_not_mutate_sent_urls_or_send_telegram(self) -> None:
        now = datetime(2026, 12, 11, 12, 0, tzinfo=timezone.utc)
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            feeds_path = tmp / "feeds.json"
            state_path = tmp / "state.json"

            feeds_path.write_text(
                json.dumps(
                    {
                        "categories": {
                            "big_tech": {
                                "label": "Big Tech",
                                "feeds": [{"name": "Blog", "url": "https://blog.example.com/rss"}],
                            }
                        }
                    }
                ),
                encoding="utf-8",
            )
            save_state(DigestState(sent_urls=["https://blog.example.com/already-sent"]), state_path)

            rss_payload = _rss_bytes(
                [
                    ("New Post", "https://blog.example.com/new-post", now - timedelta(hours=2), "Fresh tech post"),
                    ("Old Sent", "https://blog.example.com/already-sent", now - timedelta(hours=1), "Already sent"),
                ]
            )
            session = MagicMock()
            session.get.return_value = _fake_response(200, content=rss_payload, headers={"ETag": '"abc"'})
            fetcher = PoliteFeedFetcher(
                user_agent="TestBot/1.0",
                session=session,
                sleep_fn=lambda _: None,
                now_fn=lambda: now,
            )

            settings = Settings(
                gemini_api_key=None,
                telegram_bot_token=None,
                telegram_chat_id=None,
                user_agent="TestBot/1.0",
            )

            stdout = io.StringIO()
            with patch("main.send_telegram_message") as mock_tg, redirect_stdout(stdout):
                exit_code = run_digest(
                    dry_run=True,
                    feeds_path=feeds_path,
                    state_path=state_path,
                    settings=settings,
                    fetcher=fetcher,
                )

            self.assertEqual(exit_code, 0)
            mock_tg.assert_not_called()
            output = stdout.getvalue()
            self.assertIn("DRY-RUN TELEGRAM DIGEST", output)
            self.assertIn("New Post", output)
            self.assertNotIn("Old Sent", output)

            persisted = load_state(state_path)
            self.assertEqual(persisted.sent_urls, ["https://blog.example.com/already-sent"])
            self.assertEqual(persisted.get_feed_cache("https://blog.example.com/rss").etag, '"abc"')

    def test_test_telegram_flag(self) -> None:
        with patch.dict(
            "os.environ",
            {"TELEGRAM_BOT_TOKEN": "123:abc", "TELEGRAM_CHAT_ID": "99999"},
            clear=False,
        ), patch("main.send_test_ping") as mock_ping:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = cli_main(["--test-telegram"])
            self.assertEqual(code, 0)
            mock_ping.assert_called_once()


if __name__ == "__main__":
    unittest.main()
