"""Run: python3 -m unittest discover -s tests -v"""
import os
import random
import sys
import unittest
from datetime import date, timedelta

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "backtest"))
import rebound as rb  # noqa: E402

TODAY = date(2026, 12, 4)


def event(sym, day, up, n=0):
    return {"sym": sym, "date": day.isoformat(), "kind": "drop", "excess": {"60": 0.5 if up else -0.5},
            "fwd": {"close": 0.5 if up else -0.5}, "half": 30 if up else None}


def synthetic(per_ticker_p, n_fit=8, n_test=4, seed=1):
    """Events where each ticker has its own true rebound probability."""
    rng = random.Random(seed)
    out = []
    for s, p in per_ticker_p.items():
        for i in range(n_fit + n_test):          # event i of every ticker falls on the same day, like a market-wide selloff
            when = TODAY - timedelta(days=(300 - i) if i < n_fit else (60 - i))
            out.append(event(s, when, rng.random() < p))
    return out


class Outcomes(unittest.TestCase):
    def test_flags(self):
        o = rb.outcomes(event("X", TODAY, True))
        self.assertEqual((o["A"], o["B"], o["C"]), (True, True, True))
        o = rb.outcomes(event("X", TODAY, False))
        self.assertEqual((o["A"], o["B"], o["C"]), (False, False, False))


class Study(unittest.TestCase):
    def test_no_difference_between_tickers_is_not_a_signal(self):
        # every ticker has the same 50% chance: nothing should survive
        rep = rb.analyse(synthetic({f"T{i}": 0.5 for i in range(60)}, seed=3), TODAY)
        self.assertFalse(rep["verdict"]["survives"])

    def test_real_ticker_difference_is_detected(self):
        probs = {f"T{i}": (0.9 if i % 2 else 0.2) for i in range(80)}
        rep = rb.analyse(synthetic(probs, n_fit=12, n_test=8, seed=5), TODAY)
        self.assertLess(rep["heterogeneity_p"], 0.05)
        self.assertGreaterEqual(rep["top_vs_bottom"]["A_rate_diff"][0], 10)

    def test_shrinks_toward_overall_rate(self):
        fit = [event("A", TODAY - timedelta(days=300 + i), True) for i in range(5)]
        fit += [event("B", TODAY - timedelta(days=300 + i), i < 2) for i in range(5)]
        sc = rb.shrunk_scores(fit)
        self.assertLess(sc["A"][0], 1.0)           # 5/5 is pulled back toward the overall rate
        self.assertEqual(sc["A"][1], 1.0)          # raw rate is kept
        self.assertGreater(sc["A"][0], sc["B"][0])

    def test_too_few_events_not_scored(self):
        fit = [event("A", TODAY - timedelta(days=300 + i), True) for i in range(4)]
        self.assertEqual(rb.shrunk_scores(fit), {})


if __name__ == "__main__":
    unittest.main()
