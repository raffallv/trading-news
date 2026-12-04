#!/usr/bin/env python3
"""
Catalyst News Aggregator -> Telegram
Sources: Stocktwits (trending), Yahoo Finance RSS, Finnhub (news + quotes),
         press wires, SEC EDGAR, TradingView scanner (screens + enrichment)

Modes:
  python3 catalyst_news.py brief  -> Top-10 catalyst brief
  python3 catalyst_news.py scan   -> Single breaking-news scan (GitHub Actions)
  python3 catalyst_news.py finviz -> Single momentum screen, TradingView data (GitHub Actions)
"""

import os
import re
import csv
import sys
import json
import time
import html
import logging
import requests
import xml.etree.ElementTree as ET
from io import StringIO
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo
from collections import defaultdict

# ---------------- CONFIG ----------------
TELEGRAM_BOT_TOKEN = os.environ.get("TELEGRAM_BOT_TOKEN", "")
TELEGRAM_CHAT_ID   = os.environ.get("TELEGRAM_CHAT_ID", "")
FINNHUB_API_KEY    = os.environ.get("FINNHUB_API_KEY", "")

MONITOR_INTERVAL_SEC = 600
MONITOR_START_HOUR_ET = 4
MONITOR_END_HOUR_ET   = 16
MIN_BREAKING_SCORE    = 8
SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_news.json")
FINVIZ_SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_finviz.json")
DASHBOARD_SEEN_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "seen_dashboard.json")
SESSION_STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "session_state.json")
BRIEF_AT_ET = (5, 30)        # session loop sends the morning brief once, at/after this time
LATE_AFTER_ET = (4, 30)      # first scan of the day after this -> loud "started late" alert
DASHBOARD_HTML_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "docs", "dashboard.html")

# Screens now run on TradingView's public scanner (Finviz Elite ended
# 2026-09-15). Same criteria as the old Finviz presets. Market cap/float in
# raw dollars/shares here — no Finviz "billions" unit trap.
# Momentum screen (old "Momentum scanner" preset): $20M-$10B cap,
# AMEX/NASDAQ/NYSE, $1-$20, RVOL>3x, avg vol>300K, cur vol>300K,
# float 1M-30M, day change >5%.
MOMENTUM_SCREEN = dict(cap=(20e6, 10e9), price=(1, 20), float_=(1e6, 30e6),
                       avg_vol=300_000, cur_vol=300_000, rvol=3.0, change=5.0,
                       label="RVOL>3x, float 1M-30M, day perf >5%")
# Dashboard screen: $2M-$10B cap, $1-$20, RVOL>3x, avg vol>300K,
# float 1M-30M, change >=15%.
DASHBOARD_SCREEN = dict(cap=(2e6, 10e9), price=(1, 20), float_=(1e6, 30e6),
                        avg_vol=300_000, cur_vol=0, rvol=3.0, change=15.0,
                        label="cap $2M-$10B, RVOL>3x, float 1M-30M, change>=15%")
PREMARKET_MIN_VOL = 100_000  # premarket stand-in for the RVOL/volume checks

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("catalyst")

# ---------------- CATALYST SCORING ----------------
CATALYST_PATTERNS = [
    (r"\bfda approv", 10, "FDA APPROVAL"),
    (r"\b(acquire[ds]?|acquisition|merger|to be acquired|buyout|takeover)\b", 10, "M&A"),
    (r"\bphase (3|iii).{0,40}(positive|met|success|topline)", 9, "PH3 DATA+"),
    (r"\b(breakthrough (therapy|designation))\b", 9, "FDA BTD"),
    (r"\bfda (clearance|510\(k\))", 8, "FDA CLEARANCE"),
    (r"\bphase (2|ii).{0,40}(positive|met|success|topline)", 8, "PH2 DATA+"),
    (r"\b(wins?|awarded|secures?|receives?).{0,50}(contract|order|deal)\b", 8, "CONTRACT WIN"),
    (r"\bpartnership|collaborat(es|ion) with\b", 7, "PARTNERSHIP"),
    (r"\b(earnings|revenue|eps).{0,40}(beat|record|surge|tops)", 7, "EARNINGS BEAT"),
    (r"\bguidance (raise[ds]?|boost)", 7, "GUIDANCE UP"),
    (r"\b(short squeeze|squeeze)\b", 6, "SQUEEZE CHATTER"),
    (r"\bstock (split|dividend)\b", 6, "SPLIT/DIV"),
    (r"\bbuyback|share repurchase\b", 6, "BUYBACK"),
    (r"\buplist(ing)?\b", 6, "UPLISTING"),
    (r"\bpatent (grant|issued|approv)", 6, "PATENT"),
    (r"\b(surge[ds]?|soar(s|ed)?|jumps?|spikes?|rockets?)\b", 5, "MOMENTUM"),
    (r"\binsider (buy|purchas)", 5, "INSIDER BUY"),
    (r"\bupgrade[ds]?\b", 4, "ANALYST UPGRADE"),
    (r"\bnew (52-week|all-time) high\b", 4, "NEW HIGH"),
    (r"\boffering|dilution|warrants?\b", 5, "OFFERING/DILUTION (warn)"),
    (r"\bcrl|complete response letter|fda reject", 7, "FDA REJECT (warn)"),
    (r"\b(halt(ed)?|investigation|sec charges|fraud|delist)", 6, "RED FLAG (warn)"),
    (r"\bbankrupt|chapter 11\b", 6, "BANKRUPTCY (warn)"),
    # Added for the news-scanner upgrade (small-cap press-release language)
    (r"\bdefinitive (merger |acquisition )?agreement\b", 9, "DEFINITIVE AGMT"),
    (r"\bletter of intent|\bloi\b", 6, "LOI"),
    (r"\bfast track|orphan drug|rare pediatric", 7, "FDA DESIGNATION"),
    (r"\bpdufa\b", 6, "PDUFA"),
    (r"\b(department of defense|dod|u\.s\. army|u\.s\. navy|air force|nasa)\b.{0,60}(contract|award|order)", 8, "GOV CONTRACT"),
    (r"\bstrategic alternatives\b", 6, "STRATEGIC ALTS"),
    (r"\b(bitcoin|crypto|digital asset|ethereum|solana).{0,40}treasury\b", 7, "CRYPTO TREASURY"),
    (r"\bregained compliance\b", 5, "COMPLIANCE OK"),
    (r"\b(reverse (stock )?split|share consolidation|share combination)\b", 6, "REVERSE SPLIT (warn)"),
    (r"\b(registered direct|securities purchase agreement|at-the-market|atm program|private placement)\b", 6, "CAPITAL RAISE (warn)"),
    (r"\b(nasdaq|nyse).{0,30}(deficiency|non-compliance|delisting notice)", 5, "LISTING NOTICE (warn)"),
]

