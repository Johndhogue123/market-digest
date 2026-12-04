"""Per-stock rebound study: do some stocks "usually recover" after an unusual dip, and does that persist?

Standalone, like events.py (which it reuses to find and measure events). Reads Alpaca history slowly, writes only
under backtest/out/, and nothing here is imported by the digest, the worker or the page.

    python backtest/rebound.py --years 2 --rate 60          # needs ALPACA_KEY_ID / ALPACA_SECRET_KEY
    python backtest/rebound.py --from-json events.json      # re-analyse a saved run without fetching
    python -m unittest discover -s tests                    # unit tests need no keys

PRE-REGISTERED (written before any result was seen)
  Event: the first 5-minute bar (before 15:00 ET) whose close is at least 2.0% AND at least 2.5x the stock's
         normal daily move below yesterday's close. Entry = that bar's close. Drops only. Free IEX bars.
  Rebound outcomes (higher = better; all measured from entry):
    A (primary)   price 60 minutes later is up more than SPY over the same 60 minutes (excess > 0)
    B             the day's close is above the entry price
    C             the stock got halfway back to yesterday's close at some point before the close
  Fit period = everything before the last 182 days; held out = the last 182 days, never used to pick anything.
  Per-ticker score = outcome A rate in the fit period, shrunk toward the overall rate: (k + 5*p) / (n + 5);
  only tickers with at least 5 fit-period events are scored. Flagged list = scored tickers with raw A rate >= 80%.
  Tests:
    1. Overall rates (is "almost always" true for dips in general?), fit vs held out.
    2. Does ticker matter at all? Shuffle outcomes among events of the same day 2,000 times; compare how spread out
       the per-ticker fit-period rates are against that.
    3. Held out: events of the top third vs bottom third of scored tickers (A rate difference, 95% margin from
       resampling whole days), plus a calibration table by fit-period rate.
    4. Held out: the flagged list's A rate and mean excess return at 60 minutes.
  The signal counts as SURVIVING only if all hold: test 2 p < 0.05; test 3 top-minus-bottom A rate >= +10 points
  with a margin that excludes 0; test 4 mean excess at 60 minutes > 0 with a margin that excludes 0.
  Nothing else is tried; the threshold and horizon are not tuned.
"""

import argparse
import json
import math
import os
import random
import statistics
import sys
from collections import defaultdict
from datetime import datetime, timedelta

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import events as ev  # noqa: E402

d = ev.d
OUT_DIR = ev.OUT_DIR
MOVE_PCT = 2.0
RATIO = 2.5
HOLDOUT_DAYS = ev.HOLDOUT_DAYS
MIN_FIT_EVENTS = 5
SHRINK = 5
FLAG_RATE = 0.80
PERMS = 2000
BOOTS = 2000
SEED = 20261204


def outcomes(e):
    """The three yes/no rebound outcomes for one drop event (None where the data is missing)."""
    ex = e["excess"].get("60")
    close = e["fwd"].get("close")
    return {"A": None if ex is None else ex > 0,
            "B": None if close is None else close > 0,
            "C": e.get("half") is not None}


def rate(vals):
    vals = [v for v in vals if v is not None]
    return sum(vals) / len(vals) if vals else None


def clustered_rate(rows, key):
    """Share of True (in %) with a 95% margin that counts same-day events as one cluster."""
    pts = [(r["date"], key(r)) for r in rows if key(r) is not None]
    s = ev.cluster_stats([{"date": dd, "v": 100.0 * v} for dd, v in pts], lambda r: r["v"])
    return s


def shrunk_scores(fit):
    """{symbol: (shrunk A rate, raw A rate, n)} for tickers with enough fit-period events."""
    ys = [outcomes(e)["A"] for e in fit]
    p = rate(ys)
    per = defaultdict(list)
    for e, y in zip(fit, ys):
        if y is not None:
            per[e["sym"]].append(y)
    return {s: ((sum(v) + SHRINK * p) / (len(v) + SHRINK), sum(v) / len(v), len(v))
            for s, v in per.items() if len(v) >= MIN_FIT_EVENTS}


