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
        self.assertEqual(quote.call_args_list[1].args[2], 5_000_000)
        self.assertAlmostEqual(result["price_proxy"], 0.00001)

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

    def test_take_profit_exit_does_not_depend_on_creator_activity(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            state = {
                "position": {"symbol": "cbBTC", "mint": strategy.ESTABLISHED_COINS[0]["mint"],
                             "token_amount_raw": 1000, "entry_lamports": 1000000,
                             "live": False},
                "cursor": 0, "history": [],
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \
                 patch.object(strategy, "_quote", return_value={
                     "outAmount": "1300000", "routePlan": [{}],
                 }):
                result = strategy.scan_once()
            self.assertEqual(result["reason"], "take_profit_30_percent")
            saved = json.load(open(path, encoding="utf-8"))
            self.assertIsNone(saved["position"])
            self.assertEqual(saved["history"][-1]["exit_reason"], "take_profit_30_percent")

    def test_three_consecutive_losses_pause_new_entries_for_one_hour(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            state = {
                "position": {"symbol": "cbBTC", "mint": strategy.ESTABLISHED_COINS[0]["mint"],
                             "token_amount_raw": 1000, "entry_lamports": 1000000,
                             "live": False},
                "cursor": 0,
                "history": [
                    {"pnl_lamports": -10000},
                    {"pnl_lamports": -20000},
                ],
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \\
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \\
                 patch.object(strategy.time, "time", return_value=1000), \\
                 patch.object(strategy, "_quote", return_value={
                     "outAmount": "850000", "routePlan": [{}],
                 }):
                closed = strategy.scan_once()
            self.assertEqual(closed["reason"], "stop_loss_15_percent")
            saved = json.load(open(path, encoding="utf-8"))
            self.assertEqual(saved["cooldown_until"], 1000 + strategy.LOSS_COOLDOWN_SECONDS)

            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \\
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \\
                 patch.object(strategy.time, "time", return_value=1000), \\
                 patch.object(strategy, "_screen_coin") as screen:
                paused = strategy.scan_once()
            self.assertEqual(paused["reason"], "loss_streak_cooldown")
            screen.assert_not_called()


if __name__ == "__main__":
    unittest.main()