# ---- News-scanner filter (mirrors the gap-scan criteria) ----
ZONE_PRICE_MIN, ZONE_PRICE_MAX = 1.0, 20.0
ZONE_FLOAT_MAX = 30_000_000
ZONE_MIN_SCORE = 7          # in-zone tickers alert at a lower bar
ANY_PRICE_MIN_SCORE = 10    # out-of-zone tickers need a major catalyst
ANY_PRICE_MAX_CAP = 10e9    # ...and a cap under $10B unless already moving
MOVING_CHANGE_PCT = 10.0    # 🔥 tag when already moving
MOVING_RVOL = 3.0
LISTED_EXCHANGES = {"NASDAQ", "NYSE", "AMEX", "NYSE ARCA", "NYSE AMERICAN"}
# Collapse whitespace/newlines (a secret pasted on two lines is an invalid header)
SEC_USER_AGENT = " ".join(os.environ.get("SEC_USER_AGENT", "").split()) or "RafalLuxeEstates raffallv@users.noreply.github.com"
DRY_RUN = os.environ.get("DRY_RUN", "") == "1"
SEC_HEADERS = {"User-Agent": SEC_USER_AGENT, "Accept-Encoding": "gzip, deflate", "Accept": "*/*"}

TICKER_BLACKLIST = {
    "A", "I", "AT", "ON", "IT", "BE", "GO", "SO", "UP", "US", "AM", "PM", "CEO", "CFO",
    "IPO", "SEC", "FDA", "ETF", "NYSE", "AI", "EV", "USA", "GDP", "CPI", "FED", "Q", "EPS",
    "THE", "AND", "FOR", "NEW", "ALL", "TOP", "NOW", "OUT", "ITS", "HAS", "CAN", "ET", "EST",
}


def score_headline(text):
    t = text.lower()
    score = 0
    labels = []
    for pattern, pts, label in CATALYST_PATTERNS:
        if re.search(pattern, t):
            score += pts
            labels.append(label)
    return score, labels


# ---------------- TELEGRAM ----------------
def send_telegram(msg):
    if DRY_RUN:
        log.info("[DRY_RUN] would send:\n%s", msg)
        return True
    if not TELEGRAM_BOT_TOKEN or not TELEGRAM_CHAT_ID:
        log.error("Telegram credentials missing")
        return False
    url = "https://api.telegram.org/bot" + TELEGRAM_BOT_TOKEN + "/sendMessage"
    chunks = [msg[i:i + 4000] for i in range(0, len(msg), 4000)]
    ok = True
    for chunk in chunks:
        chunk_sent = False
        for attempt in range(1, 3):
            try:
                r = requests.post(url, json={
                    "chat_id": TELEGRAM_CHAT_ID,
                    "text": chunk,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                }, timeout=15)
                if r.status_code == 200:
                    chunk_sent = True
                    break
                log.error("Telegram error %s: %s", r.status_code, r.text[:200])
            except Exception as e:
                log.error("Telegram send failed (attempt %d/2): %s", attempt, e)
        if not chunk_sent:
            ok = False
    return ok


# ---------------- SOURCES ----------------
UA = {"User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36"}


def get_stocktwits_trending():
    out = {}
    try:
        r = requests.get("https://api.stocktwits.com/api/2/trending/symbols.json",
                         headers=UA, timeout=15)
        if r.status_code == 200:
            for s in r.json().get("symbols", []):
                sym = s.get("symbol", "")
                if sym and "." not in sym:
                    out[sym] = s.get("watchlist_count", 0)
    except Exception as e:
        log.warning("Stocktwits trending failed: %s", e)
    return out


def get_yahoo_rss(symbol=None):
    items = []
    if symbol:
        url = "https://feeds.finance.yahoo.com/rss/2.0/headline?s=" + symbol + "&region=US&lang=en-US"
    else:
        url = "https://finance.yahoo.com/news/rssindex"
    try:
        r = requests.get(url, headers=UA, timeout=15)
        if r.status_code == 200:
            root = ET.fromstring(r.content)
            for item in root.iter("item"):
                title = item.findtext("title") or ""
                link = item.findtext("link") or ""
                pub = item.findtext("pubDate") or ""
                if title:
                    items.append({"title": html.unescape(title), "link": link,
                                  "published": pub, "source": "Yahoo"})
    except Exception as e:
        log.warning("Yahoo RSS failed (%s): %s", symbol or "general", e)
    return items


def get_finnhub_general_news():
    items = []
    if not FINNHUB_API_KEY:
        return items
    try:
        r = requests.get("https://finnhub.io/api/v1/news",
                         params={"category": "general", "token": FINNHUB_API_KEY}, timeout=15)
        if r.status_code == 200:
            for n in r.json()[:60]:
                items.append({
                    "title": n.get("headline", ""),
                    "link": n.get("url", ""),
                    "source": n.get("source", "Finnhub"),
                    "related": n.get("related", ""),
                })
    except Exception as e:
        log.warning("Finnhub news failed: %s", e)
    return items


