# trading-news — quick reference

Single-file Python bot (`catalyst_news.py`) that sends stock catalyst
alerts to Telegram, plus a live dashboard published via GitHub Pages.
Everything runs on GitHub Actions — nothing depends on any local machine
being on. See `STATUS.md` for the scope boundary vs. the separate iMac/
Tailscale dashboard (different system, different session, not tracked here).

## Modes (`python catalyst_news.py <mode>`)

| Mode | What it does | Workflow | Schedule |
|---|---|---|---|
| `brief` | Top-10 catalyst digest from news | `session.yml` (weekdays) / `brief.yml` (Sun) | 5:30am ET weekdays (via session loop) + Sun 6pm ET |
| `scan` | Keyword-scored breaking news (FDA, M&A, earnings, offerings, etc.) from Finnhub/Yahoo + press wires + SEC EDGAR, enriched with TradingView price/float/RVOL | `session.yml` (`monitor.yml` = manual only) | every 5 min, 4am-4pm ET, Mon-Fri, via session loop |
| `finviz` | Momentum screen (`MOMENTUM_SCREEN`, TradingView data; mode name kept) | `finviz_scan.yml` | **disabled** (schedule commented out by request — Dashboard Match covers this) |
| `dashboard` | TradingView screen (`DASHBOARD_SCREEN`) → `docs/dashboard.html` + Telegram | `session.yml` (`dashboard.yml` = manual only) | every 5 min, 4am-4pm ET, Mon-Fri, via session loop |
| `test-telegram` | Single connectivity ping, logs OK/FAILED + latency | `test_telegram.yml` | manual only |
| `test-alerts` | 2 clearly-fake alerts in real format, no Finviz call, no seen-cache writes | `test_fake_alerts.yml` | manual only |

`monitor`/`run_monitor()` (infinite loop) is legacy/unused — GitHub Actions cron replaced it.

**Manual (`workflow_dispatch`) runs bypass the trading-hours window** —
`in_trading_window()` checks `GITHUB_EVENT_NAME`. Scheduled/cron runs still
only execute 4am-4pm ET weekdays.

## Session loop (`session.yml`) — why there's no */5 cron anymore