def spread(per_ticker):
    """How spread out ticker rates are: sum of n * (rate - overall)^2."""
    allv = [y for v in per_ticker.values() for y in v]
    p = sum(allv) / len(allv)
    return sum(len(v) * (sum(v) / len(v) - p) ** 2 for v in per_ticker.values())


def heterogeneity_p(fit, rng, perms=PERMS):
    """p-value that tickers differ more than chance, shuffling outcomes among same-day events."""
    rows = [(e["date"], e["sym"], outcomes(e)["A"]) for e in fit]
    rows = [r for r in rows if r[2] is not None]
    counts = defaultdict(int)
    for _, s, _ in rows:
        counts[s] += 1
    keep = {s for s, c in counts.items() if c >= MIN_FIT_EVENTS}
    rows = [r for r in rows if r[1] in keep]
    if len(keep) < 5:
        return None, None
    def stat(ys):
        per = defaultdict(list)
        for (_, s, _), y in zip(rows, ys):
            per[s].append(y)
        return spread(per)
    obs = stat([r[2] for r in rows])
    idx = defaultdict(list)
    for i, r in enumerate(rows):
        idx[r[0]].append(i)
    ge = 0
    for _ in range(perms):
        ys = [r[2] for r in rows]
        for ids in idx.values():
            vals = [rows[i][2] for i in ids]
            rng.shuffle(vals)
            for i, v in zip(ids, vals):
                ys[i] = v
        ge += stat(ys) >= obs
    return round((ge + 1) / (perms + 1), 4), len(keep)


def boot_diff(rows_a, rows_b, key, rng, boots=BOOTS):
    """Mean(key) in a minus b, with a 95% interval from resampling whole days. Returns (diff, lo, hi, n_a, n_b)."""
    def m(rows):
        v = [key(r) for r in rows if key(r) is not None]
        return (sum(v) / len(v), len(v)) if v else (None, 0)
    ma, na = m(rows_a)
    mb, nb = m(rows_b)
    if ma is None or mb is None:
        return None
    days = sorted({r["date"] for r in rows_a + rows_b})
    by_a, by_b = defaultdict(list), defaultdict(list)
    for r in rows_a:
        by_a[r["date"]].append(r)
    for r in rows_b:
        by_b[r["date"]].append(r)
    diffs = []
    for _ in range(boots):
        pick = [rng.choice(days) for _ in days]
        sa = [r for dd in pick for r in by_a.get(dd, [])]
        sb = [r for dd in pick for r in by_b.get(dd, [])]
        xa = [key(r) for r in sa if key(r) is not None]
        xb = [key(r) for r in sb if key(r) is not None]
        if xa and xb:
            diffs.append(sum(xa) / len(xa) - sum(xb) / len(xb))
    diffs.sort()
    lo, hi = diffs[int(0.025 * len(diffs))], diffs[int(0.975 * len(diffs)) - 1]
    return round(ma - mb, 4), round(lo, 4), round(hi, 4), na, nb