def get_finnhub_company_news(symbol, days=2):
    items = []
    if not FINNHUB_API_KEY:
        return items
    today = datetime.now(timezone.utc).date()
    try:
        r = requests.get("https://finnhub.io/api/v1/company-news", params={
            "symbol": symbol,
            "from": (today - timedelta(days=days)).isoformat(),
            "to": today.isoformat(),
            "token": FINNHUB_API_KEY,
        }, timeout=15)
        if r.status_code == 200:
            for n in r.json()[:10]:
                items.append({
                    "title": n.get("headline", ""),
                    "link": n.get("url", ""),
                    "source": n.get("source", "Finnhub"),
                })
    except Exception:
        pass
    return items


def get_finnhub_quote(symbol):
    if not FINNHUB_API_KEY:
        return None
    try:
        r = requests.get("https://finnhub.io/api/v1/quote",
                         params={"symbol": symbol, "token": FINNHUB_API_KEY}, timeout=10)
        if r.status_code == 200:
            q = r.json()
            return {"price": q.get("c"), "pct": q.get("dp")}
    except Exception:
        pass
    return None


def extract_tickers(text, related=""):
    tickers = set()
    if related:
        for t in related.split(","):
            t = t.strip().upper()
            if t and t not in TICKER_BLACKLIST and 1 <= len(t) <= 5:
                tickers.add(t)
    for m in re.findall(r"\$([A-Za-z]{1,5})\b", text):
        t = m.upper()
        if t not in TICKER_BLACKLIST:
            tickers.add(t)
    for m in re.findall(r"\((?:NASDAQ|NYSE|AMEX|OTC)[:\s]+([A-Z]{1,5})\)", text, re.I):
        tickers.add(m.upper())
    # Press-release style: "(Nasdaq: ABCD)", "NYSE American: XYZ", "NASDAQ CM: ABCD".
    # Exchange name is case-insensitive; the ticker itself must be uppercase.
    for m in re.findall(r"(?i:\b(?:nasdaq|nyse(?: american| arca| mkt)?|amex))"
                        r"(?:\s*(?:CM|GM|GS))?\s*:\s*\"?([A-Z]{1,5})\b", text):
        if m not in TICKER_BLACKLIST:
            tickers.add(m)
    return tickers


# ---------------- PRESS WIRES + SEC (news-scanner upgrade) ----------------
# Small caps announce on these wires first; Yahoo/Finnhub general feeds lag
# or skip them entirely.
WIRE_FEEDS = [
    # GlobeNewswire blocks GitHub-hosted runners (HTTP 403) — not included.
    ("PR Newswire", "https://www.prnewswire.com/rss/news-releases-list.rss"),
    ("Business Wire", "https://feed.businesswire.com/rss/home/?rss=G1QFDERJXkJeEFtRWA=="),
]
WIRE_HEADERS = dict(UA, **{
    "Accept": "application/rss+xml, application/xml;q=0.9, */*;q=0.8",
    "Accept-Language": "en-US,en;q=0.9",
})


def _strip_tags(s):
    return html.unescape(re.sub(r"<[^>]+>", " ", s or "")).strip()


def parse_rss(content, source):
    items = []
    root = ET.fromstring(content)
    for item in root.iter("item"):
        title = _strip_tags(item.findtext("title"))
        if not title:
            continue
        desc = _strip_tags(item.findtext("description"))[:600]
        cats = " ".join((c.text or "") for c in item.findall("category"))
        items.append({
            "title": title,
            "link": (item.findtext("link") or "").strip(),
            "source": source,
            # extra text used only for ticker extraction, never for scoring
            "ticker_text": desc + " " + cats,
        })
    return items


def get_wire_news():
    items = []
    for name, url in WIRE_FEEDS:
        try:
            r = requests.get(url, headers=WIRE_HEADERS, timeout=15)
            if r.status_code == 200:
                got = parse_rss(r.content, name)
                items.extend(got)
                log.info("%s: %d items", name, len(got))
            else:
                log.warning("%s RSS HTTP %s", name, r.status_code)
        except Exception as e:
            log.warning("%s RSS failed: %s", name, e)
    return items


# 8-K item codes worth flagging. Points stack with keyword scoring.
SEC_8K_ITEMS = {
    "1.01": (7, "MATERIAL AGREEMENT"),
    "2.01": (9, "ACQUISITION CLOSED"),
    "1.03": (6, "BANKRUPTCY (warn)"),
    "3.01": (5, "LISTING NOTICE (warn)"),
    "3.02": (6, "UNREGISTERED SALE (warn)"),
}
SEC_FORMS = [("8-K", 0, None), ("6-K", 5, "6-K FILED"), ("424B", 7, "OFFERING FILED (warn)")]
_cik_map = None
SPAC_NAME = re.compile(r"\b(acquisition|merger|capital)\s+(corp|corporation|company|co)\b|\bspac\b", re.I)


def get_cik_ticker_map():
    global _cik_map
    if _cik_map is not None:
        return _cik_map
    _cik_map = {}
    try:
        r = requests.get("https://www.sec.gov/files/company_tickers.json",
                         headers=SEC_HEADERS, timeout=20)
        if r.status_code == 200:
            for row in r.json().values():
                _cik_map.setdefault(int(row["cik_str"]), row["ticker"].upper())
        else:
            log.warning("SEC ticker map HTTP %s (set SEC_USER_AGENT with a contact email if 403)", r.status_code)
    except Exception as e:
        log.warning("SEC ticker map failed: %s", e)
    return _cik_map


