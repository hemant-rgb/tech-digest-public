# Engineering & AI Blog Digest ($0/Month)

An automated, ethical, **$0/month** engineering and AI blog digest pipeline that runs every **4 days** on GitHub Actions, curates the **Top 3** highest-signal technical articles with Google Gemini (`gemini-3.5-flash-lite`), and delivers crisp HTML summaries straight to your Telegram.

## Why This Exists
Keeping up with engineering blogs and AI labs shouldn't require doomscrolling or paying for SaaS aggregators:
- **$0/month infrastructure:** GitHub Actions free cron runner + free Gemini API tier + free Telegram Bot API.
- **Zero database required:** `state.json` is committed back to your repo with `[skip ci]` to preserve sent-URL deduplication and HTTP `ETag`/`Last-Modified` cache headers (which also prevents GitHub's 60-day scheduled workflow pause).
- **Ethical & polite by design:** Strictly read-only `GET` requests against official RSS/Atom feeds and Google News RSS queries — no HTML scraping, no headless browsers, no paywall bypassing.

---

## Architecture & Guardrails
All compliance rules are enforced in code and documented in [`AGENTS.md`](AGENTS.md):

1. **Read-Only Feed Fetching (`GET` Only):** Only queries official RSS/Atom feeds, `hnrss.org`, and Google News RSS feeds listed in [`feeds.json`](feeds.json).
2. **Polite Rate Limiting & Caching:**
   - Descriptive `User-Agent` header (customizable via `DIGEST_USER_AGENT`).
   - Strict `1.5s` minimum delay between HTTP requests and `10s` request timeout.
   - Conditional `ETag` (`If-None-Match`) and `Last-Modified` (`If-Modified-Since`) headers stored in [`state.json`](state.json) to honor `304 Not Modified`.
   - Graceful skip on HTTP `429` / `503` without tight retry loops.
3. **Data Minimization:** Extracts only title, canonical URL, publish date, and plain-text RSS snippet capped at `400` characters.
4. **Smart Filtering & Curation:**
   - Filters strictly to articles published within the last `4` days.
   - Deduplicates normalized URLs against `sent_urls` in `state.json`.
   - Balances up to `50` candidates across categories and sends them to Gemini (`gemini-3.5-flash-lite` by default, configurable via `GEMINI_MODEL`) using structured JSON output.
   - Validates returned candidate IDs against the fetched pool and formats safe Telegram HTML (`<b>`, `<i>`, `<a href="...">`) under `3,500` characters.

---

## Included Sources ([`feeds.json`](feeds.json))
- **Big Tech Engineering:** Netflix Tech Blog, Uber Engineering (via Google News RSS), Cloudflare Blog, Stripe Blog, Airbnb Engineering, Dropbox Tech
- **AI Research & Labs:** OpenAI News, Google DeepMind Blog, Hugging Face Blog, NVIDIA Developer Blog
- **Community & Social Signal:** Hacker News (`150+` points via `hnrss.org`), Reddit `r/MachineLearning`, Reddit `r/experienceddevs`, and Major AI Announcements (via Google News RSS `when:4d`)

Edit [`feeds.json`](feeds.json) to add or remove any RSS/Atom feed.

---

## 5-Minute Setup (Cloud Automation)

### 1. Fork or Use This Repository
Click **Use this template** (or **Fork**) to create your own **private** or public copy of this repo.

### 2. Get Your 3 Free Credentials
1. **Telegram Bot Token (`TELEGRAM_BOT_TOKEN`):**
   - Message `@BotFather` on Telegram and send `/newbot`.
   - Copy the HTTP API token.
   - **Important:** Open your new bot's chat and tap **Start** (`/start`) so it can send messages to you.
2. **Telegram Chat ID (`TELEGRAM_CHAT_ID`):**
   - Message `@userinfobot` on Telegram and send `/start`.
   - Copy your numeric **`Id`** (digits only, not your `@username`).
3. **Gemini API Key (`GEMINI_API_KEY`):**
   - Visit [Google AI Studio](https://aistudio.google.com/apikey) and create a free API key.

### 3. Add GitHub Actions Secrets
In your repository, go to **Settings → Secrets and variables → Actions → New repository secret** and add:
- `GEMINI_API_KEY`
- `TELEGRAM_BOT_TOKEN`
- `TELEGRAM_CHAT_ID`

*(Optional)* Add a `DIGEST_USER_AGENT` secret/variable with your GitHub repo URL, e.g. `PersonalTechDigestBot/1.0 (+https://github.com/your-username/tech-digest)`.

### 4. Enable & Test the Workflow
1. Open the **Actions** tab in your repo (if forked, click **I understand my workflows, go ahead and enable them**).
2. Click **Engineering & AI Digest → Run workflow** to trigger your first digest immediately.
3. The workflow commits updated `state.json` back to `main` (`[skip ci]`) and will run automatically every 4 days (`cron: '30 3 */4 * *'`).

---

## Local Development & CLI Flags

```bash
python3.12 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt

cp .env.example .env
# Fill GEMINI_API_KEY, TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID in .env
```

Useful commands:
```bash
# Run unit tests
python -m unittest discover -s tests -v

# Verify Telegram credentials with a live ping
python main.py --test-telegram

# Fetch feeds, curate Top 3, and preview Telegram HTML in terminal
# (does NOT send to Telegram or mutate sent_urls in state.json)
python main.py --dry-run
```

## License
MIT — see [`LICENSE`](LICENSE).
