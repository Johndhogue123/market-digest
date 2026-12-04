"""Market digest: scans the S&P 500 plus a list of ETFs with Alpaca's free
market data, finds unusual moves and big swingers, attaches headlines, and
writes docs/data.json for the web page in docs/index.html.

Runs every 15 minutes in GitHub Actions from the open until an hour after the close. Needs two environment variables:
ALPACA_KEY_ID and ALPACA_SECRET_KEY (paper account keys are fine). Optional:
FINNHUB_KEY (free key from finnhub.io) adds earnings tags; without it they are skipped.

    python digest.py            # real run (only during market hours)
    python digest.py --force    # run even if the market is closed
    python digest.py --demo     # fake data, no keys needed, for previewing the page
"""

import csv
import json
import os
import random
import statistics
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

ROOT = os.path.dirname(os.path.abspath(__file__))
OUT = os.path.join(ROOT, "docs", "data.json")
PREMARKET_OUT = os.path.join(ROOT, "docs", "premarket.json")
# Per-symbol normals for the near-live worker in worker/, which only fetches today's prices.
BASELINE_OUT = os.path.join(ROOT, "docs", "baseline.json")
# Recent headlines about universe stocks; the page picks the ones for tickers it is showing.
NEWS_OUT = os.path.join(ROOT, "docs", "news.json")
# Today's 5-minute closes for the symbols on the page, drawn as little sparklines next to each % change.
SPARK_OUT = os.path.join(ROOT, "docs", "spark.json")
# S&P names reporting today and over the next few days, for the page's Earnings strip.
EARNINGS_OUT = os.path.join(ROOT, "docs", "earnings.json")
# Is today a trading day, its hours, and the next session; lets the page show "Market closed" on holidays too.
MARKET_OUT = os.path.join(ROOT, "docs", "market.json")
# Simulated ("paper") trades logged from the Unusual moves list. No orders are sent anywhere.
PAPER_OUT = os.path.join(ROOT, "docs", "paper.json")
DATA_URL = "https://data.alpaca.markets"
TRADING_URL = "https://paper-api.alpaca.markets"
ET = ZoneInfo("America/New_York")

# Tuning. A stock's "normal move" is its average absolute daily % change over
# the last LOOKBACK trading days.
LOOKBACK = 20
LONG_LOOKBACK = 60       # ...or over this many days if that is bigger
UNUSUAL_RATIO = 2.5      # today's move must be this many times its normal move
UNUSUAL_MIN_PCT = 1.5    # ...and at least this big in absolute %
UNUSUAL_STAY_RATIO = 2.0 # once listed today, a stock stays until its move falls below this many times normal...
UNUSUAL_STAY_MIN_PCT = 1.2  # ...or below this absolute % (stops names flickering on and off near the entry bar)
SECTOR_MIN_PEERS = 5     # a sector average needs at least this many other stocks trading
SWINGER_NORMAL = 2.5     # a stock whose normal move is at least this % is a "swinger"
BIGGER_THAN_USUAL = 1.8  # swinger tag threshold
LIST_SIZE = 25
PAPER_STAKE = 1000        # dollars per simulated trade
PAPER_MAX_OPEN = 5        # open trades allowed per strategy at once
PAPER_STOP = 3.0          # % against the trade that closes it
PAPER_TARGET = 6.0        # % in favour that closes it
PAPER_CUTOFF_MIN = 30     # no new trades in the last half hour of the session
PAPER_KEEP = 600          # closed trades kept in the file
NEWS_PER_SYMBOL = 3
NEWS_LOOKBACK_H = 72      # was 36h: weekends/holidays left most names empty
NEWS_CHUNK = 4            # symbols per news request (was 10: busy names crowded out the 50-article cap)
NEWS_PAGES = 6             # pages of 50 recent headlines scanned for the combined news strip
PREMARKET_START_MIN = 150  # pre-market scans begin this many minutes before the open (7:00am ET)
GAP_MIN_PCT = 1.0          # pre-market gap lists need at least this % vs yesterday's close...
MOVER_COUNT = 5           # when nothing clears the gap bar, still show this many biggest pre-market movers
GAP_MIN_RATIO = 1.5        # ...and this many times the stock's normal daily move
NEAR_52W_PCT = 3.0         # within this % of the 52-week high or low earns a "Near 52w" tag
STREAK_MIN = 3             # this many days in a row the same way earns a "3-day slide/run" tag
TREND_TAIL = 6             # recent closes kept in baseline.json so the worker can work out streaks
RANK_BOOST = 1.25          # unusual moves with a streak or a 52-week extreme sort a little higher
AFTER_HOURS_MIN = 60      # keep scanning this long after the close (to 5pm ET, about when IEX stops trading)
MIN_COVERAGE = 0.8         # a scan needs snapshots and history for this share of the universe, or it is not published
ABSURD_PCT = 60.0          # a day move bigger than this counts as a suspect row...
MAX_BAD_ROWS_FRAC = 0.02   # ...and more than this share of suspect rows blocks the publish
THIN_SHARES = 2000         # under this many IEX shares traded pre-market, flag the price as thin


# ---------- universe ----------

def load_universe():
    names, groups = {}, {}
    with open(os.path.join(ROOT, "data", "sp500.csv"), newline="") as f:
        for r in csv.DictReader(f):
            s = r["Symbol"].strip().upper()
            names[s] = r["Security"].strip()
            groups[s] = r["GICS Sector"].strip()
    etfs = []
    with open(os.path.join(ROOT, "data", "etfs.csv"), newline="") as f:
        for r in csv.DictReader(f):
            s = r["symbol"].strip().upper()
            names[s] = r["name"].strip()
            groups[s] = "ETF: " + r["group"].strip()
            etfs.append(s)
    return names, groups, etfs