def parse_sec_atom(content, form, cik_map):
    ns = {"a": "http://www.w3.org/2005/Atom"}
    base_pts, base_label = next(((p, l) for f, p, l in SEC_FORMS if f == form), (0, None))
    items = []
    root = ET.fromstring(content)
    for entry in root.findall("a:entry", ns):
        title = (entry.findtext("a:title", default="", namespaces=ns) or "").strip()
        m = re.search(r"\((\d{6,10})\)", title)
        ticker = cik_map.get(int(m.group(1))) if m else None
        if not ticker:
            continue
        summary = _strip_tags(entry.findtext("a:summary", default="", namespaces=ns))
        link_el = entry.find("a:link", ns)
        pts, labels = (base_pts, [base_label]) if base_label else (0, [])
        for code, (p, label) in SEC_8K_ITEMS.items():
            if re.search(r"Item\s*" + re.escape(code) + r"\b", summary):
                pts += p
                labels.append(label)
        company = re.sub(r"^\S+\s*-\s*", "", title).split("(")[0].strip()
        if SPAC_NAME.search(company):
            continue  # blank-check shells: trust/extension filings, not catalysts
        items.append({
            "title": "SEC " + form + ": " + company,
            "link": link_el.get("href") if link_el is not None else "",
            "source": "SEC EDGAR",
            "tickers": {ticker},
            "sec_points": pts,
            "sec_labels": labels,
        })
    return items


def get_sec_filings():
    cik_map = get_cik_ticker_map()
    if not cik_map:
        return []
    items = []
    for form, _, _ in SEC_FORMS:
        url = ("https://www.sec.gov/cgi-bin/browse-edgar?action=getcurrent&type=" + form
               + "&company=&dateb=&owner=include&start=0&count=60&output=atom")
        try:
            r = requests.get(url, headers=SEC_HEADERS, timeout=20)
            if r.status_code == 200:
                got = parse_sec_atom(r.content, form, cik_map)
                items.extend(got)
                log.info("SEC %s: %d filings with tickers", form, len(got))
            else:
                log.warning("SEC %s feed HTTP %s", form, r.status_code)
        except Exception as e:
            log.warning("SEC %s feed failed: %s", form, e)
    return items


# ---------------- TICKER ENRICHMENT (TradingView scanner) ----------------
TV_COLUMNS = ["name", "exchange", "close", "change", "premarket_change",
              "relative_volume_10d_calc", "volume", "float_shares_outstanding",
              "market_cap_basic"]


def get_tv_snapshot(tickers):
    """Price/float/RVOL for listed US tickers. Falls back to Finnhub quote
    (price + % only) if the TradingView scanner is unreachable."""
    out = {}
    tickers = sorted(tickers)
    if not tickers:
        return out
    try:
        r = requests.post("https://scanner.tradingview.com/america/scan", json={
            "filter": [{"left": "name", "operation": "in_range", "right": tickers}],
            "markets": ["america"],
            "columns": TV_COLUMNS,
            "range": [0, 500],
        }, headers=UA, timeout=20)
        if r.status_code == 200:
            for row in r.json().get("data", []):
                d = dict(zip(TV_COLUMNS, row.get("d", [])))
                sym, exch = d.get("name"), (d.get("exchange") or "").upper()
                if not sym:
                    continue
                prev = out.get(sym)
                # Prefer the primary listed exchange over OTC/duplicate rows
                if prev is None or (exch in LISTED_EXCHANGES and prev["exchange"] not in LISTED_EXCHANGES):
                    d["exchange"] = exch
                    out[sym] = d
            return out
        log.warning("TradingView scanner HTTP %s", r.status_code)
    except Exception as e:
        log.warning("TradingView scanner failed: %s", e)
    for t in tickers[:30]:
        q = get_finnhub_quote(t)
        if q and q.get("price"):
            out[t] = {"name": t, "exchange": "", "close": q["price"], "change": q.get("pct")}
    return out


def classify(score, snap):
    """Return (should_alert, in_zone, moving, effective_score)."""
    if not snap:
        return score >= ANY_PRICE_MIN_SCORE, False, False, score
    exch = snap.get("exchange") or ""
    if exch and exch not in LISTED_EXCHANGES:
        return False, False, False, score  # OTC / not a listed US stock
    price = snap.get("close") or 0
    flt = snap.get("float_shares_outstanding")
    in_zone = ZONE_PRICE_MIN <= price <= ZONE_PRICE_MAX and (flt is None or flt <= ZONE_FLOAT_MAX)
    moving = ((snap.get("change") or 0) >= MOVING_CHANGE_PCT
              or (snap.get("premarket_change") or 0) >= MOVING_CHANGE_PCT
              or (snap.get("relative_volume_10d_calc") or 0) >= MOVING_RVOL)
    eff = score + (3 if in_zone and moving else 0)
    cap = snap.get("market_cap_basic")
    # Out of zone: a major catalyst only matters if the stock can actually
    # move on it (inside the $10B cap ceiling) or is already moving.
    big_ok = score >= ANY_PRICE_MIN_SCORE and (moving or cap is None or cap <= ANY_PRICE_MAX_CAP)
    alert = (in_zone and eff >= ZONE_MIN_SCORE) or big_ok
    return alert, in_zone, moving, eff


def _fmt_shares(n):
    if n is None:
        return "n/a"
    return "%.1fB" % (n / 1e9) if n >= 1e9 else "%.1fM" % (n / 1e6)


def format_news_alert(item, labels, ticker, snap, in_zone, moving):
    warn_only = labels and all("(warn)" in l for l in labels)
    head = "⚠️ <b>RISK / DILUTION</b>" if warn_only else "🚨 <b>BREAKING</b>"
    tag = (" 🔥 MOVING" if moving else "") + ("" if in_zone else " · outside $1-20/low-float zone")
    lines = [head + " — $" + html.escape(ticker) + tag, " · ".join(labels)]
    if snap and snap.get("close"):
        stats = "$" + format(snap["close"], ".2f")
        if snap.get("change") is not None:
            stats += " " + format(snap["change"], "+.1f") + "%"
        if snap.get("premarket_change"):
            stats += " (PM " + format(snap["premarket_change"], "+.1f") + "%)"
        if snap.get("relative_volume_10d_calc") is not None:
            stats += " · RVOL " + format(snap["relative_volume_10d_calc"], ".1f") + "x"
        if "float_shares_outstanding" in snap:
            stats += " · Float " + _fmt_shares(snap.get("float_shares_outstanding"))
        if "market_cap_basic" in snap:
            stats += " · Cap " + _fmt_shares(snap.get("market_cap_basic"))
        lines.append(stats)
    lines.append(html.escape(item["title"][:200]))
    lines.append(item.get("source", "") + " · " + item.get("link", ""))
    return "\n".join(lines)


