import unittest
from rhythm_micro import RhythmMicroEngine


def rhythm_rows(last_close=1.01):
    # Three genuine repeated support pivots and three repeated ceiling pivots.
    # The gradual slopes avoid flat regions being counted as dozens of swing
    # points by the engine's local-extrema detector.
    lows = [
        1.02, 1.015, 1.01, 1.0, 1.01, 1.02, 1.03, 1.02,
        1.01, 1.005, 1.0, 1.01, 1.02, 1.03, 1.02, 1.01,
        1.005, 1.0, 1.01, 1.02, 1.03, 1.02, 1.01, 1.005,
    ]
    highs = [
        1.01, 1.012, 1.014, 1.016, 1.018, 1.02, 1.03, 1.02,
        1.018, 1.016, 1.014, 1.016, 1.02, 1.03, 1.02, 1.018,
        1.016, 1.014, 1.016, 1.02, 1.03, 1.02, 1.018, 1.016,
    ]
    rows = []
    for i in range(24):
        close = last_close if i == 23 else 1.01
        rows.append({"timestamp": i, "open": 1.01, "high": highs[i],
                     "low": lows[i], "close": close, "volume_sol": 0.1,
                     "buys": 2, "sells": 1})
    return rows


class RhythmMicroTests(unittest.TestCase):
    def test_trade_events_build_one_second_bars(self):
        engine = RhythmMicroEngine()
        for i in range(1, 25):
            engine.add_trade({"txType": "buy", "solAmount": 0.01,
                              "tokenAmount": 1000, "timestamp": i})
        self.assertGreaterEqual(len(engine.bars), 20)

    def test_invalid_trade_is_ignored(self):
        self.assertIsNone(RhythmMicroEngine().add_trade(
            {"txType": "buy", "solAmount": 0, "tokenAmount": 1}))

    def test_loss_cap_is_never_above_fifty_percent(self):
        self.assertEqual(RhythmMicroEngine(max_loss_pct=90).max_loss_pct, 50.0)

    def test_paper_budget_is_virtual(self):
        self.assertEqual(RhythmMicroEngine(budget_sol=0.01).budget_sol, 0.01)

    def test_pattern_measures_repeated_floor_and_ceiling(self):
        pattern = RhythmMicroEngine._pattern(rhythm_rows())
        self.assertIsNotNone(pattern)
        self.assertAlmostEqual(pattern["floor"], 1.0)
        self.assertAlmostEqual(pattern["ceiling"], 1.03)
        self.assertGreaterEqual(pattern["touches"], 3)

    def test_ceiling_hit_sells_at_measured_target(self):
        engine = RhythmMicroEngine(round_trip_cost_bps=150)
        engine.bars.extend(rhythm_rows(last_close=1.04)[:-1])
        engine.current = rhythm_rows(last_close=1.04)[-1]
        engine.state["position"] = {
            "entry_price": 1.01, "entry_time": 1000, "support_floor": 1.0,
            "stop_price": 0.995, "target_price": 1.03, "timeframe_seconds": 1,
        }
        engine._bars_for = lambda seconds: rhythm_rows(last_close=1.04)
        engine._pattern = lambda rows: {
            "floor": 1.0, "ceiling": 1.03, "tolerance": 0.003,
            "touches": 3, "bounce_pct": 0.03, "stop_buffer": 0.005,
        }
        result = engine.evaluate()
        self.assertEqual(result["action"], "SELL")
        self.assertEqual(result["reason"], "measured_ceiling_take_profit")
        self.assertIsNone(engine.state["position"])
        self.assertIn("net_pnl_pct", result["trade"])

    def test_stop_is_fixed_below_original_buy_floor(self):
        engine = RhythmMicroEngine()
        engine.bars.extend(rhythm_rows()[:-1])
        engine.current = rhythm_rows()[-1]
        engine.state["position"] = {
            "entry_price": 1.01, "entry_time": 1000, "support_floor": 1.0,
            "stop_price": 0.995, "target_price": 1.03, "timeframe_seconds": 1,
        }
        engine._bars_for = lambda seconds: rhythm_rows()
        engine._pattern = lambda rows: {
            "floor": 1.005, "ceiling": 1.04, "tolerance": 0.003,
            "touches": 3, "bounce_pct": 0.03, "stop_buffer": 0.005,
        }
        result = engine.evaluate()
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["stop_price"], 0.995)
        self.assertEqual(engine.state["position"]["stop_price"], 0.995)


if __name__ == "__main__":
    unittest.main()
