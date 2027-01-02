import unittest
from unittest.mock import patch

import rhythm_scalper

from rhythm_scalper import (
    DESIGNATED_MINT, ScalperConfig, evaluate_tick, new_state,
)


def candles(count=80, growth=0.002):
    rows = []
    price = 10.0
    for i in range(count):
        previous = price
        price *= 1.0 + growth
        rows.append({
            "timestamp": i * 60, "open": previous,
            "high": price * 1.002, "low": previous * 0.998,
            "close": price, "volume": 100.0 * (1.8 if i >= count - 5 else 1.0),
        })
    return rows


def config(**overrides):
    values = {
        "min_liquidity_usd": 10000, "min_volume_5m_usd": 1000,
        "min_buy_ratio": 0.55, "min_relative_volume": 1.2,
        "round_trip_cost_bps": 100, "take_profit_net_bps": 50,
        "stop_loss_net_bps": 150, "max_trade_usd": 3.0,
    }
    values.update(overrides)
    return ScalperConfig(**values)


def market(**overrides):
    values = {"liquidity_usd": 50000, "volume_5m_usd": 5000,
              "buys_m5": 12, "sells_m5": 2}
    values.update(overrides)
    return values


class RhythmScalperTests(unittest.TestCase):
    def test_default_config_keeps_trend_confirmations_enabled(self):
        cfg = config()
        self.assertTrue(cfg.require_ema_confirmation)
        self.assertTrue(cfg.require_five_minute_bullish)
        self.assertTrue(cfg.require_dip_rebound)

    def test_only_designated_mint_is_accepted(self):
        state = new_state()
        result = evaluate_tick("another-mint", candles(), candles(),
                               market(), state, config())
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "mint_not_designated")
        self.assertIsNone(state["position"])

    def test_entry_is_paper_only_and_capped_at_three_dollars(self):
        state = new_state()
        result = evaluate_tick(DESIGNATED_MINT, candles(), candles(),
                               market(), state, config(max_trade_usd=20))
        self.assertEqual(result["action"], "BUY")
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_order_submitted"])
        self.assertEqual(state["position"]["budget_usd"], 3.0)

    def test_low_volume_probe_can_paper_trade_without_changing_baseline_gates(self):
        probe = config(
            min_liquidity_usd=5000, min_volume_5m_usd=50,
            min_buy_ratio=0.45, min_relative_volume=0.8,
            min_movement_score=45,
        )
        result = evaluate_tick(
            DESIGNATED_MINT, candles(), candles(),
            market(liquidity_usd=8000, volume_5m_usd=80, buys_m5=6, sells_m5=2),
            new_state(), probe,
        )
        self.assertEqual(result["action"], "BUY")
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_order_submitted"])

    def test_early_flow_probe_can_enter_without_trend_confirmation(self):
        candles_1m = candles(growth=-0.0005)
        candles_5m = candles(growth=-0.0005)
        movement = rhythm_scalper.score_candidate(candles(), candles())
        movement["score"] = 50.0
        movement["features"]["1m"]["ema9"] = (
            movement["features"]["1m"]["ema21"] - 0.01
        )
        movement["chart_confirmation"]["5m_bullish"] = False
        with patch.object(rhythm_scalper, "score_candidate", return_value=movement):
            result = evaluate_tick(
                DESIGNATED_MINT, candles_1m, candles_5m,
                market(liquidity_usd=50000, volume_5m_usd=5000, buys_m5=12, sells_m5=2),
                new_state(),
                config(
                    min_liquidity_usd=5000, min_volume_5m_usd=500,
                    min_buy_ratio=0.65, min_relative_volume=0.8,
                    min_movement_score=35,
                    require_ema_confirmation=False,
                    require_five_minute_bullish=False,
                    require_dip_rebound=False,
                ),
            )
        self.assertEqual(result["action"], "BUY")
        self.assertFalse(result["entry_checks"]["require_ema_confirmation"])
        self.assertFalse(result["entry_checks"]["require_five_minute_bullish"])
        self.assertFalse(result["entry_checks"]["require_dip_rebound"])

    def test_open_position_exit_is_not_blocked_by_entry_liquidity_gate(self):
        candles_1m = candles()
        last_close = float(candles_1m[-1]["close"])
        state = new_state()
        state["position"] = {
            "mint": DESIGNATED_MINT,
            "entry_price": last_close * 1.02,
            "units": 1.0,
            "budget_usd": last_close * 1.02,
            "entry_candle": candles_1m[-2]["timestamp"],
        }
        result = evaluate_tick(
            DESIGNATED_MINT, candles_1m, candles(),
            market(liquidity_usd=100, volume_5m_usd=10, buys_m5=1, sells_m5=20),
            state, config(stop_loss_net_bps=100, take_profit_net_bps=1000),
        )
        self.assertEqual(result["action"], "SELL")
        self.assertEqual(result["reason"], "net_stop_loss")

    def test_entry_hold_explains_each_failed_gate(self):
        result = evaluate_tick(
            DESIGNATED_MINT, candles(), candles(),
            market(buys_m5=1, sells_m5=20), new_state(),
            config(min_movement_score=20, min_buy_ratio=0.35),
        )
        self.assertEqual(result["reason"], "entry_confirmation_missing")
        self.assertIn("entry_checks", result)
        self.assertLess(result["entry_checks"]["buy_ratio"], 0.35)
        self.assertIn("five_minute_bullish", result["entry_checks"])

    def test_insufficient_history_holds(self):
        result = evaluate_tick(DESIGNATED_MINT, candles(20), candles(),
                               market(), new_state(), config())
        self.assertEqual(result["reason"], "insufficient_completed_candles")

    def test_low_liquidity_holds(self):
        result = evaluate_tick(DESIGNATED_MINT, candles(), candles(),
                               market(liquidity_usd=100), new_state(), config())
        self.assertEqual(result["reason"], "liquidity_or_volume_below_minimum")
        self.assertIn("market_checks", result)
        self.assertEqual(result["market_checks"]["min_liquidity_usd"], 10000.0)
        self.assertEqual(result["market_checks"]["min_volume_5m_usd"], 1000.0)

    def test_position_exit_records_net_after_estimated_cost(self):
        state = new_state()
        entered = evaluate_tick(DESIGNATED_MINT, candles(), candles(),
                                market(), state, config())
        self.assertEqual(entered["action"], "BUY")
        rising = candles()
        rising[-1]["close"] *= 1.02
        rising[-1]["high"] = max(rising[-1]["high"], rising[-1]["close"])
        result = evaluate_tick(DESIGNATED_MINT, rising, candles(),
                               market(), state, config())
        self.assertEqual(result["action"], "SELL")
        self.assertGreater(result["trade"]["realized_net_pnl_usd"], 0)
        self.assertEqual(len(state["trades"]), 1)

    def test_sell_pressure_breaks_position(self):
        state = new_state()
        evaluate_tick(DESIGNATED_MINT, candles(), candles(), market(), state, config())
        result = evaluate_tick(DESIGNATED_MINT, candles(), candles(),
                               market(buys_m5=1, sells_m5=20), state, config())
        self.assertEqual(result["action"], "SELL")
        self.assertEqual(result["reason"], "momentum_or_buy_pressure_broke")

    def test_no_entry_when_flow_is_not_confirmed(self):
        result = evaluate_tick(DESIGNATED_MINT, candles(), candles(),
                               market(buys_m5=1, sells_m5=20),
                               new_state(), config())
        self.assertEqual(result["action"], "HOLD")

    def test_no_entry_when_five_minute_trend_is_bearish(self):
        bearish = candles(growth=-0.002)
        result = evaluate_tick(DESIGNATED_MINT, candles(), bearish,
                               market(), new_state(), config())
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "entry_confirmation_missing")

    def test_nonpositive_price_data_fails_closed(self):
        invalid = candles()
        invalid[-1]["close"] = 0
        result = evaluate_tick(DESIGNATED_MINT, invalid, candles(),
                               market(), new_state(), config())
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "invalid_market_data")

    def test_cooldown_blocks_immediate_reentry(self):
        state = new_state()
        evaluate_tick(DESIGNATED_MINT, candles(), candles(), market(), state, config())
        falling = candles()
        falling[-1]["close"] *= 0.97
        falling[-1]["low"] = min(falling[-1]["low"], falling[-1]["close"])
        exited = evaluate_tick(DESIGNATED_MINT, falling, candles(),
                               market(buys_m5=1, sells_m5=20), state, config())
        self.assertEqual(exited["action"], "SELL")
        fresh = candles()
        fresh[-1]["timestamp"] = falling[-1]["timestamp"] + 60
        result = evaluate_tick(DESIGNATED_MINT, fresh, candles(),
                               market(), state, config())
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["reason"], "cooldown")


if __name__ == "__main__":
    unittest.main()