# ---------------- BRIEF MODE ----------------
def run_brief():
    now_et = datetime.now(ZoneInfo("America/New_York"))
    is_sunday = now_et.weekday() == 6
    log.info("Building brief...")

    all_news = get_finnhub_general_news() + get_yahoo_rss()
    trending = get_stocktwits_trending()

    ticker_data = defaultdict(lambda: {"score": 0, "labels": set(), "headlines": [], "st_rank": 0})

    for item in all_news:
        s, labels = score_headline(item["title"])
        if s <= 0:
            continue
        tickers = extract_tickers(item["title"], item.get("related", ""))
        for t in tickers:
            d = ticker_data[t]
            d["score"] += s
            d["labels"].update(labels)
            if len(d["headlines"]) < 3:
                d["headlines"].append(item)

    for sym in list(trending.keys())[:15]:
        for item in get_finnhub_company_news(sym) + get_yahoo_rss(sym)[:5]:
            s, labels = score_headline(item["title"])
            if s > 0:
                d = ticker_data[sym]
                d["score"] += s
                d["labels"].update(labels)
                if len(d["headlines"]) < 3:
                    d["headlines"].append(item)
        if sym in ticker_data:
            ticker_data[sym]["score"] += 3
            ticker_data[sym]["st_rank"] = trending[sym]

    ranked = sorted(ticker_data.items(), key=lambda kv: kv[1]["score"], reverse=True)[:10]

    if not ranked:
        send_telegram("📰 <b>Catalyst Brief</b>\n\nNo strong catalysts found in overnight news. Quiet session setup.")
        return

    title = "🗓 <b>SUNDAY PRE-WEEK CATALYST BRIEF</b>" if is_sunday else "☀️ <b>MORNING CATALYST BRIEF — " + now_et.strftime("%a %b %d") + "</b>"
    lines = [title, ""]

    for i, (sym, d) in enumerate(ranked, 1):
        quote = get_finnhub_quote(sym)
        px = ""
        if quote and quote.get("price"):
            pct = quote.get("pct") or 0
            arrow = "🟢" if pct >= 0 else "🔴"
            px = " | $" + format(quote["price"], ".2f") + " " + arrow + format(pct, "+.1f") + "%"
        labels = " · ".join(sorted(d["labels"]))[:80]
        lines.append("<b>" + str(i) + ". $" + sym + "</b> (score " + str(d["score"]) + ")" + px)
        lines.append("   " + labels)
        for h in d["headlines"][:2]:
            lines.append("   • " + h["title"][:110])
        if d["st_rank"]:
            lines.append("   👀 Trending on Stocktwits")
        lines.append("")

    lines.append("⚠️ Scores are keyword-based — verify catalysts before trading.")
    send_telegram("\n".join(lines))
    log.info("Brief sent: %d tickers", len(ranked))


# ---------------- SCAN MODE ----------------
def current_et():
    # Real New York time (handles EST/EDT) — the old fixed UTC-4 offset ran
    # the window an hour early all winter, cutting off the last market hour.
    return datetime.now(ZoneInfo("America/New_York"))


def in_trading_window():
    if os.environ.get("GITHUB_EVENT_NAME") == "workflow_dispatch":
        return True  # manual runs are explicit intent — always execute
    t = current_et()
    return t.weekday() < 5 and MONITOR_START_HOUR_ET <= t.hour < MONITOR_END_HOUR_ET


def load_seen(path=SEEN_FILE):
    try:
        with open(path) as f:
            return set(json.load(f))
    except Exception:
        return set()


def save_seen(seen, path=SEEN_FILE):
    try:
        with open(path, "w") as f:
            json.dump(list(seen)[-2000:], f)
    except Exception as e:
        log.warning("Could not save seen file (%s): %s", path, e)