# ---------- alpaca ----------

def get(base, path, params):
    url = base + path + "?" + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={
        "APCA-API-KEY-ID": os.environ["ALPACA_KEY_ID"],
        "APCA-API-SECRET-KEY": os.environ["ALPACA_SECRET_KEY"],
        "Accept": "application/json",
    })
    with urllib.request.urlopen(req, timeout=30) as resp:
        return json.load(resp)


def write_json(path, obj):
    """Write via a temp file and rename, so a crash mid-write never leaves a half-written file."""
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(obj, f, separators=(",", ":"))
    os.replace(tmp, path)


class BadData(Exception):
    """The fetched data looks wrong; keep publishing the previous good files."""


def validate_scan(symbols, snaps, closes, rows=None):
    """Refuse to publish when Alpaca's reply is clearly broken (partial, empty or nonsense), so one bad
    fetch can't overwrite good data. Thresholds are loose on purpose: a thin early-open scan must pass."""
    n = len(symbols)
    if len(snaps) < MIN_COVERAGE * n:
        raise BadData(f"only {len(snaps)} of {n} snapshots came back")
    if closes is not None and len(closes) < MIN_COVERAGE * n:
        raise BadData(f"daily history for only {len(closes)} of {n} symbols")
    if rows is not None and rows:
        bad = [r["symbol"] for r in rows if not (r["price"] > 0 and r["prev"] > 0) or abs(r["pct"]) > ABSURD_PCT]
        if len(bad) > MAX_BAD_ROWS_FRAC * len(rows):
            raise BadData(f"{len(bad)} of {len(rows)} rows have impossible prices or moves (e.g. {bad[:3]})")


def chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i:i + n]


def calendar_days(today):
    """Trading days from today through the next ten calendar days (today is absent on weekends and holidays)."""
    end = (datetime.fromisoformat(today) + timedelta(days=10)).date().isoformat()
    return sorted(get(TRADING_URL, "/v2/calendar", {"start": today, "end": end}), key=lambda d: d["date"])


def market_hours(today, days):
    """Today's (open, close) as ET datetimes, or None on a market holiday."""
    if not days or days[0]["date"] != today:
        return None
    d = days[0]
    at = lambda hm: datetime.fromisoformat(f"{d['date']}T{hm}").replace(tzinfo=ET)
    return at(d["open"]), at(d["close"])


def market_status(today, days):
    """What the page needs to show a clean closed state: whether today trades, its hours, and the next session."""
    hours = market_hours(today, days)
    nxt = next((d for d in days if d["date"] > today), None)
    return {"date": today, "closed": hours is None,
            "open": hours[0].isoformat(timespec="minutes") if hours else None,
            "close": hours[1].isoformat(timespec="minutes") if hours else None,
            "next": ({"date": nxt["date"], "open": nxt["open"]} if nxt else None)}


def fetch_snapshots(symbols):
    out = {}
    for part in chunks(symbols, 100):
        res = get(DATA_URL, "/v2/stocks/snapshots", {"symbols": ",".join(part), "feed": "iex"})
        out.update(res)
    return out


def fetch_daily_history(symbols, today):
    """Daily closes and volumes per symbol, oldest first, excluding today, plus each symbol's
    (high, low) over the last year for the 52-week range."""
    start = (datetime.fromisoformat(today) - timedelta(days=370)).date().isoformat()
    closes, volumes, ranges = {}, {}, {}
    for part in chunks(symbols, 100):
        token = None
        while True:
            params = {"symbols": ",".join(part), "timeframe": "1Day", "start": start,
                      "end": today, "feed": "iex", "adjustment": "split", "limit": 10000}
            if token:
                params["page_token"] = token
            res = get(DATA_URL, "/v2/stocks/bars", params)
            for sym, bars in (res.get("bars") or {}).items():
                for b in bars:
                    if b["t"][:10] < today:
                        closes.setdefault(sym, []).append(b["c"])
                        volumes.setdefault(sym, []).append(b["v"])
                        hi, lo = ranges.get(sym, (b["h"], b["l"]))
                        ranges[sym] = (max(hi, b["h"]), min(lo, b["l"]))
            token = res.get("next_page_token")
            if not token:
                break
    return closes, volumes, ranges


def fetch_news(symbols):
    """Latest headlines per symbol. Articles about one or two companies rank
    ahead of market roundups that tag dozens of tickers."""
    since = (datetime.now(timezone.utc) - timedelta(hours=NEWS_LOOKBACK_H)).strftime("%Y-%m-%dT%H:%M:%SZ")
    wanted = set(symbols)
    found = {s: {} for s in symbols}
    for part in chunks(list(symbols), NEWS_CHUNK):
        token, arts = None, []
        for _ in range(2):  # a busy chunk can exceed one page; the old single page starved quiet names
            params = {"symbols": ",".join(part), "start": since, "limit": 50, "sort": "desc"}
            if token:
                params["page_token"] = token
            res = get(DATA_URL, "/v1beta1/news", params)
            arts += res.get("news", [])
            token = res.get("next_page_token")
            if not token:
                break
        for a in arts:
            tagged = a.get("symbols", [])
            item = {"headline": a.get("headline", ""), "url": a.get("url", ""),
                    "source": a.get("source", ""), "time": a.get("created_at", ""),
                    "summary": (a.get("summary") or "")[:280], "focus": len(tagged)}
            for s in tagged:
                if s in wanted and item["url"]:
                    found[s].setdefault(item["url"], item)
    by_sym = {}
    for s, items in found.items():
        ranked = sorted(items.values(), key=lambda x: x["time"], reverse=True)
        ranked.sort(key=lambda x: x["focus"] > 3)  # stable: focused first, newest within each
        by_sym[s] = ranked[:NEWS_PER_SYMBOL]
    return by_sym


