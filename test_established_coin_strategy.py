import json
import os
import tempfile
import unittest
from unittest.mock import patch

import established_coin_strategy as strategy


class EstablishedCoinStrategyTests(unittest.TestCase):
    def test_allowlist_contains_only_established_swap_tokens(self):
        self.assertEqual([c["symbol"] for c in strategy.ESTABLISHED_COINS], ["cbBTC"])
        self.assertNotIn(strategy.SOL_MINT, [c["mint"] for c in strategy.ESTABLISHED_COINS])

    def test_candidate_requires_two_way_route_and_low_impact(self):
        sol_usd = {"outAmount": "100000000", "routePlan": [{}]}
        buy = {"outAmount": "100000", "routePlan": [{}]}
        sell = {"outAmount": "9000000", "routePlan": [{}], "priceImpactPct": "0.001"}
        with patch.object(strategy, "_quote", side_effect=[sol_usd, buy, sell]) as quote:
            result = strategy._screen_coin(strategy.ESTABLISHED_COINS[0])
        self.assertIsNotNone(result)
        self.assertEqual(quote.call_count, 3)
        self.assertEqual(quote.call_args_list[1].args[2], 2_000_000)
        self.assertAlmostEqual(result["price_proxy"], 0.000002)

    def test_candidate_rejected_when_sell_route_missing(self):
        with patch.object(strategy, "_quote", side_effect=[
            {"outAmount": "100000000", "routePlan": [{}]},
            {"outAmount": "100000", "routePlan": [{}]},
            {"outAmount": "0", "routePlan": []},
        ]):
            self.assertIsNone(strategy._screen_coin(strategy.ESTABLISHED_COINS[0]))

    def test_live_execution_error_is_logged_as_candidate_skip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": True, "ready": True}), \
                 patch.object(strategy, "get_live_position", return_value=None), \
                 patch.object(strategy, "_screen_coin", return_value={
                     "token_amount_raw": 1000, "entry_lamports": 10000000,
                     "roundtrip_loss_pct": 2.0, "price_proxy": 0.00001,
                 }), \
                 patch.object(strategy, "_momentum_confirmed", return_value=True), \
                 patch.object(strategy, "live_buy", side_effect=strategy.LiveExecutionError("wallet reserve check failed")):
                result = strategy.scan_once()
            self.assertFalse(result["entry"])
            self.assertFalse(result["position_open"])

    def test_paper_entry_uses_only_allowlist(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \
                 patch.object(strategy, "_momentum_confirmed", return_value=True), \
                 patch.object(strategy, "_screen_coin", return_value={
                     "token_amount_raw": 1000, "entry_lamports": 1000000,
                     "roundtrip_loss_pct": 2.0, "price_proxy": 1.0,
                 }):
                result = strategy.scan_once()
            self.assertTrue(result["entry"])
            state = json.load(open(path, encoding="utf-8"))
            self.assertIn(state["position"]["mint"], [c["mint"] for c in strategy.ESTABLISHED_COINS])

    def test_fixed_take_profit_no_longer_triggers_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            mint = strategy.ESTABLISHED_COINS[0]["mint"]
            state = {
                "position": {"symbol": "cbBTC", "mint": mint,
                             "token_amount_raw": 1000, "entry_lamports": 1000000,
                             "live": False},
                "cursor": 0, "history": [],
                "chart_history": {mint: [
                    {"at": i * 5, "price": 10.0} for i in range(30)
                ]},
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \
                 patch.object(strategy, "_quote", side_effect=[
                     {"outAmount": "1001000", "routePlan": [{}]},
                     {"outAmount": "100000000", "routePlan": [{}]},
                 ]):
                result = strategy.scan_once()
            self.assertTrue(result["position_open"])
            self.assertFalse(result["exit"])
            self.assertEqual(result["reason"], "holding")
            saved = json.load(open(path, encoding="utf-8"))
            self.assertIsNotNone(saved["position"])

    def test_fee_aware_profit_gate_includes_paper_entry_and_exit_fees(self):
        position = {"mint": "mint", "entry_lamports": 1_000_000, "live": False}
        below = strategy._net_profit_gate(position, 1_220_000, False)
        above = strategy._net_profit_gate(position, 1_230_000, False)
        self.assertFalse(below["eligible"])
        self.assertTrue(above["eligible"])
        self.assertEqual(below["entry_net_cashflow_lamports"], -1_100_000)
        self.assertEqual(below["projected_exit_net_lamports"], 1_120_000)

    def test_live_profit_gate_requires_confirmed_entry_cashflow(self):
        position = {"mint": "mint", "entry_lamports": 1_000_000, "live": True}
        with patch.object(strategy.live_adapter, "_state", return_value={
            "position": {"mint": "mint", "accounting_status": "pending"}
        }):
            result = strategy._net_profit_gate(position, 2_000_000, True)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "confirmed_entry_fee_accounting_unavailable")

    def test_live_profit_gate_uses_confirmed_net_entry_cashflow(self):
        position = {"mint": "mint", "entry_lamports": 1_000_000, "live": True}
        with patch.object(strategy.live_adapter, "_state", return_value={
            "position": {"mint": "mint", "accounting_status": "confirmed",
                         "entry_net_cashflow_lamports": -1_050_000}
        }):
            result = strategy._net_profit_gate(position, 1_180_000, True)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["projected_net_profit_lamports"], 30_000)

    def test_chart_signal_waits_for_enough_history(self):
        result = strategy._chart_pattern_signal([1.0, 1.01, 1.02, 1.03])
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "building_chart_history")

    def test_chart_rhythm_detects_repeating_dip_and_rebound_cycle(self):
        prices = [100, 102, 105, 103, 100, 98, 100, 103, 106, 103,
                  100, 98, 101, 104, 107, 104, 101, 99, 102, 105,
                  108, 105, 102, 100, 103, 106, 109, 106, 103, 101]
        rhythm = strategy._chart_rhythm_features(prices)
        self.assertGreaterEqual(rhythm["swings"], 4)
        self.assertIsNotNone(rhythm["cycle_samples"])
        self.assertIsNotNone(rhythm["dip_pct"])
        self.assertIsNotNone(rhythm["rally_pct"])

    def test_chart_signal_includes_rhythm_context(self):
        result = strategy._chart_pattern_signal([1.0 + i * 0.001 for i in range(35)])
        self.assertIn("rhythm", result)
        self.assertIn("phase", result["rhythm"])

    def test_chart_pattern_detects_historical_upturn(self):
        import math
        returns = []
        for _ in range(10):
            returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
            returns += [0.003, 0.002, 0.002]
        returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
        prices = [1.0]
        for change in returns:
            prices.append(prices[-1] * math.exp(change))
        self.assertEqual(strategy._chart_pattern_signal(prices)["signal"], "BUY")

    def test_chart_pattern_detects_historical_downturn(self):
        import math
        returns = []
        for _ in range(10):
            returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
            returns += [-0.003, -0.002, -0.002]
        returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
        prices = [1.0]
        for change in returns:
            prices.append(prices[-1] * math.exp(change))
        self.assertEqual(strategy._chart_pattern_signal(prices)["signal"], "SELL")

    def test_chart_history_samples_are_time_spaced(self):
        state = {}
        strategy._record_chart_price(state, "mint", 10.0, now=100)
        strategy._record_chart_price(state, "mint", 11.0, now=102)
        strategy._record_chart_price(state, "mint", 12.0, now=106)
        samples = state["chart_history"]["mint"]
        self.assertEqual([item["price"] for item in samples], [10.0, 12.0])



if __name__ == "__main__":
    unittest.main()