def scan_once():
    if not in_trading_window():
        log.info("Outside market window — skipping scan")
        return

    # Ordered dict so truncation drops the OLDEST keys (the old set-slice
    # dropped random ones, which could re-alert headlines still in a feed).
    try:
        with open(SEEN_FILE) as f:
            seen = dict.fromkeys(json.load(f))
    except Exception:
        seen = {}
    first_run = len(seen) == 0
    today_key = current_et().strftime("%Y-%m-%d")
    try:
        legacy = get_finnhub_general_news() + get_yahoo_rss()
        for it in legacy:
            it.setdefault("source", "Yahoo")
            it["feed"] = "legacy"
        wires = get_wire_news()
        for it in wires:
            it["feed"] = it["source"]
        sec = get_sec_filings()
        for it in sec:
            it["feed"] = "SEC"
        news = legacy + wires + sec

        # A feed seen for the first time is seeded silently, so adding a new
        # source doesn't flood Telegram with its whole backlog.
        new_feeds = {it["feed"] for it in news if "__seeded__:" + it["feed"] not in seen}

        candidates = []
        for item in news:
            key = item["title"][:120] + ("|" + item["link"] if item["feed"] == "SEC" else "")
            if key in seen:
                continue
            seen[key] = None
            # Dry runs evaluate everything so you can see what WOULD alert.
            if (first_run or item["feed"] in new_feeds) and not DRY_RUN:
                continue
            if item["feed"] == "SEC":
                # Score filings on form/item codes only — company names like
                # "XYZ Acquisition Corp" would otherwise trip the M&A keyword.
                s, labels = item.get("sec_points", 0), list(item.get("sec_labels", []))
            else:
                s, labels = score_headline(item["title"])
            if s <= 0:
                continue
            tickers = item.get("tickers") or extract_tickers(
                item["title"] + " " + item.get("ticker_text", ""), item.get("related", ""))
            candidates.append((item, s, labels, tickers))

        snaps = get_tv_snapshot({t for _, _, _, ts in candidates for t in ts})

        alerts = []
        for item, s, labels, tickers in candidates:
            if not tickers:
                # No ticker: keep the original rule for the legacy feeds only.
                # Wires are full of private-company deals with no stock to trade.
                if item["feed"] == "legacy" and s >= MIN_BREAKING_SCORE:
                    alerts.append((s, None, "🚨 <b>BREAKING</b> (" + " · ".join(labels) + ")\n—\n"
                                   + html.escape(item["title"][:200]) + "\n" + item.get("link", "")))
                continue
            for t in sorted(tickers):
                snap = snaps.get(t)
                ok, in_zone, moving, eff = classify(s, snap)
                if not ok:
                    continue
                # One alert per ticker+catalyst per day across all sources
                dedup = "T|" + t + "|" + today_key + "|" + ",".join(sorted(labels))
                if dedup in seen:
                    continue
                seen[dedup] = None
                alerts.append((eff, t, format_news_alert(item, labels, t, snap, in_zone, moving)))

        alerts.sort(key=lambda a: a[0], reverse=True)
        sent = sum(1 for _, _, msg in alerts[:8] if send_telegram(msg))
        log.info("Scan done: %d items, %d candidates, %d alerts, %d sent (new feeds seeded: %s)",
                 len(news), len(candidates), len(alerts), sent, ", ".join(sorted(new_feeds)) or "none")

        for f in {it["feed"] for it in news}:
            seen.pop("__seeded__:" + f, None)
            seen["__seeded__:" + f] = None  # keep markers at the newest end
        if not DRY_RUN:
            with open(SEEN_FILE, "w") as f:
                json.dump(list(seen)[-6000:], f)
    except Exception as e:
        log.error("Scan error: %s", e)


# ---------------- MOMENTUM SCREEN (TradingView; mode name "finviz" kept) ----------------
SCREEN_COLUMNS = ["name", "exchange", "close", "change", "volume",
                  "average_volume_30d_calc", "relative_volume_10d_calc",
                  "float_shares_outstanding", "market_cap_basic",
                  "premarket_close", "premarket_change", "premarket_volume"]


def is_premarket():
    t = current_et()
    return t.hour < 9 or (t.hour == 9 and t.minute < 30)


def get_screener(spec):
    """Run a screen on TradingView's scanner. Returns rows in the same shape
    the old Finviz export produced so alert/dashboard formatting is unchanged:
    price/change/rel_volume strings, volume raw, avg_volume in K, float and
    market_cap in millions.

    Premarket (before 9:30 ET) uses premarket price/% and premarket volume
    >=100K in place of RVOL/current volume, since the day's regular-session
    numbers are still yesterday's."""
    lo_p, hi_p = spec["price"]
    try:
        r = requests.post("https://scanner.tradingview.com/america/scan", json={
            "markets": ["america"],
            "symbols": {"query": {"types": []}},
            "filter": [
                {"left": "type", "operation": "equal", "right": "stock"},
                {"left": "exchange", "operation": "in_range", "right": ["NASDAQ", "NYSE", "AMEX"]},
                {"left": "market_cap_basic", "operation": "in_range", "right": list(spec["cap"])},
                {"left": "float_shares_outstanding", "operation": "in_range", "right": list(spec["float_"])},
                {"left": "average_volume_30d_calc", "operation": "greater", "right": spec["avg_vol"]},
                # loose price band server-side; exact check below uses PM price when relevant
                {"left": "close", "operation": "in_range", "right": [lo_p * 0.5, hi_p * 2]},
            ],
            "columns": SCREEN_COLUMNS,
            "sort": {"sortBy": "premarket_change" if is_premarket() else "change", "sortOrder": "desc"},
            "range": [0, 150],
        }, headers=UA, timeout=20)
        if r.status_code != 200:
            log.error("TradingView screener HTTP %s: %s", r.status_code, r.text[:200])
            return []
        raw = [dict(zip(SCREEN_COLUMNS, row.get("d", []))) for row in r.json().get("data", [])]
    except Exception as e:
        log.error("TradingView screener failed: %s", e)
        return []

    pm = is_premarket()
    rows = []
    for d in raw:
        if pm:
            price = d.get("premarket_close") or d.get("close") or 0
            chg = d.get("premarket_change") or 0
            vol = d.get("premarket_volume") or 0
            if vol < PREMARKET_MIN_VOL:
                continue
        else:
            price = d.get("close") or 0
            chg = d.get("change") or 0
            vol = d.get("volume") or 0
            if (d.get("relative_volume_10d_calc") or 0) < spec["rvol"] or vol < spec["cur_vol"]:
                continue
        if not (lo_p <= price <= hi_p) or chg < spec["change"]:
            continue
        rows.append({
            "ticker": d.get("name"),
            "price": "%.2f" % price,
            "change": "%+.2f%%" % chg + (" PM" if pm else ""),
            "rel_volume": "%.2f" % (d.get("relative_volume_10d_calc") or 0),
            "volume": str(int(vol)),
            "avg_volume": "%.2f" % ((d.get("average_volume_30d_calc") or 0) / 1000),
            "float": "%.2f" % ((d.get("float_shares_outstanding") or 0) / 1e6),
            "market_cap": "%.2f" % ((d.get("market_cap_basic") or 0) / 1e6),
        })
    log.info("Screen (%s): %d raw, %d matches", "premarket" if pm else "regular", len(raw), len(rows))
    return rows