def write_news(symbols, now_et):
    """Recent headlines tagged with S&P 500 / ETF tickers, for the page's combined news strip.
    The page filters by what is on screen (movers, gaps, the browser-side watchlist), so this
    keeps a pool rather than choosing tickers. Roundups tagging many tickers are skipped."""
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).strftime("%Y-%m-%dT%H:%M:%SZ")
    wanted, items, token = set(symbols), {}, None
    try:
        for _ in range(NEWS_PAGES):
            params = {"start": since, "limit": 50, "sort": "desc"}
            if token:
                params["page_token"] = token
            res = get(DATA_URL, "/v1beta1/news", params)
            for a in res.get("news", []):
                tagged = a.get("symbols", [])
                syms = [t for t in tagged if t in wanted]
                if syms and len(tagged) <= 3 and a.get("url"):
                    items.setdefault(a["url"], {"h": a.get("headline", ""), "u": a["url"], "src": a.get("source", ""),
                                               "t": a.get("created_at", ""), "s": syms})
            token = res.get("next_page_token")
            if not token:
                break
    except Exception as e:
        print(f"News pool failed, skipping: {e}")
        return
    write_json(NEWS_OUT, {"generated": now_et.isoformat(timespec="minutes"), "news": list(items.values())})
    print(f"Wrote {NEWS_OUT}: {len(items)} headlines.")


def fetch_earnings(symbols, today):
    """Tag text per symbol for companies reporting today or who reported after the
    close on a recent day, from Finnhub's free earnings calendar. Returns {} without
    a key or if the lookup fails, so the rest of the digest never depends on it."""
    key = os.environ.get("FINNHUB_KEY")
    if not key:
        return {}
    start = (datetime.fromisoformat(today) - timedelta(days=3)).date().isoformat()
    url = "https://finnhub.io/api/v1/calendar/earnings?" + urllib.parse.urlencode(
        {"from": start, "to": today, "token": key})
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            events = json.load(resp).get("earningsCalendar") or []
    except Exception as e:
        print(f"Earnings lookup failed, skipping tags: {e}")
        return {}
    wanted, tags = set(symbols), {}
    for e in events:
        sym, date, hour = e.get("symbol"), e.get("date"), e.get("hour")
        if sym not in wanted:
            continue
        if date == today:
            tags[sym] = ("Reported today" if hour == "bmo"
                         else "Earnings after close" if hour == "amc" else "Earnings today")
        elif date < today and hour == "amc" and sym not in tags:
            tags[sym] = "Reported after close"
        elif date < today and hour == "bmo" and sym not in tags:
            tags[sym] = "Reported " + date[5:]
    return tags


def write_earnings_strip(names, volumes, today, now_et):
    """Companies reporting today or on the next day with a report, biggest (by average volume) first.
    Best effort: no key or a failed lookup leaves the old file."""
    key = os.environ.get("FINNHUB_KEY")
    if not key:
        return
    end = (datetime.fromisoformat(today) + timedelta(days=5)).date().isoformat()
    url = "https://finnhub.io/api/v1/calendar/earnings?" + urllib.parse.urlencode({"from": today, "to": end, "token": key})
    try:
        with urllib.request.urlopen(url, timeout=30) as resp:
            events = json.load(resp).get("earningsCalendar") or []
    except Exception as e:  # noqa: BLE001
        print(f"Earnings strip skipped: {e}")
        return
    items = [e for e in events if e.get("symbol") in names and e.get("date")]
    dates = sorted({e["date"] for e in items})[:2]  # today (if any) and the next reporting day
    size = lambda s: avg_volume(volumes.get(s, [])) or 0
    out = []
    for d in dates:
        day = sorted((e for e in items if e["date"] == d), key=lambda e: -size(e["symbol"]))[:14]
        out += [{"s": e["symbol"], "n": names[e["symbol"]], "d": d, "h": e.get("hour") or ""} for e in day]
    write_json(EARNINGS_OUT, {"generated": now_et.isoformat(timespec="minutes"), "items": out})
    print(f"Wrote {EARNINGS_OUT}: {len(out)} reports.")


# ---------- analysis ----------

def mean_move(closes, days):
    c = closes[-(days + 1):]
    moves = [abs(b - a) / a * 100 for a, b in zip(c, c[1:]) if a > 0]
    return statistics.mean(moves) if len(moves) >= 5 else None


def normal_move(closes):
    """Average daily move over the last month, or the last three months if that is bigger, so a
    stock that has been unusually sleepy doesn't flag on an ordinary day."""
    month, quarter = mean_move(closes, LOOKBACK), mean_move(closes, LONG_LOOKBACK)
    return max(month, quarter) if month and quarter else month


def avg_volume(volumes):
    v = volumes[-LOOKBACK:]
    return statistics.mean(v) if len(v) >= 5 else None


