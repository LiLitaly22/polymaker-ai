import os
import unittest
from unittest.mock import patch

import pumpfun_live


class PumpFunLiveSafetyTests(unittest.TestCase):
    def test_live_buy_cap_is_three_dollars(self):
        self.assertEqual(pumpfun_live.execute_trade.__kwdefaults__["max_trade_usd"], 3.0)

    def test_live_mode_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(pumpfun_live._enabled())

    def test_pumpfun_readiness_blocks_when_raydium_live_is_also_enabled(self):
        with patch.dict(os.environ, {
            "PUMP_FUN_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LIVE_TRADING_ENABLED": "true",
        }, clear=True), \
             patch.object(pumpfun_live, "_load_keypair"):
            readiness = pumpfun_live.live_readiness()
        self.assertFalse(readiness["ready"])
        self.assertIn("only one live strategy", readiness["reason"])

    def test_pumpfun_readiness_blocks_when_launchlab_live_is_also_enabled(self):
        with patch.dict(os.environ, {
            "PUMP_FUN_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
        }, clear=True), \
             patch.object(pumpfun_live, "_load_keypair"):
            readiness = pumpfun_live.live_readiness()
        self.assertFalse(readiness["ready"])
        self.assertIn("only one live strategy", readiness["reason"])

    def test_disabled_mode_never_submits(self):
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "false"}, clear=True):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "disabled"):
                pumpfun_live.execute_trade(
                    action="buy", mint="So11111111111111111111111111111111111111112",
                    amount=0.01, denominated_in_sol=True, idempotency_key="test-buy"
                )

    def test_rejects_unsupported_action_before_wallet_access(self):
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "true"}, clear=True):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "Only buy and sell"):
                pumpfun_live.execute_trade(
                    action="swap", mint="So11111111111111111111111111111111111111112",
                    amount=0.01, denominated_in_sol=True, idempotency_key="test-swap"
                )

    def test_rejects_non_full_position_sell(self):
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "true"}, clear=True):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "100%"):
                pumpfun_live.execute_trade(
                    action="sell", mint="So11111111111111111111111111111111111111112",
                    amount="50%", denominated_in_sol=False, idempotency_key="test-sell"
                )


if __name__ == "__main__":
    unittest.main()
