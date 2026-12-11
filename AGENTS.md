# AGENTS.md — Mandatory Guardrails & Engineering Rules

All contributors and coding agents working in this repository MUST strictly obey every rule below. Any change that violates these guardrails is invalid and must be rejected.

## 1. Strictly Read-Only External Access (GET Only)
- NEVER perform `POST`, `PUT`, `PATCH`, `DELETE`, form submissions, logins, or any state-changing HTTP actions against any external website, blog, or RSS feed.
- All feed and API retrieval in the fetcher module MUST exclusively issue HTTP `GET` requests.
- (Outbound `POST` requests are restricted strictly to the authorized delivery/inference APIs explicitly required by the pipeline: Google Gemini API via `google-genai` and Telegram Bot API `sendMessage`.)

## 2. No Aggressive Scraping or Bypassing
- ONLY query official public RSS/Atom feeds, official public APIs (such as Hacker News Algolia API or `hnrss.org`), or Google News RSS search feeds configured in `feeds.json`.
- NEVER introduce or use headless browsers (`playwright`, `selenium`, `puppeteer`, etc.).
- NEVER scrape raw HTML article pages.
- NEVER bypass paywalls, CAPTCHAs, authentication gates, `robots.txt` blocks, or rate limits.

## 3. Polite Network Behavior
- **Transparent Identification:** Every external feed `GET` request MUST include a descriptive `User-Agent` header (default: `PersonalTechDigestBot/1.0 (+https://github.com/your-username/tech-digest)`).
- **Rate Limiting:** Enforce a strict minimum delay of `1.5` seconds between sequential HTTP requests to external feeds.
- **Request Timeout:** Every HTTP request MUST enforce a `10`-second timeout (`timeout=10`).
- **Conditional Caching:** Persist each feed's `ETag` and `Last-Modified` headers in `state.json`, send `If-None-Match` / `If-Modified-Since` on subsequent runs, and skip re-parsing when the server responds with `304 Not Modified`.
- **Backoff on Throttling/Outage:** When an upstream feed returns HTTP `429 Too Many Requests` or `503 Service Unavailable`, log the status, skip that feed gracefully for the current run, and NEVER retry in a tight loop.

## 4. Data Minimization
- Parse ONLY:
  1. Article `title`
  2. Canonical `url`
  3. Publication date (`published_at`)
  4. Short RSS summary/snippet capped at a strict maximum of `400` characters (plain text, HTML stripped).
- NEVER download, parse, or store full article HTML bodies, images, videos, or other media.
- Pass at most `50` unseen candidate entries per run to the LLM curator (`gemini-3.5-flash-lite`, configurable via `GEMINI_MODEL`).

## 5. Secret Hygiene
- NEVER hardcode API keys, bot tokens, chat IDs, or credentials anywhere in source code, config files, tests, workflows, or commit history.
- Load secrets locally from `.env` (which MUST remain listed in `.gitignore`) and in CI from GitHub Actions Secrets (`GEMINI_API_KEY`, `TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`).
- Keep `.env.example` updated with placeholder variable names only.

## 6. State & Dry-Run Integrity
- `--dry-run` MUST NEVER send messages to Telegram and MUST NEVER mutate `sent_urls` in `state.json`.
- Production runs MUST only append actually delivered article URLs to `sent_urls` in `state.json` after successful delivery (or structured curation + delivery) and filter out articles older than `4` days.
- Telegram HTML output MUST use only Telegram-supported safe tags (`<b>`, `<i>`, `<a href="...">`), properly escape user/feed content, and stay strictly under `3,500` characters.