def trend(price, high, low, tail, range52):
    """Multi-day context for one stock: where it sits in its 52-week range, and how many days in a
    row it has moved the same way (today counts, using the live price). tail is recent closes,
    oldest first, excluding today. Mirrored in worker/worker.js."""
    out = {"streak": 0, "chg3": None, "w52": None, "near52": None}
    path = list(tail[-TREND_TAIL:]) + [price]
    if len(path) >= 4 and path[-4] > 0:
        out["chg3"] = round((price - path[-4]) / path[-4] * 100, 1)
    for a, b in zip(reversed(path[:-1]), reversed(path[1:])):
        step = 1 if b > a else -1 if b < a else 0
        if not step or (out["streak"] and step != (1 if out["streak"] > 0 else -1)):
            break
        out["streak"] += step
    if range52:
        hi, lo = max(range52[0], high), min(range52[1], low)
        if hi > lo:
            out["w52"] = [round(lo, 4), round(hi, 4)]
            if (hi - price) / hi * 100 <= NEAR_52W_PCT:
                out["near52"] = "high"
            elif (price - lo) / lo * 100 <= NEAR_52W_PCT:
                out["near52"] = "low"
    return out


def rank_score(r):
    """Unusual-move sort key: the ratio, nudged up when multi-day context backs it up."""
    return r["ratio"] * (RANK_BOOST if r.get("near52") or abs(r.get("streak") or 0) >= STREAK_MIN else 1)


def session_fraction(now_et):
    """Roughly how much of a normal day's volume has traded by now. Volume is heavy
    near the open, so this rises faster than the clock (about 17% after 30 minutes,
    60% by midday)."""
    open_ = now_et.replace(hour=9, minute=30, second=0, microsecond=0)
    elapsed = (now_et - open_).total_seconds() / 60 / 390
    return min(1.0, max(0.03, elapsed)) ** 0.7


def rel_volume(volume, avg, frac):
    """Today's volume against what a normal day would have traded by now."""
    return round(volume / (avg * frac), 1) if avg else None


def fade_read(price, high, low, prev):
    """Same rules as the original Outlier Board."""
    if not (high > low and prev > 0):
        return None
    peak_up = (high - prev) / prev
    peak_dn = (low - prev) / prev
    now = (price - prev) / prev
    posn = (price - low) / (high - low)
    pct = lambda x: f"{x * 100:+.1f}%"
    if peak_up >= 0.03 and high > prev and (high - price) / (high - prev) >= 0.4:
        gave = min(round((high - price) / (high - prev) * 100), 100)
        return {"kind": "fade", "title": "Spike and fade",
                "text": f"Peaked {pct(peak_up)}, now {pct(now)}. Gave back {gave}% of the gain."}
    if peak_dn <= -0.03 and prev > low and (price - low) / (prev - low) >= 0.4:
        back = min(round((price - low) / (prev - low) * 100), 100)
        return {"kind": "recover", "title": "Dip and recover",
                "text": f"Fell as far as {pct(peak_dn)}, now {pct(now)}. Recovered {back}% of the drop."}
    if posn <= 0.15 and abs(now) >= 0.015:
        return {"kind": "low", "title": "Near the low", "text": "Trading at the bottom of today's range."}
    if posn >= 0.85 and abs(now) >= 0.015:
        return {"kind": "high", "title": "Near the high", "text": "Trading at the top of today's range."}
    return None


def build_rows(snaps, closes, volumes, ranges, names, groups, today, frac, earnings, close=None):
    rows = []
    for sym, s in snaps.items():
        try:
            day, prevbar = s["dailyBar"], s["prevDailyBar"]
            price = (s.get("latestTrade") or {}).get("p") or day["c"]
        except (KeyError, TypeError):
            continue
        if day["t"][:10] != today:  # no trades yet today
            continue
        prev = prevbar["c"]
        if not prev:
            continue
        pct = (price - prev) / prev * 100
        # After the close: move since today's regular-session close, from trades printed after 4pm.
        ah = None
        lt = s.get("latestTrade") or {}
        if close and lt.get("t") and day["c"]:
            when = datetime.fromisoformat(lt["t"].replace("Z", "+00:00")).astimezone(ET)
            if when > close:
                ah = round((price - day["c"]) / day["c"] * 100, 2)
        nm = normal_move(closes.get(sym, []))
        av = avg_volume(volumes.get(sym, []))
        rows.append({
            "symbol": sym, "name": names.get(sym, ""), "group": groups.get(sym, ""),
            "price": round(price, 4), "prev": prev, "open": day["o"], "high": day["h"], "low": day["l"],
            "pct": round(pct, 2), "normal": round(nm, 2) if nm else None,
            "ratio": round(abs(pct) / nm, 1) if nm else None,
            "volume": day["v"], "rvol": rel_volume(day["v"], av, frac),
            "read": fade_read(price, day["h"], day["l"], prev),
            "earn": earnings.get(sym), "ah": ah,
            **trend(price, day["h"], day["l"], closes.get(sym, []), ranges.get(sym)),
        })
    return rows


def add_sector_ref(rows):
    """Tag each row with how its sector (or the S&P, for ETFs) is moving: ref = [label, pct, tooltip] or None.
    Stocks: mean % change of the other S&P 500 stocks in the same GICS sector. ETFs: SPY (not for SPY itself
    or leveraged funds). Mirrors sectorRefs() in worker/worker.js."""
    by = {}
    for r in rows:
        if r.get("group") and not r["group"].startswith("ETF:"):
            by.setdefault(r["group"], []).append(r)
    spy = next((r for r in rows if r["symbol"] == "SPY"), None)
    for r in rows:
        r["ref"] = None
        g = r.get("group") or ""
        if g.startswith("ETF:"):
            if spy and r is not spy and g != "ETF: Leveraged":
                r["ref"] = ["S&P", round(spy["pct"], 2), f"S&P 500 (SPY) is {spy['pct']:+.2f}% today"]
            continue
        peers = [x["pct"] for x in by.get(g, []) if x is not r]
        if len(peers) >= SECTOR_MIN_PEERS:
            avg = sum(peers) / len(peers)
            r["ref"] = ["sector", round(avg, 2), f"{g} sector average {avg:+.2f}% ({len(peers)} other S&P 500 stocks)"]