def scan_finviz():
    if not in_trading_window():
        log.info("Outside market window — skipping Finviz screen")
        return

    seen = load_seen(FINVIZ_SEEN_FILE)
    today_key = current_et().strftime("%Y-%m-%d")
    try:
        rows = get_screener(MOMENTUM_SCREEN)
        sent = 0
        for row in rows[:10]:
            ticker = row.get("ticker")
            if not ticker:
                continue
            key = ticker + "|" + today_key
            if key in seen:
                continue
            msg = (
                "🎯 <b>MOMENTUM SCREEN</b> — RVOL>3x, float 1M-30M, day perf >5%\n"
                "$" + ticker + " | $" + str(row.get("price", "n/a"))
                + " (" + str(row.get("change", "n/a")) + ")\n"
                "RVOL: " + str(row.get("rel_volume", "n/a"))
                + " · Vol: " + format_raw_count(row.get("volume", "n/a"))
                + " · Avg Vol: " + format_avg_vol(row.get("avg_volume", "n/a")) + "\n"
                "Float: " + format_millions(row.get("float", "n/a"))
                + " · Mkt Cap: " + format_millions(row.get("market_cap", "n/a"))
            )
            # Only mark as seen once the alert actually sends — a failed/timed-out
            # send must not permanently suppress that ticker for the trading day.
            if send_telegram(msg):
                seen.add(key)
                sent += 1
        log.info("Finviz screen done: %d matches, %d new alerts", len(rows), sent)
        save_seen(seen, FINVIZ_SEEN_FILE)
    except Exception as e:
        log.error("Finviz scan error: %s", e)


# ---------------- LIVE DASHBOARD ----------------
def format_avg_vol(value):
    # Finviz's export gives this column pre-divided by 1,000 (matching the
    # "524.52K" style shown on-site) but without the K suffix — add it back.
    try:
        float(value)
        return str(value) + "K"
    except (TypeError, ValueError):
        return str(value)


def format_raw_count(value):
    # Volume comes as a bare share count (e.g. "3393445") — scale to K/M/B.
    try:
        n = float(str(value).replace(",", ""))
    except (TypeError, ValueError):
        return str(value)
    if n >= 1_000_000_000:
        return "%.2fB" % (n / 1_000_000_000)
    if n >= 1_000_000:
        return "%.2fM" % (n / 1_000_000)
    if n >= 1_000:
        return "%.2fK" % (n / 1_000)
    return "%.0f" % n


def format_millions(value):
    # Float and Market Cap come pre-expressed in millions (e.g. "336.78" =
    # $336.78M) — bump to B above 1000 and add the missing suffix.
    try:
        n = float(value)
    except (TypeError, ValueError):
        return str(value)
    if n >= 1000:
        return "%.2fB" % (n / 1000)
    return "%.2fM" % n


def render_dashboard_html(rows, generated_at):
    cells = []
    for r in rows:
        cells.append(
            "<tr><td>$" + html.escape(str(r.get("ticker", "n/a"))) + "</td>"
            "<td>" + html.escape(str(r.get("price", "n/a"))) + "</td>"
            "<td>" + html.escape(str(r.get("change", "n/a"))) + "</td>"
            "<td>" + html.escape(str(r.get("rel_volume", "n/a"))) + "</td>"
            "<td>" + html.escape(format_raw_count(r.get("volume", "n/a"))) + "</td>"
            "<td>" + html.escape(format_avg_vol(r.get("avg_volume", "n/a"))) + "</td>"
            "<td>" + html.escape(format_millions(r.get("float", "n/a"))) + "</td>"
            "<td>" + html.escape(format_millions(r.get("market_cap", "n/a"))) + "</td></tr>"
        )
    rows_html = "\n".join(cells) if cells else "<tr><td colspan='8'>No matches right now.</td></tr>"
    return """<!doctype html>
<html><head><meta charset="utf-8">
<meta http-equiv="refresh" content="300">
<title>Momentum Dashboard</title>
<style>
body{font-family:-apple-system,Arial,sans-serif;background:#0a1628;color:#dfe8f5;padding:24px}
h1{color:#f0f5fc}
table{border-collapse:collapse;width:100%;max-width:960px}
th,td{padding:10px 14px;text-align:left;border-bottom:1px solid #1e3252}
th{background:#132b4d;color:#8fc1f0;font-weight:600;letter-spacing:.02em}
td{background:#0d1f38}
tr:hover td{background:#152c4d}
.meta{color:#7a93b8;margin-bottom:16px}
</style></head>
<body>
<h1>Momentum Screener Dashboard</h1>
<div class="meta">Filter: cap $2M-$10B · price $1-$20 · RVOL&gt;3x · avg vol&gt;300K · float 1M-30M · change &ge;15% (premarket: PM change &ge;15%, PM vol &ge;100K) · data: TradingView<br>
Last updated: """ + html.escape(generated_at) + """ · refreshes every 5 minutes</div>
<table>
<tr><th>Ticker</th><th>Price</th><th>Change</th><th>RVOL</th><th>Volume</th><th>Avg Vol</th><th>Float</th><th>Mkt Cap</th></tr>
""" + rows_html + """
</table>
</body></html>
"""