def analyse(events, today):
    rng = random.Random(SEED)
    drops = [e for e in events if e["kind"] == "drop"]
    cutoff = (today - timedelta(days=HOLDOUT_DAYS)).isoformat()
    fit, test = [e for e in drops if e["date"] < cutoff], [e for e in drops if e["date"] >= cutoff]
    rep = {"events": len(drops), "fit": len(fit), "holdout": len(test), "holdout_from": cutoff,
           "tickers": len({e["sym"] for e in drops})}
    rep["overall"] = {k: {"fit": clustered_rate(fit, lambda e, k=k: outcomes(e)[k]),
                          "holdout": clustered_rate(test, lambda e, k=k: outcomes(e)[k])} for k in "ABC"}
    rep["excess60"] = {"fit": ev.cluster_stats(fit, lambda e: e["excess"].get("60")),
                       "holdout": ev.cluster_stats(test, lambda e: e["excess"].get("60"))}
    scores = shrunk_scores(fit)
    rep["scored_tickers"] = len(scores)
    rep["heterogeneity_p"], rep["heterogeneity_tickers"] = heterogeneity_p(fit, rng)
    # Held-out events of scored tickers, with their fit-period score attached.
    scored_test = [dict(e, score=scores[e["sym"]][0], raw=scores[e["sym"]][1]) for e in test if e["sym"] in scores]
    rep["holdout_scored_events"] = len(scored_test)
    ranked = sorted(scores, key=lambda s: scores[s][0])
    third = max(1, len(ranked) // 3)
    low_set, high_set = set(ranked[:third]), set(ranked[-third:])
    top = [e for e in scored_test if e["sym"] in high_set]
    bot = [e for e in scored_test if e["sym"] in low_set]
    A = lambda e: None if outcomes(e)["A"] is None else 100.0 * outcomes(e)["A"]
    X = lambda e: e["excess"].get("60")
    rep["top_vs_bottom"] = {"top_tickers": len(high_set), "bottom_tickers": len(low_set),
                            "A_rate_diff": boot_diff(top, bot, A, rng), "excess60_diff": boot_diff(top, bot, X, rng),
                            "top_A": rate([A(e) for e in top]), "bottom_A": rate([A(e) for e in bot])}
    edges, labels = [0.45, 0.55, 0.65], ["<45%", "45-55%", "55-65%", "65%+"]
    cal = {}
    for lab in labels:
        cal[lab] = []
    for e in scored_test:
        i = sum(e["score"] >= x for x in edges)
        cal[labels[i]].append(e)
    rep["calibration"] = {lab: {"A": clustered_rate(rows, lambda e: outcomes(e)["A"]), "excess60": ev.cluster_stats(rows, X),
                                "tickers": len({e["sym"] for e in rows})} for lab, rows in cal.items()}
    flagged = {s for s, (_, raw, n) in scores.items() if raw >= FLAG_RATE}
    rep["flagged_tickers"] = sorted(flagged)
    fl = [e for e in test if e["sym"] in flagged]
    rep["flagged"] = {"fit_events": sum(scores[s][2] for s in flagged),
                      "holdout_events": len(fl),
                      "A": clustered_rate(fl, lambda e: outcomes(e)["A"]), "B": clustered_rate(fl, lambda e: outcomes(e)["B"]),
                      "C": clustered_rate(fl, lambda e: outcomes(e)["C"]), "excess60": ev.cluster_stats(fl, X)}
    # Verdict on the pre-registered rule.
    d_ = rep["top_vs_bottom"]["A_rate_diff"]
    x = rep["flagged"]["excess60"]
    t2 = rep["heterogeneity_p"] is not None and rep["heterogeneity_p"] < 0.05
    t3 = bool(d_) and d_[0] >= 10 and d_[1] > 0
    t4 = x.get("n", 0) >= 5 and x["mean"] > 0 and x["mean"] - x["ci"] > 0
    rep["verdict"] = {"test2_tickers_differ": t2, "test3_top_beats_bottom": t3, "test4_flagged_positive": t4,
                      "survives": t2 and t3 and t4}
    return rep


def pct(s):
    return "n/a" if not s or s.get("n", 0) < 5 else f"{s['mean']:.1f}% (±{s['ci']:.1f}, n={s['n']}, {s['days']} days)"


def report_text(rep):
    o = rep["overall"]
    L = [f"Rebound study (drops only): {rep['events']} events in {rep['tickers']} tickers; {rep['fit']} fit-period, "
         f"{rep['holdout']} held out (from {rep['holdout_from']}, never used to choose anything).",
         "Rule fixed in advance: first 5-min bar >=2.0% and >=2.5x normal move below yesterday's close, entry before 15:00 ET.",
         "± is a 95% margin counting same-day events as one cluster.", "",
         "1. HOW OFTEN DOES A DIP REBOUND AT ALL?",
         "   A (primary) up vs SPY 60 min later:   fit " + pct(o["A"]["fit"]) + " | held out " + pct(o["A"]["holdout"]),
         "   B closes above entry:                 fit " + pct(o["B"]["fit"]) + " | held out " + pct(o["B"]["holdout"]),
         "   C got halfway back to prior close:    fit " + pct(o["C"]["fit"]) + " | held out " + pct(o["C"]["holdout"]),
         f"   Mean excess return vs SPY at 60 min: fit {ev.fmt(rep['excess60']['fit'])}",
         f"                                        held out {ev.fmt(rep['excess60']['holdout'])}", "",
         f"2. DO TICKERS DIFFER MORE THAN CHANCE? ({rep['scored_tickers']} tickers have >={MIN_FIT_EVENTS} fit-period events)",
         f"   shuffle-test p-value = {rep['heterogeneity_p']} (below 0.05 = tickers really differ)", ""]
    t = rep["top_vs_bottom"]
    L += [f"3. HELD OUT: top third vs bottom third of tickers by fit-period rebound score ({t['top_tickers']} tickers each; "
          f"{rep['holdout_scored_events']} held-out events on scored tickers)",
          f"   A rate: top {t['top_A'] and round(t['top_A'], 1)}% vs bottom {t['bottom_A'] and round(t['bottom_A'], 1)}%; "
          f"top minus bottom = {t['A_rate_diff']} (diff, low, high, n_top, n_bottom) in points",
          f"   excess return at 60 min, top minus bottom = {t['excess60_diff']} (in % points)",
          "   Calibration (held-out A rate by fit-period score):"]
    for lab, c in rep["calibration"].items():
        L.append(f"     {lab:>7}: {pct(c['A'])} on {c['tickers']} tickers; excess60 {ev.fmt(c['excess60'])}")
    f = rep["flagged"]
    L += ["", f"4. 'USUALLY REBOUNDS' LIST (fit-period A rate >= {int(FLAG_RATE * 100)}%): {len(rep['flagged_tickers'])} tickers, "
          f"{f['fit_events']} fit events, {f['holdout_events']} held-out events",
          "   " + ", ".join(rep["flagged_tickers"][:60]) + (" ..." if len(rep["flagged_tickers"]) > 60 else ""),
          f"   held out A {pct(f['A'])}; B {pct(f['B'])}; C {pct(f['C'])}",
          f"   held-out mean excess at 60 min: {ev.fmt(f['excess60'])}", ""]
    v = rep["verdict"]
    L += ["VERDICT (rule fixed in advance): " + ("SIGNAL SURVIVES" if v["survives"] else "NO SURVIVING SIGNAL"),
          f"   tickers differ (p<0.05): {v['test2_tickers_differ']} | top beats bottom by >=10 pts with margin>0: {v['test3_top_beats_bottom']} | "
          f"flagged list positive excess with margin>0: {v['test4_flagged_positive']}", "",
          "Caveats: IEX-only prices (thin), today's S&P 500 list, 5-minute bars, no news/earnings flag, no costs. "
          "This is the stock's move, not an option's: an option also has to beat its spread and time decay."]
    return "\n".join(L)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--years", type=float, default=2.0)
    ap.add_argument("--rate", type=float, default=60.0)
    ap.add_argument("--limit-symbols", type=int, default=0)
    ap.add_argument("--from-json", default="")
    a = ap.parse_args()
    today = datetime.now(d.ET).date()
    os.makedirs(OUT_DIR, exist_ok=True)
    if a.from_json:
        events = json.load(open(a.from_json))
    else:
        ev.MOVE_PCT, ev.RATIO = MOVE_PCT, RATIO
        names, _, _ = d.load_universe()
        symbols = sorted(names)[: a.limit_symbols or None]
        if "SPY" not in symbols:
            symbols.append("SPY")
        th = ev.bt.Throttle(a.rate)
        events = ev.collect(th, symbols, today, a.years)
        with open(os.path.join(OUT_DIR, "rebound_events.json"), "w") as f:
            json.dump(events, f, separators=(",", ":"))
        print(f"Total Alpaca calls: {th.calls}")
    rep = analyse(events, today)
    text = report_text(rep)
    with open(os.path.join(OUT_DIR, "rebound_report.txt"), "w") as f:
        f.write(text)
    with open(os.path.join(OUT_DIR, "rebound.json"), "w") as f:
        json.dump(rep, f, indent=1)
    print("\n" + text)


if __name__ == "__main__":
    main()