def is_unusual(r, was_listed):
    """Enter at UNUSUAL_RATIO and UNUSUAL_MIN_PCT; once listed today, stay until the lower bars are missed."""
    ratio, pct = r["ratio"], abs(r["pct"])
    if not ratio:
        return False
    if was_listed:
        return ratio >= UNUSUAL_STAY_RATIO and pct >= UNUSUAL_STAY_MIN_PCT
    return ratio >= UNUSUAL_RATIO and pct >= UNUSUAL_MIN_PCT


def load_listed_today(now_et):
    """Symbols on today's previously published Unusual list (empty on a new day or if unreadable)."""
    try:
        with open(OUT) as f:
            d = json.load(f)
        gen = datetime.fromisoformat(d["generated"])
        gen = gen if gen.tzinfo else gen.replace(tzinfo=ET)
        if gen.astimezone(ET).date() != now_et.date() or d.get("demo"):
            return set()
        return {r["symbol"] for r in d.get("unusual", [])}
    except (OSError, ValueError, KeyError, TypeError):
        return set()


def pick_lists(rows, etfs, listed=()):
    add_sector_ref(rows)
    unusual = [r for r in rows if is_unusual(r, r["symbol"] in listed)]
    unusual.sort(key=lambda r: -rank_score(r))
    swingers = [r for r in rows if r["normal"] and r["normal"] >= SWINGER_NORMAL]
    swingers.sort(key=lambda r: -abs(r["pct"]))
    for r in swingers:
        r["usual"] = "Bigger than usual" if r["ratio"] >= BIGGER_THAN_USUAL else "Normal day for it"
    by = {r["symbol"]: r for r in rows}
    market = [by[s] for s in etfs if s in by]
    return unusual[:LIST_SIZE], swingers[:LIST_SIZE], market


def slot_label(now_et, close=None):
    if close is None:
        close = now_et.replace(hour=16, minute=0)
    if now_et < close:
        return "Intraday"
    return "After hours" if now_et < close + timedelta(minutes=AFTER_HOURS_MIN) else "Close"


# ---------- pre-market gaps ----------

def fetch_premarket_bars(symbols, start_et, today):
    """Pre-market volume, high and low per symbol from 1-minute IEX bars since 4am ET."""
    out = {}
    start = start_et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    for part in chunks(symbols, 50):
        token = None
        while True:
            params = {"symbols": ",".join(part), "timeframe": "1Min", "start": start, "feed": "iex",
                      "limit": 10000}
            if token:
                params["page_token"] = token
            res = get(DATA_URL, "/v2/stocks/bars", params)
            for sym, bars in (res.get("bars") or {}).items():
                for b in bars:
                    o = out.setdefault(sym, {"volume": 0, "high": b["h"], "low": b["l"]})
                    o["volume"] += b["v"]
                    o["high"], o["low"] = max(o["high"], b["h"]), min(o["low"], b["l"])
            token = res.get("next_page_token")
            if not token:
                break
    return out


def write_sparks(symbols, start_et, now_et, end_et=None):
    """Today's 5-minute closes (premarket onward) per symbol. Best effort: a failure leaves the old file."""
    start = start_et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    out = {}
    try:
        for part in chunks(symbols, 50):
            token = None
            while True:
                params = {"symbols": ",".join(part), "timeframe": "5Min", "start": start, "feed": "iex", "limit": 10000}
                if end_et:
                    params["end"] = end_et.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
                if token:
                    params["page_token"] = token
                res = get(DATA_URL, "/v2/stocks/bars", params)
                for sym, bars in (res.get("bars") or {}).items():
                    out.setdefault(sym, []).extend(round(b["c"], 4) for b in bars)
                token = res.get("next_page_token")
                if not token:
                    break
    except Exception as e:  # noqa: BLE001
        print(f"Sparklines skipped: {e}")
        return
    write_json(SPARK_OUT, {"generated": now_et.isoformat(timespec="minutes"), "s": {k: v[-90:] for k, v in out.items() if len(v) >= 2}})
    print(f"Wrote {SPARK_OUT}: {len(out)} symbols.")


def build_gaps(snaps, closes, names, groups, open_et):
    """Names whose latest pre-market trade is well away from yesterday's close."""
    today = open_et.date().isoformat()
    rows, movers = [], []
    for sym, s in snaps.items():
        try:
            lt = s["latestTrade"]
            when = datetime.fromisoformat(lt["t"].replace("Z", "+00:00")).astimezone(ET)
            # Before the open the daily bar is usually yesterday's; use whichever bar is not today's.
            bar = s["dailyBar"] if s["dailyBar"]["t"][:10] < today else s["prevDailyBar"]
            prior = bar["c"]
        except (KeyError, TypeError, ValueError):
            continue
        if when.date() != open_et.date() or when >= open_et or not prior:
            continue  # no pre-market trade yet today
        nm = normal_move(closes.get(sym, []))
        gap = (lt["p"] - prior) / prior * 100
        ratio = abs(gap) / nm if nm else None
        row = {"symbol": sym, "name": names.get(sym, ""), "group": groups.get(sym, ""),
               "price": round(lt["p"], 4), "prev": prior, "pct": round(gap, 2),
               "normal": round(nm, 2) if nm else None, "ratio": round(ratio, 1) if ratio else None,
               "last_trade": when.isoformat(timespec="minutes")}
        movers.append(row)
        if abs(gap) >= GAP_MIN_PCT and ratio and ratio >= GAP_MIN_RATIO:
            rows.append(row)
    rows.sort(key=lambda r: -r["ratio"])
    movers.sort(key=lambda r: -abs(r["pct"]))
    return rows[:LIST_SIZE], movers[:MOVER_COUNT], len(movers)


