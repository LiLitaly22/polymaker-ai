import unittest

from movement_intelligence import score_candidate, rank_candidates


def candles(count=80, growth=0.002, volume=100.0):
    rows = []
    price = 10.0
    for i in range(count):
        previous = price
        price *= 1.0 + growth
        rows.append({"timestamp": i * 60, "open": previous, "high": price * 1.002,
                     "low": previous * 0.998, "close": price,
                     "volume": volume * (1.8 if i >= count - 5 else 1.0)})
    return rows


class MovementIntelligenceTests(unittest.TestCase):
    def test_scores_and_never_authorizes_trade(self):
        result = score_candidate(candles(), candles(growth=0.001),
                                 {"buys_m5": 9, "sells_m5": 2,
                                  "liquidity_usd": 250000,
                                  "estimated_price_impact_pct": 0.5})
        self.assertGreaterEqual(result["score"], 0)
        self.assertLessEqual(result["score"], 100)
        self.assertFalse(result["trade_authorized"])
        self.assertIn("1m", result["features"])
        self.assertIn("5m", result["features"])

    def test_missing_candle_history_fails_closed(self):
        with self.assertRaises(ValueError):
            score_candidate(candles(20), candles())

    def test_provider_family_is_not_double_counted(self):
        result = score_candidate(
            candles(), candles(),
            provider_signals=[
                {"family": "same-feed", "signal": "BUY", "confidence": 90},
                {"family": "same-feed", "signal": "BUY", "confidence": 70},
            ],
        )
        self.assertEqual(result["provider_families_counted"], ["same-feed"])

    def test_rank_candidates_highest_first(self):
        rows = rank_candidates([
            {"symbol": "A", "movement": {"score": 40}},
            {"symbol": "B", "movement": {"score": 80}},
        ])
        self.assertEqual([row["symbol"] for row in rows], ["B", "A"])


if __name__ == "__main__":
    unittest.main()
