# Tradefolio

Intraday trading workspace for NSE equities: Dhan historical data, a backtesting engine, paper trading, a journal and alerts.
Runs on a **single Heroku Eco dyno** with **Neon Postgres**. Candles are stored as **Parquet** files (Cloudflare R2 in production).

> Paper trading and backtesting only. Nothing here places real orders.

## Architecture

```
Browser ──► Heroku Eco dyno (FastAPI)
              ├─ /            static frontend (static/index.html = mockup, live.js = API wiring)
              ├─ /api/*       REST API
              └─ background   backtests run in a thread inside the web process (no worker dyno)
                    │                         │
                    ▼                         ▼
     Neon Postgres (pooled)          Parquet candles (local ./data or Cloudflare R2)
     users' app data                          ▲
                                              │
     Heroku Scheduler (nightly) ──► python -m scripts.sync_candles ──► Dhan /v2/charts/intraday
```

| Path | What it is |
|---|---|
| `app/main.py` | FastAPI app; serves the API and the static frontend |
| `app/api.py` | Endpoints: backtests, market data, paper orders, risk, journal, alerts |
| `app/db.py` | Async SQLAlchemy engine, **Neon-aware** (pooler, SSL, no prepared-statement cache, idle recycle) |
| `app/models.py` | Tables: `backtests`, `paper_orders`, `journal_notes`, `alert_rules` |
| `app/jobs.py` | In-process background jobs for backtests |
| `app/backtest/` | Engine plus strategies (`orb`, `ema_crossover`, `vwap_pullback`) |
| `app/dhan.py` | DhanHQ v2 client: scrip-master lookup and 90-day chunked intraday history |
| `app/storage.py` | Parquet candle store (local folder or `s3://` on R2) |
| `app/paper.py` | Paper-order fill engine: matches orders against stored candles, computes P&L |
| `app/alerts.py` | Alert checker: runs enabled rules on stored candles, records signals, sends Telegram |
| `app/journal.py` | Trading journal: review tags for closed trades, win rate, P&L, rule adherence, mistakes |
| `app/risk.py` | Order checks and position sizing (₹500 per trade, 3 open orders, no leverage) |
| `app/instruments.py` | The NSE/BSE stock list, closing prices and the most-traded ranking |
| `app/quotes.py` | Live prices: watchlist, index ticker and the full-market scanner |
| `scripts/refresh_universe.py` | Loads the stock list by hand (the nightly sync also does it) |
| `scripts/sync_candles.py` | Nightly job: stock list, closing prices, 5-minute candles, paper fills, alerts |
| `scripts/refresh_dhan_token.py` | Renews the 24-hour Dhan access token before it expires (hourly Scheduler job) |
| `app/dhan_token.py` | Picks the current Dhan token (config var or renewed one in the database) and renews it |
| `scripts/check_storage.py` | Verifies candle storage (R2): write, read, delete, list |
| `scripts/upload_candles.py` | Copies local candle files into R2 (merges, safe to re-run) |
| `scripts/seed_sample_candles.py` | Synthetic candles for trying the app without a Dhan subscription |
| `migrations/` | Alembic migrations (run automatically in Heroku's release phase) |

## Local development

```bash
uv sync
cp .env.example .env              # SQLite + local ./data by default
uv run alembic upgrade head
uv run python -m scripts.seed_sample_candles --days 200   # or: sync real data (below)
uv run uvicorn app.main:app --reload
```

Open http://localhost:8000, go to **Backtesting**, and click **Run demo backtest**. That screen calls the real API; the other screens still show the mockup's sample data.
API docs: http://localhost:8000/docs

Real Dhan data: set `DHAN_CLIENT_ID` and `DHAN_ACCESS_TOKEN` in `.env` (a Data API subscription is needed), then:

```bash
uv run python -m scripts.sync_candles --interval 5 --lookback-days 365
```

Tests: `uv run pytest`. Lint: `uv run ruff check .`

## Stocks covered
- **Live prices: every NSE and BSE share** (about 5,600). The Market scanner searches, filters and sorts all of them. A company listed on both exchanges appears once, as its NSE listing (matched by ISIN); BSE-only shares have a `.BSE` suffix. Shares with no trade in the last 10 days are hidden.
- **5-minute candles: the `CANDLE_TOP_N` most-traded intraday shares** (default 500, by average daily traded value), plus the `UNIVERSE` watchlist, up to 100 shares added in the scanner, and any share with an open paper order or an enabled alert. Backtests, alerts and paper fills need these.
- **Delivery-only series** (NSE BE, BSE T and similar) show prices but can't be paper traded or used in alerts.

For a new database, load the list once. The first run fetches daily history for every share and takes about 20 minutes, because Dhan allows 5 requests a second:

```bash
uv run python -m scripts.refresh_universe
```

After that the nightly `scripts.sync_candles` keeps everything current. If a night is missed, the scanner hides change % until the next run reloads the history.

Dhan allows one quote request a second and warns that exceeding it can get a user blocked. All requests go through a limiter, but it works per process, so avoid running the app in several places at once during market hours.

## Paper trading fills

An Eco dyno has no always-on live feed, so paper orders are filled from **stored 5-minute candles**. Fills update when:
- the nightly `scripts.sync_candles` job finishes, which runs the fill step automatically;
- you click **Update fills** on the Paper trading screen, or call `POST /api/paper/process`;
- the Paper trading page loads.

Rules (intraday/MIS style, in [app/paper.py](app/paper.py)):
- **Entry is a limit order** for the first session after it is placed. BUY fills when a candle's low reaches the entry price, SELL when the high does. If a candle opens past the limit, it fills at the better open price.
- **Only candles starting at or after the placement time count.** No new fills from 15:15. An order still unfilled when the session ends becomes `EXPIRED`.
- **After the fill:** each candle is checked for the stop before the target (conservative). A gap past either exits at the candle's open. A position still open at 15:15 is squared off at that candle's close.
- **Net P&L** subtracts `PAPER_COST_PER_TRADE` (default ₹40 per round trip).
- **Order states:** `PENDING` → `FILLED` → `CLOSED`, or `PENDING` → `EXPIRED` / `CANCELLED`. Only pending orders can be cancelled.

Because candles arrive after the close, an order placed during market hours shows its fill after the nightly sync. Same-day fills would need a live feed (for example Dhan's WebSocket) on an always-on dyno.

## Trading journal

The journal is built from **closed paper trades**, so it fills up as paper orders exit.
- **Trade history:** pick a review tag for each trade. "Followed plan" counts towards **rule adherence**; the others (Early entry, Weak confirmation, Moved stop, Late exit, Overtrading, Chased price) feed the **mistake breakdown**.
- **Stats:** closed trades, win rate and net P&L, for **this month** (by exit date, IST) or **all time**.
- **Notes:** saved on the server, optionally linked to a trade, and deletable.

Endpoints: `GET /api/journal/summary`, `GET /api/journal/trades`, `PUT /api/journal/trades/{id}/review`, `GET|POST /api/journal/notes`, `DELETE /api/journal/notes/{id}`.

## Alerts

Alert rules (strategy · symbol · time frame) are saved on the server and can be enabled, disabled or deleted.
- **Strategies:** only those with a working signal rule (`orb`, `ema_crossover`, `vwap_pullback`).
- **Symbols:** any NSE or BSE share that can be traded intraday. One outside the candle list gets its candles from the next nightly sync.
- **Duplicates:** a rule with the same strategy, symbol and time frame is rejected.

**Checking** ([app/alerts.py](app/alerts.py)) runs the rule's strategy on **stored candles**:
- **When:** after the nightly `scripts.sync_candles` job (skip with `--no-alerts`), or with **Check now**, which calls `POST /api/alerts/check`.
- **Which candles:** only those from the time the rule was created onward, so a new rule never backfills old history.
- **No duplicates:** each signal candle is stored once per rule. Re-checking re-scans the last day, so a partly synced day is completed next time.
- **15m** rules use stored 15m candles, or 15m candles built from 5m data. **1m** rules need a 1-minute sync: `python -m scripts.sync_candles --interval 1`.
- **Where they show:** new signals appear under **Triggered alerts**, with an unread badge in the sidebar.

Signals arrive after the nightly sync, not live during market hours. Real-time alerts would need a live feed on an always-on dyno.

**Telegram notifications (optional):**
1. Create a bot with @BotFather and copy its token.
2. Send your bot a message, then read your chat id from `https://api.telegram.org/bot<TOKEN>/getUpdates`.
3. Set the config values:
   ```bash
   heroku config:set TELEGRAM_BOT_TOKEN='...' TELEGRAM_CHAT_ID='...'
   ```

New signals are then sent to the chat. The Workspace settings card shows whether Telegram is configured.

Endpoints: `GET /api/alerts/options`, `GET|POST /api/alerts`, `POST /api/alerts/{id}/toggle`, `DELETE /api/alerts/{id}`, `POST /api/alerts/check`, `GET /api/alerts/events`, `POST /api/alerts/events/read`.

## Dhan token renewal
Dhan Web access tokens last 24 hours. Dhan's `GET /v2/RenewToken` swaps a still-active token for a new one with another 24 hours, but it can't revive an expired token. So:

- You paste a token into `DHAN_ACCESS_TOKEN` once (`.env` locally, `heroku config:set` on Heroku).
- `scripts.refresh_dhan_token` (hourly) renews it when fewer than 6 hours remain and saves the new token in the `broker_tokens` table. The nightly sync also renews first if under 12 hours remain.
- The app always uses whichever of the two tokens expires last, so after a lapse you just paste a fresh token into `DHAN_ACCESS_TOKEN` and renewal carries on from it.
- If renewal fails while the token still works, the job exits with an error and, if Telegram is set up, sends a warning, so you have hours to fix it before syncing stops.
- `GET /api/dhan/token` shows when the current token expires (never the token itself).
- **Each renewal cancels the previous token**, so after the first renewal the token in `DHAN_ACCESS_TOKEN` stops working and only the database copy is live. Every place that runs the app (your laptop, Heroku) must use the same `DATABASE_URL`; with separate databases, a renewal in one would break the other.

```bash
uv run python -m scripts.refresh_dhan_token            # renew if under 6 hours left
uv run python -m scripts.refresh_dhan_token --force    # renew now
```

The renewed token is stored in plain text in the database, like the config var. Anyone with database access can read data with it until it expires; it can't place orders without the static IP Dhan requires for trading.

## Deploy: Heroku Eco + Neon + R2

### 1. Neon
1. Create a project at neon.com. Pick region **AWS us-east-1** (same AWS region as Heroku's US runtime).
2. Copy the **pooled** connection string. Its host contains `-pooler`, for example
   `postgresql://user:pass@ep-xxx-pooler.us-east-1.aws.neon.tech/neondb?sslmode=require`

### 2. Cloudflare R2 (candle storage)
R2's free tier includes 10 GB of storage and charges nothing for egress. Five years of 5-minute candles for about 100 stocks is roughly 1 GB.

1. **Create a bucket.** In the Cloudflare dashboard, go to **R2 Object Storage → Create bucket** and name it, for example `tradersportfolio`, and under **Location → Provide a location hint** choose **Eastern North America (ENAM)**, the same region as Heroku's US runtime. Leave public access **off**: the app reads it server-side, so no public URL or CORS setup is needed.
2. **Note your Account ID.** It's shown on the R2 overview page.
3. **Create an API token.** Go to **R2 → Manage R2 API Tokens → Create API token**:
   - Permission: **Object Read & Write**
   - Specify bucket: **only `tradersportfolio`**
   - Copy the **Access Key ID** and **Secret Access Key**. The secret is shown only once.
4. **Configure the app.** Locally, put these in `.env`; on Heroku, use `heroku config:set`:
   ```
   CANDLE_STORE=s3://tradersportfolio/candles
   R2_ACCOUNT_ID=<account id>
   AWS_ACCESS_KEY_ID=<access key id>
   AWS_SECRET_ACCESS_KEY=<secret access key>
   ```
   For a bucket with an EU jurisdiction, set `S3_ENDPOINT_URL=https://<account id>.eu.r2.cloudflarestorage.com` instead of `R2_ACCOUNT_ID`.
5. **Check it.** This writes, reads and deletes a test file, then lists stored symbols. If it fails, it prints a hint.
   ```bash
   uv run python -m scripts.check_storage
   ```
6. **Copy existing local candles (optional).** This merges with what's in the bucket, so it's safe to re-run.
   ```bash
   uv run python -m scripts.upload_candles --dry-run
   uv run python -m scripts.upload_candles
   ```

**How the app uses R2:**
- R2's region is `auto`.
- Upload checksums are sent only when required, which avoids errors with new botocore versions.
- Listing and size caches are disabled. The nightly sync runs in a separate dyno and rewrites files, so the web dyno must always read the bucket's current state.

### 3. Heroku
```bash
git init && git add -A && git commit -m "Initial Tradefolio setup"
heroku create tradefolio-<yourname> --region us
heroku ps:type web=eco            # after the first deploy, if it isn't already eco
heroku config:set \
  DATABASE_URL='postgresql://...-pooler...neon.tech/neondb?sslmode=require' \
  CANDLE_STORE='s3://tradersportfolio/candles' \
  R2_ACCOUNT_ID='<account id>' \
  AWS_ACCESS_KEY_ID='...' AWS_SECRET_ACCESS_KEY='...' \
  DHAN_CLIENT_ID='...' DHAN_ACCESS_TOKEN='...'
git push heroku main              # the release phase runs: alembic upgrade head
heroku run python -m scripts.check_storage   # confirm the dyno can reach R2
heroku addons:create scheduler:standard
heroku addons:open scheduler
```
In Scheduler, add the job `python -m scripts.sync_candles --interval 5` **daily at 11:00 UTC** (16:30 IST, after market close).
Add a second job, `python -m scripts.refresh_dhan_token`, **every hour**. It renews the Dhan token only when fewer than 6 hours remain, so it calls Dhan about once a day; each run takes a few seconds of Eco hours.

The Python buildpack installs dependencies from `uv.lock` and the Python version from `.python-version`.
If your buildpack version doesn't support uv, run `uv export --no-dev --no-hashes -o requirements.txt`, delete `uv.lock` from the deploy, and push again.

### Eco dyno budget (1,000 hours a month, shared by the account)
| Usage | Hours/month |
|---|---|
| Web dyno awake about 12 hours a day (sleeps after 30 minutes idle) | ~360 |
| Nightly sync (one-off dyno, a few minutes) | ~5 |
| Release phase per deploy | small |

Keeping the dyno awake 24/7 costs about 744 hours, which still fits, but leaves no room for a second always-on dyno.

### Notes and limits
- **Dhan access tokens last 24 hours; the app renews them.** See [Dhan token renewal](#dhan-token-renewal).
- **Backtests are interrupted** if the dyno restarts (daily) or sleeps. The UI polls the job, which keeps the dyno awake while a backtest runs, and interrupted jobs are marked `failed` at startup.
- **Memory is 512 MB.** Backtests load one interval's candles for the chosen symbols. Keep the universe at Nifty-100 size on 5-minute candles, or move to a bigger dyno.
- **Migrations through PgBouncer:** if one fails, set `MIGRATION_DATABASE_URL` to Neon's direct (non-pooler) URL.
- **Going live with real orders** needs a static IP (a SEBI requirement for API orders) and low latency. Move the order service to AWS Mumbai with an Elastic IP at that point.

## Monthly cost (approximate)
Heroku Eco $5, Neon Free $0, R2 $0, Scheduler $0, Dhan Data API about ₹499 + GST. **Total about ₹1,000.**