def run_premarket(symbols, names, groups, now_et, open_et):
    snaps = fetch_snapshots(symbols)
    closes, _, _ = fetch_daily_history(symbols, open_et.date().isoformat())
    validate_scan(symbols, snaps, closes)
    gaps, movers, traded = build_gaps(snaps, closes, names, groups, open_et)
    shown = gaps or movers
    pm = fetch_premarket_bars([r["symbol"] for r in shown], now_et.replace(hour=4, minute=0, second=0, microsecond=0),
                              open_et.date().isoformat()) if shown else {}
    news = fetch_news([r["symbol"] for r in shown]) if shown else {}
    for r in gaps + movers:
        b = pm.get(r["symbol"], {})
        r["pm_volume"], r["pm_high"], r["pm_low"] = b.get("volume", 0), b.get("high"), b.get("low")
        r["thin"] = r["pm_volume"] < THIN_SHARES
        r["news"] = news.get(r["symbol"], [])
    write_news(symbols, now_et)
    payload = {"generated": now_et.isoformat(timespec="minutes"), "date": open_et.date().isoformat(),
               "open": open_et.isoformat(timespec="minutes"),
               "settings": {"min_pct": GAP_MIN_PCT, "min_ratio": GAP_MIN_RATIO, "thin_shares": THIN_SHARES},
               "gaps": gaps, "movers": movers, "traded": traded, "scanned": len(snaps)}
    write_json(PREMARKET_OUT, payload)
    print(f"Wrote {PREMARKET_OUT}: {len(gaps)} gaps, {traded} with a pre-market trade, from {len(snaps)} snapshots.")


# ---------- paper trades (simulated, log only) ----------

def paper_pnl(t, price):
    """Percent gained (or lost) on a trade at this price, long or short."""
    move = (price - t["entry"]) / t["entry"] * 100
    return move if t["side"] == "long" else -move


def paper_close(t, price, when, why):
    t["exit"], t["xt"], t["why"] = round(price, 4), when.isoformat(timespec="minutes"), why
    t["pct"] = round(paper_pnl(t, price), 2)


def paper_update(state, rows, unusual, now_et, close):
    """One scan's worth of simulated trading. Open trades exit at their stop or target (as a bracket order
    would), or at the day's close; every unusual mover opens one trade 'with the move' and one 'against' it,
    up to PAPER_MAX_OPEN open per strategy. Prices come from the same snapshots as the page."""
    trades = state.setdefault("trades", [])
    today = now_et.date().isoformat()
    by = {r["symbol"]: r for r in rows}
    for t in trades:
        r = by.get(t["sym"])
        if t.get("exit") is not None or not r:
            continue
        price = r["price"]
        # After the close, settle at the regular-session close, not an after-hours print.
        session_close = price / (1 + r["ah"] / 100) if r.get("ah") is not None else price
        if t["date"] != today or (close and now_et >= close):
            paper_close(t, session_close, now_et, "close")
        elif paper_pnl(t, price) <= -PAPER_STOP:
            paper_close(t, t["stop"], now_et, "stop")
        elif paper_pnl(t, price) >= PAPER_TARGET:
            paper_close(t, t["target"], now_et, "target")
    if close and now_et >= close - timedelta(minutes=PAPER_CUTOFF_MIN):
        return state
    for r in unusual:
        for strat in ("with", "against"):
            if any(t["sym"] == r["symbol"] and t["strat"] == strat and t["date"] == today for t in trades):
                continue
            if sum(1 for t in trades if t["strat"] == strat and t.get("exit") is None) >= PAPER_MAX_OPEN:
                continue
            up = r["pct"] > 0
            side = "long" if up == (strat == "with") else "short"
            sgn = 1 if side == "long" else -1
            trades.append({
                "id": f"{today}-{r['symbol']}-{strat}", "sym": r["symbol"], "name": r.get("name", ""),
                "strat": strat, "side": side, "date": today, "t": now_et.isoformat(timespec="minutes"),
                "entry": round(r["price"], 4), "move": r["pct"], "ratio": r.get("ratio"),
                "stop": round(r["price"] * (1 - sgn * PAPER_STOP / 100), 4),
                "target": round(r["price"] * (1 + sgn * PAPER_TARGET / 100), 4),
                "exit": None, "xt": None, "why": None, "pct": None,
            })
    shut = [t for t in trades if t.get("exit") is not None]
    if len(shut) > PAPER_KEEP:
        drop = {t["id"] for t in shut[:len(shut) - PAPER_KEEP]}
        state["trades"] = [t for t in trades if t["id"] not in drop]
    return state