GitHub silently dropped almost all `*/5` cron runs (Nov-Dec 2026: 1-2 runs a
day at random hours, every one "success", so nothing alerted). `session.yml`
has a `*/20 6-20 * * 1-5` UTC cron; whichever run GitHub actually starts
loops scan + dashboard (+ the 5:30 ET brief, once) every 5 min for up to
~5h40m, committing caches/dashboard each cycle, then the next queued run
takes over (concurrency group `trading-session`). Early starts wait for 4am
ET; starts after 4pm ET exit. Helper modes: `window` (exit 0 open / 1 before
/ 2 closed), `session-start`, `session-brief`, `alert <msg>`.
State in `session_state.json`. Telegram signals: 🟢 Scanner live (first
scan of the day), 🚨 STARTED LATE (first scan after 4:30 ET), 🚨 SCANNER
ERRORS (3 failed cycles in a row). A Claude scheduled task ("Scanner
watchdog", 4:40 AM ET weekdays) dispatches `session.yml` if no run started.

## Screens — TradingView, not Finviz

Finviz Elite ended 2026-09-15. Both screens now run on TradingView's public
scanner via `get_screener(spec)`, which returns rows in the old Finviz
export shape so the alert/dashboard formatters are unchanged. Cap and float
in the specs are raw dollars/shares (the old Finviz "billions" unit trap no
longer applies). `FINVIZ_AUTH_TOKEN` is no longer used.

- `MOMENTUM_SCREEN` — cap $20M-$10B, NASDAQ/NYSE/AMEX, $1-$20, RVOL>3x,
  avg vol (30d) >300K, cur vol >300K, float 1M-30M, change >5%.
- `DASHBOARD_SCREEN` — cap $2M-$10B, $1-$20, RVOL>3x, avg vol >300K,
  float 1M-30M, change ≥15%.
- Premarket (before 9:30 ET): uses premarket price/% change and premarket
  volume ≥100K instead of RVOL/current volume (regular-session fields still
  hold yesterday's values then). Change shows a "PM" suffix.
- The two overlap by design and can both fire for the same ticker —
  **confirmed as expected behavior, not a bug**.

## News scanner (`scan`) — how alerts are decided

Sources: Finnhub general + Yahoo RSS (legacy), press-wire RSS (`WIRE_FEEDS`:
PR Newswire, Business Wire; GlobeNewswire 403s GitHub runners) and SEC EDGAR
current filings (8-K with item codes, 6-K, 424B prospectuses), mapped CIK→ticker
via `company_tickers.json`. Tickers are enriched in one batch call to the
public TradingView scanner endpoint (Finnhub quote fallback).

`classify()`: "in zone" = listed US exchange, price $1-$20, float ≤30M.
In-zone alerts at score ≥7 (+3 bonus if already moving: change/PM ≥10% or
RVOL ≥3). Anything else needs score ≥10 and market cap ≤$10B (or already moving). OTC is dropped. Headlines with no
ticker keep the original ≥8 rule (legacy feeds only; wire/SEC items need a ticker). Warn-only labels (offerings, reverse
splits, listing notices) are sent as ⚠️ RISK / DILUTION.

Dedup: `seen_news.json` is an ordered list (oldest dropped first, cap 6000)
holding headline keys, `T|ticker|date|labels` keys, and `__seeded__:<feed>`
markers — a feed seen for the first time is seeded silently so adding a
source never floods Telegram. `DRY_RUN=1` (or the workflow's dry_run
input) logs alerts instead of sending and skips the cache write.

`current_et()` now uses real America/New_York time (was fixed UTC-4).
Optional secret `SEC_USER_AGENT` ("Name email") — SEC may 403 requests
without a contact email.

## RVOL

RVOL is TradingView's `relative_volume_10d_calc`: today's volume vs the
10-day average, **not** time-of-day normalized like Finviz's Rel Volume was.
So early in the session it reads lower than Finviz did for the same stock,
and the RVOL>3x cut is stricter in the morning. If morning matches look too
thin, lower `rvol` in the spec rather than "fixing" the number.

Rough scale (low float 1M-30M, prone to whipsaw): <1x quiet · 1-2x mildly
elevated · 2-3x worth a look · 3-5x real catalyst move · 5-10x strong ·
10x+ extreme, wide spreads/possible halts — a spotlight on attention, not a
buy signal.

## Reliability notes

- `send_telegram()` retries once on failure/timeout.
- `scan_finviz()` / `run_dashboard()` only mark a ticker "seen" (dedup)
  **after** a confirmed successful send — a failed send retries next cycle
  instead of being silently lost. `scan_once()` (news) does NOT follow this
  pattern; its `seen` set has different semantics (avoid re-scoring the
  same headline, not just alert-dedup) — don't "fix" it to match without
  being asked, it's intentional.
- Telegram's Bot API has anti-flood limits (~1 msg/sec sustained per chat).
  Heavy rapid manual testing can trigger silent throttling — connections
  accept, then read-timeout at 15s, looking exactly like an outage. It
  clears on its own after the bot goes quiet for ~15-20 min. Run
  `test-telegram` once (not repeatedly) to check before assuming a real
  outage.

## GitHub Pages

Enabled: Source = Deploy from branch, `main` / `/docs`. Live at
`https://raffallv.github.io/trading-news/dashboard.html`. Page
auto-refreshes every 5 min in-browser (`<meta refresh>`); the underlying
file is regenerated by `dashboard.yml` on the same cadence.

## Required repo secrets

`TELEGRAM_BOT_TOKEN`, `TELEGRAM_CHAT_ID`, `FINNHUB_API_KEY`, optional
`SEC_USER_AGENT` (`FINVIZ_AUTH_TOKEN` no longer used) — Settings → Secrets and variables → Actions.

## Working on this repo (for future Claude sessions)

PRs here are **squash-merged**. If continuing work across multiple PRs on
the same long-lived branch, it accumulates stale pre-squash commits vs.
`main` and causes spurious merge conflicts. Before starting new work:

```
git fetch origin main -q
git checkout -B <branch> origin/main
```

then reapply/cherry-pick anything uncommitted, rather than building on top
of the branch's old history.
