import unittest
from unittest.mock import patch

import portfolio_sim


def candle(high, low, close):
    return [0, 0, high, low, close]


class PortfolioSimTests(unittest.TestCase):
    def test_parse_alerts_extracts_ema_fields(self):
        text = """[7/19/2026 10:15 AM] Cross_pattern_boy: 🟢 ▲ UP  TESTUSDT  [15m]  [PRE-TOUCH]
Price: 101.25
EMA7=101.8  EMA25=100.9  EMA50=100.4
EMA25 gap: +0.498%   RSI: 63.1
Vol: 1.4×avg   Slope: +0.122%
Filters: 9/9 ✓
Closed: 2026-07-19 07:00
"""

        signals = portfolio_sim.parse_alerts(text)

        self.assertEqual(1, len(signals))
        self.assertEqual(101.8, signals[0]["ema7"])
        self.assertEqual(100.9, signals[0]["ema25"])
        self.assertEqual(100.4, signals[0]["ema50"])

    def test_parse_alerts_keeps_legacy_signal_without_ema_values(self):
        text = """[7/19/2026 10:15 AM] Cross_pattern_boy: 🟢 ▲ UP  TESTUSDT  [15m]  [PRE-TOUCH]
Price: 101.25
Closed: 2026-07-19 07:00
"""

        signals = portfolio_sim.parse_alerts(text)

        self.assertEqual(1, len(signals))
        self.assertIsNone(signals[0]["ema7"])
        self.assertIsNone(signals[0]["ema25"])
        self.assertIsNone(signals[0]["ema50"])

    def test_entry_filter_requires_price_beyond_ema50_buffer(self):
        ok, reason = portfolio_sim.entry_filter(
            {
                "direction": "LONG",
                "entry": 100.05,
                "ema7": 101.0,
                "ema25": 100.4,
                "ema50": 100.0,
            }
        )

        self.assertFalse(ok)
        self.assertIn("EMA50 buffer", reason)

    def test_tp_wins_if_hit_before_reverse_exit(self):
        sig = {
            "symbol": "TESTUSDT",
            "tf": "1h",
            "direction": "LONG",
            "stage": "PRE-TOUCH",
            "entry": 100.0,
            "ema7": 101.0,
            "ema25": 100.5,
            "ema50": 100.0,
            "closed_ms": 0,
        }

        trade = portfolio_sim.evaluate_trade(sig, leverage=4, tp_pct=2.0, candles=[candle(103.0, 79.0, 80.0)])

        self.assertEqual("TP", trade["result"])
        self.assertEqual(1, trade["exit_bar"])
        self.assertAlmostEqual(102.0, trade["exit_price"])

    def test_reverse_exit_is_used_when_tp_disabled(self):
        sig = {
            "symbol": "TESTUSDT",
            "tf": "1h",
            "direction": "LONG",
            "stage": "PRE-TOUCH",
            "entry": 101.0,
            "ema7": 103.0,
            "ema25": 101.0,
            "ema50": 100.0,
            "closed_ms": 0,
        }

        trade = portfolio_sim.evaluate_trade(
            sig,
            leverage=4,
            tp_pct=None,
            candles=[candle(90.0, 90.0, 90.0), candle(90.0, 90.0, 90.0), candle(90.0, 90.0, 90.0)],
        )

        self.assertEqual("EMA_REVERSAL", trade["result"])
        self.assertEqual(3, trade["exit_bar"])
        self.assertAlmostEqual(90.0, trade["exit_price"])

    def test_score_reports_no_data_when_no_forward_candles_exist(self):
        sig = {
            "symbol": "TESTUSDT",
            "tf": "1h",
            "direction": "LONG",
            "stage": "PRE-TOUCH",
            "entry": 101.0,
            "ema7": 103.0,
            "ema25": 100.0,
            "ema50": 99.0,
            "closed_ms": 0,
        }

        with patch("portfolio_sim.fetch_forward_klines", return_value=[]):
            trade = portfolio_sim.score(sig, leverage=4, tp_pct=None)

        self.assertEqual("NO_DATA", trade["result"])
        self.assertIn("no forward candles", trade["detail"])


if __name__ == "__main__":
    unittest.main()