def run_paper(rows, unusual, now_et, close):
    """Best effort: a problem here must never stop the digest itself from publishing."""
    try:
        try:
            with open(PAPER_OUT) as f:
                state = json.load(f)
        except (OSError, ValueError):
            state = {}
        state = paper_update(state, rows, unusual, now_et, close)
        state.update({"updated": now_et.isoformat(timespec="minutes"),
                      "settings": {"stake": PAPER_STAKE, "max_open": PAPER_MAX_OPEN, "stop": PAPER_STOP, "target": PAPER_TARGET}})
        write_json(PAPER_OUT, state)
        print(f"Wrote {PAPER_OUT}: {sum(1 for t in state['trades'] if t.get('exit') is None)} open, {len(state['trades'])} total.")
    except Exception as e:  # noqa: BLE001
        print(f"Paper trades skipped: {e}")


# ---------- demo data ----------

def demo_tail(rnd, prev, normal):
    """Fake recent closes ending at prev, sometimes a steady slide or run, so the streak tags show in previews."""
    drift = rnd.choice([0, 0, 0, 1, -1]) * normal * 0.6
    tail = [prev]
    for _ in range(TREND_TAIL - 1):
        tail.append(tail[-1] / (1 + (drift + rnd.gauss(0, normal * 0.3)) / 100))
    return list(reversed(tail))


def demo_rows(names, groups):
    rnd = random.Random(7)
    rows = []
    for sym in names:
        normal = rnd.choice([0.7, 0.9, 1.1, 1.4, 1.8, 2.6, 3.4, 4.5])
        pct = rnd.gauss(0, normal)
        if rnd.random() < 0.02:
            pct *= 4
        prev = round(rnd.uniform(20, 600), 2)
        price = prev * (1 + pct / 100)
        hi = max(price, prev) * (1 + abs(rnd.gauss(0, normal / 150)))
        lo = min(price, prev) * (1 - abs(rnd.gauss(0, normal / 150)))
        if rnd.random() < 0.15:  # simulate a morning spike that faded
            hi = prev * (1 + abs(pct) / 100 * 2.2)
        rows.append({"symbol": sym, "name": names[sym], "group": groups[sym], "price": round(price, 2),
                     "prev": prev, "open": prev, "high": round(hi, 2), "low": round(lo, 2),
                     "pct": round(pct, 2), "normal": normal, "ratio": round(abs(pct) / normal, 1),
                     "volume": rnd.randint(200_000, 9_000_000), "rvol": round(rnd.lognormvariate(0.1, 0.6), 1),
                     "read": fade_read(price, hi, lo, prev),
                     **trend(price, hi, lo, demo_tail(rnd, prev, normal),
                            (prev * rnd.uniform(0.6, 0.95), prev * rnd.uniform(1.0, 1.5)))})
    return rows


def demo_news(symbols):
    return {s: [{"headline": f"Why {s} shares are moving today", "url": "https://www.benzinga.com/",
                 "source": "benzinga", "time": datetime.now(timezone.utc).isoformat(), "summary": ""}]
            for s in symbols}


# ---------- output ----------

def settings():
    return {"lookback": LOOKBACK, "unusual_ratio": UNUSUAL_RATIO, "unusual_min_pct": UNUSUAL_MIN_PCT,
            "unusual_stay_ratio": UNUSUAL_STAY_RATIO, "unusual_stay_min_pct": UNUSUAL_STAY_MIN_PCT, "sector_min_peers": SECTOR_MIN_PEERS,
            "swinger_normal": SWINGER_NORMAL, "bigger_than_usual": BIGGER_THAN_USUAL,
            "streak_min": STREAK_MIN, "near_52w_pct": NEAR_52W_PCT, "list_size": LIST_SIZE, "news_per_symbol": NEWS_PER_SYMBOL}


def write_baseline(names, groups, etfs, closes, volumes, ranges, today, earnings):
    """What the near-live worker needs to rebuild the lists from fresh prices:
    each symbol's name, group, normal move and average volume, its last year's high and low and
    its last few closes (for 52-week range and streaks), plus earnings tags."""
    syms = {}
    for s in sorted(names):
        nm, av = normal_move(closes.get(s, [])), avg_volume(volumes.get(s, []))
        syms[s] = [names[s], groups[s], round(nm, 3) if nm else None, round(av) if av else None,
                  [round(x, 4) for x in ranges[s]] if s in ranges else None, closes.get(s, [])[-TREND_TAIL:]]
    write_json(BASELINE_OUT, {"date": today, "settings": settings(), "etfs": etfs, "earnings": earnings, "symbols": syms})


# ---------- main ----------

EXCHANGES_OUT = os.path.join(ROOT, "docs", "exchanges.json")
GOOGLE_EXCHANGE = {"NASDAQ": "NASDAQ", "NYSE": "NYSE", "ARCA": "NYSEARCA", "AMEX": "NYSEAMERICAN", "BATS": "BATS"}


def write_exchanges(symbols, today):
    """Google Finance links need SYMBOL:EXCHANGE; Alpaca's asset list knows each ticker's exchange. Refreshed weekly."""
    try:
        with open(EXCHANGES_OUT) as f:
            if (datetime.fromisoformat(today) - datetime.fromisoformat(json.load(f)["date"])).days < 7:
                return
    except (OSError, ValueError, KeyError):
        pass
    try:
        assets = get("https://paper-api.alpaca.markets", "/v2/assets", {"status": "active", "asset_class": "us_equity"})
    except Exception as e:
        print("Could not fetch exchanges:", e)
        return
    wanted = set(symbols)
    ex = {a["symbol"]: GOOGLE_EXCHANGE[a["exchange"]] for a in assets
          if a.get("symbol") in wanted and a.get("exchange") in GOOGLE_EXCHANGE}
    with open(EXCHANGES_OUT, "w") as f:
        json.dump({"date": today, "ex": ex}, f, separators=(",", ":"))
    print(f"Wrote {EXCHANGES_OUT}: {len(ex)} of {len(wanted)} symbols.")