def run_dashboard():
    if not in_trading_window():
        log.info("Outside market window — skipping dashboard")
        return
    seen = load_seen(DASHBOARD_SEEN_FILE)
    today_key = current_et().strftime("%Y-%m-%d")
    rows = get_screener(DASHBOARD_SCREEN)

    os.makedirs(os.path.dirname(DASHBOARD_HTML_PATH), exist_ok=True)
    generated_at = current_et().strftime("%a %b %d, %Y %I:%M:%S %p ET")
    if not DRY_RUN:
        with open(DASHBOARD_HTML_PATH, "w") as f:
            f.write(render_dashboard_html(rows, generated_at))
    log.info("Dashboard written: %d rows", len(rows))

    sent = 0
    for row in rows[:10]:
        ticker = row.get("ticker")
        if not ticker:
            continue
        key = ticker + "|" + today_key
        if key in seen:
            continue
        msg = (
            "📊 <b>DASHBOARD MATCH</b> — cap $2M-$10B, RVOL>3x, float 1M-30M, change>=15%\n"
            "$" + ticker + " | $" + str(row.get("price", "n/a"))
            + " (" + str(row.get("change", "n/a")) + ")\n"
            "RVOL: " + str(row.get("rel_volume", "n/a"))
            + " · Vol: " + format_raw_count(row.get("volume", "n/a"))
            + " · Avg Vol: " + format_avg_vol(row.get("avg_volume", "n/a")) + "\n"
            "Float: " + format_millions(row.get("float", "n/a"))
            + " · Mkt Cap: " + format_millions(row.get("market_cap", "n/a"))
        )
        if send_telegram(msg):
            seen.add(key)
            sent += 1
    log.info("Dashboard scan done: %d matches, %d new alerts", len(rows), sent)
    if not DRY_RUN:
        save_seen(seen, DASHBOARD_SEEN_FILE)


# ---------------- SESSION LOOP (session.yml) ----------------
# GitHub drops most */5 cron runs, so session.yml starts one long-running job
# that loops scan + dashboard every 5 min itself. These helpers are called
# from that loop's shell script.
def window_status():
    """open / before / closed — real ET clock, ignores the manual-run bypass."""
    t = current_et()
    if t.weekday() >= 5 or t.hour >= MONITOR_END_HOUR_ET:
        return "closed"
    if t.hour < MONITOR_START_HOUR_ET:
        return "before"
    return "open"


def load_session_state():
    try:
        with open(SESSION_STATE_FILE) as f:
            return json.load(f)
    except Exception:
        return {}


def save_session_state(st):
    if DRY_RUN:
        return
    with open(SESSION_STATE_FILE, "w") as f:
        json.dump(st, f)


def session_start():
    """First scan of the day -> heartbeat; loud warning if it started late."""
    t = current_et()
    today = t.strftime("%Y-%m-%d")
    st = load_session_state()
    if st.get("date") == today:
        log.info("Session already announced today (first start %s ET)", st.get("first_start"))
        return
    stamp = t.strftime("%I:%M %p ET").lstrip("0")
    if (t.hour, t.minute) > LATE_AFTER_ET:
        msg = ("🚨 <b>SCANNER STARTED LATE</b> — first scan today at " + stamp
               + " (should be 4:00 AM ET). News/momentum alerts before this were missed.\n"
               "Now running every 5 min until 4:00 PM ET.")
    else:
        msg = ("🟢 <b>Scanner live</b> — " + t.strftime("%a %b %d") + ", " + stamp
               + "\nNews scan + dashboard every 5 min until 4:00 PM ET.\n"
               "No 🟢 by 4:30 AM ET = scanner is down.")
    send_telegram(msg)
    save_session_state({"date": today, "first_start": t.strftime("%H:%M"), "brief_sent": False})


def session_brief():
    """Morning brief once per day, sent by the loop (brief.yml cron was arriving hours late)."""
    t = current_et()
    st = load_session_state()
    if st.get("date") != t.strftime("%Y-%m-%d") or st.get("brief_sent"):
        return
    if (t.hour, t.minute) < BRIEF_AT_ET or t.hour >= 12:
        return
    st["brief_sent"] = True
    save_session_state(st)  # mark first so a crash mid-brief can't spam repeats
    run_brief()


def run_monitor():
    while True:
        scan_once()
        time.sleep(MONITOR_INTERVAL_SEC)


def test_telegram_connectivity():
    start = time.time()
    ok = send_telegram("🔧 Connectivity test from GitHub Actions runner (" + current_et().strftime("%Y-%m-%d %H:%M:%S ET") + ")")
    log.info("Telegram connectivity test: %s (%.1fs)", "OK" if ok else "FAILED", time.time() - start)


def test_fake_alerts():
    # Fake data only — no Finviz call, no seen-cache writes. Pure format preview.
    fake_rows = [
        {"ticker": "TESTA", "price": "4.20", "change": "+32.5%", "rel_volume": "5.1",
         "volume": "2450000", "avg_volume": "480.00", "float": "8.50", "market_cap": "42.00"},
        {"ticker": "TESTB", "price": "12.75", "change": "+18.9%", "rel_volume": "3.8",
         "volume": "1875000", "avg_volume": "620.00", "float": "15.20", "market_cap": "310.50"},
    ]
    sent = 0
    for row in fake_rows:
        msg = (
            "🧪 <b>TEST ALERT — fake data, not a real signal</b>\n"
            "$" + row["ticker"] + " | $" + row["price"] + " (" + row["change"] + ")\n"
            "RVOL: " + row["rel_volume"]
            + " · Vol: " + format_raw_count(row["volume"])
            + " · Avg Vol: " + format_avg_vol(row["avg_volume"]) + "\n"
            "Float: " + format_millions(row["float"])
            + " · Mkt Cap: " + format_millions(row["market_cap"])
        )
        if send_telegram(msg):
            sent += 1
    log.info("Fake alert test done: %d/%d sent", sent, len(fake_rows))


# ---------------- ENTRY ----------------
if __name__ == "__main__":
    mode = sys.argv[1] if len(sys.argv) > 1 else "brief"
    if mode == "monitor":
        run_monitor()
    elif mode == "scan":
        scan_once()
    elif mode == "finviz":
        scan_finviz()
    elif mode == "dashboard":
        run_dashboard()
    elif mode == "window":
        status = window_status()
        print(status)
        sys.exit({"open": 0, "before": 1}.get(status, 2))
    elif mode == "session-start":
        session_start()
    elif mode == "session-brief":
        session_brief()
    elif mode == "alert":
        sys.exit(0 if send_telegram(" ".join(sys.argv[2:])) else 1)
    elif mode == "test-telegram":
        test_telegram_connectivity()
    elif mode == "test-alerts":
        test_fake_alerts()
    else:
        run_brief()