MOVERS_SHOWN = 10  # the page's "Up & Down today" lists show this many gainers and losers; sparklines are drawn for them


def mover_symbols(pairs, skip=()):
    """Symbols of the biggest gainers and losers from (symbol, pct) pairs, leaving out the given (leveraged ETF) symbols."""
    ok = sorted(((p, s) for s, p in pairs if s not in skip), key=lambda x: x[0])
    return {s for p, s in ok[:MOVERS_SHOWN] if p < 0} | {s for p, s in ok[-MOVERS_SHOWN:] if p > 0}


def sparks_only():
    """Rebuild docs/spark.json for the symbols already on the page, for the session the page shows (works any time)."""
    with open(OUT) as f:
        d = json.load(f)
    gen = datetime.fromisoformat(d["generated"])
    gen = gen if gen.tzinfo else gen.replace(tzinfo=ET)
    day = gen.astimezone(ET).replace(hour=4, minute=0, second=0, microsecond=0)
    symbols = {r["symbol"] for k in ("unusual", "swingers", "market") for r in d.get(k, [])}
    lev = {r["symbol"] for r in d.get("market", []) if r.get("group") == "ETF: Leveraged"}
    symbols |= mover_symbols([(k, v[2]) for k, v in d.get("quotes", {}).items()], lev)
    write_sparks(sorted(symbols), day, gen, day.replace(hour=20))


def main():
    if "--sparks" in sys.argv:
        return sparks_only()
    demo, force = "--demo" in sys.argv, "--force" in sys.argv
    names, groups, etfs = load_universe()
    symbols = sorted(names)
    now_et = datetime.now(ET)
    today = now_et.date().isoformat()

    close, closes, volumes, earnings = None, {}, {}, {}
    if demo:
        rows = demo_rows(names, groups)
    else:
        days = calendar_days(today)
        write_json(MARKET_OUT, market_status(today, days))
        hours = market_hours(today, days)
        close = hours[1] if hours else None
        write_exchanges(symbols, today)
        pre_window = hours and hours[0] - timedelta(minutes=PREMARKET_START_MIN) <= now_et < hours[0]
        if pre_window or (force and hours and now_et < hours[0]):
            run_premarket(symbols, names, groups, now_et, hours[0])
            return
        # Runs every 15 minutes; scan from the open through the after-hours hour.
        if not force and not (hours and hours[0] <= now_et <= hours[1] + timedelta(minutes=AFTER_HOURS_MIN + 5)):
            print("Market not open; leaving the page as it is.")
            return
        snaps = fetch_snapshots(symbols)
        closes, volumes, ranges = fetch_daily_history(symbols, today)
        earnings = fetch_earnings(symbols, today)
        rows = build_rows(snaps, closes, volumes, ranges, names, groups, today, session_fraction(now_et), earnings, close)
        if not rows:
            print("No trades yet today; leaving the page as it is.")
            return
        validate_scan(symbols, snaps, closes, rows)  # nothing below is written unless this passes
        write_baseline(names, groups, etfs, closes, volumes, ranges, today, earnings)
        write_news(symbols, now_et)
        write_earnings_strip(names, volumes, today, now_et)

    unusual, swingers, market = pick_lists(rows, etfs, set() if demo else load_listed_today(now_et))
    if not demo:
        run_paper(rows, unusual, now_et, close)
    listed = sorted({r["symbol"] for r in unusual + swingers})
    news = demo_news(listed) if demo else fetch_news(listed)
    for r in unusual + swingers:
        r["news"] = news.get(r["symbol"], [])
    if not demo:
        lev = {r["symbol"] for r in market if r.get("group") == "ETF: Leveraged"}
        movers = mover_symbols([(r["symbol"], r["pct"]) for r in rows], lev)
        write_sparks(sorted({r["symbol"] for r in unusual + swingers + market} | movers), now_et.replace(hour=4, minute=0, second=0, microsecond=0), now_et)

    up = sum(1 for r in rows if r["pct"] > 0)
    payload = {
        "generated": now_et.isoformat(timespec="minutes"),
        "slot": slot_label(now_et, close), "demo": demo,
        "breadth": {"up": up, "down": len(rows) - up, "total": len(rows)},
        "market": market, "unusual": unusual, "swingers": swingers,
        # Every scanned symbol, so the page's watchlist can show any ticker: [name, price, pct, ratio, rvol, high, low, w52, streak, chg3, near52]
        "quotes": {r["symbol"]: [r["name"], r["price"], r["pct"], r["ratio"], r["rvol"], r["high"], r["low"], r["w52"], r["streak"], r["chg3"], r["near52"]] for r in rows},
        "settings": settings(),
    }
    os.makedirs(os.path.dirname(OUT), exist_ok=True)
    write_json(OUT, payload)
    print(f"Wrote {OUT}: {len(unusual)} unusual, {len(swingers)} swingers, {len(rows)} scanned.")


if __name__ == "__main__":
    try:
        main()
    except BadData as e:
        # Exit cleanly (no red run every 5 minutes); the page's stale-data warning shows if this keeps happening.
        print(f"::warning::Not publishing, data looks wrong: {e}")
