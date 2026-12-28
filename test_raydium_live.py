import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from solders.keypair import Keypair

import raydium_live


class RaydiumLiveSafetyTests(unittest.TestCase):
    def test_live_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            status = raydium_live.readiness()
        self.assertFalse(status["enabled"])
        self.assertFalse(status["ready"])
        self.assertEqual(status["mode"], "paper")

    def test_disabled_buy_never_loads_wallet_or_submits(self):
        with patch.dict(os.environ, {"RAYDIUM_LIVE_TRADING_ENABLED": "false"}, clear=True), \
             patch.object(raydium_live, "_wallet_keypair") as wallet, \
             patch.object(raydium_live.requests, "post") as post:
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "disabled"):
                raydium_live.buy("A" * 32, "buy:test")
        wallet.assert_not_called()
        post.assert_not_called()

    def test_live_readiness_requires_wallet_rpc_and_jupiter_key(self):
        with patch.dict(os.environ, {"RAYDIUM_LIVE_TRADING_ENABLED": "true"}, clear=True):
            status = raydium_live.readiness()
        self.assertFalse(status["ready"])
        self.assertIn("credentials", status["reason"].lower())

    def test_wallet_key_must_match_public_address(self):
        key = Keypair()
        with patch.dict(os.environ, {
            "RAYDIUM_WALLET_PRIVATE_KEY": str(key),
            "RAYDIUM_WALLET_ADDRESS": str(Keypair().pubkey()),
        }, clear=True):
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "does not match"):
                raydium_live._wallet_keypair()

    def test_wallet_key_alias_supports_existing_dedicated_wallet(self):
        key = Keypair()
        with patch.dict(os.environ, {
            "PUMP_FUN_WALLET_PRIVATE_KEY": str(key),
            "PUMP_FUN_WALLET_ADDRESS": str(key.pubkey()),
        }, clear=True):
            self.assertEqual(str(raydium_live._wallet_keypair().pubkey()), str(key.pubkey()))

    def test_pending_transaction_blocks_future_live_trading(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "live.json")
            with open(path, "w", encoding="utf-8") as file:
                json.dump({"pending": {"signature": "pending"}}, file)
            with patch.dict(os.environ, {"RAYDIUM_LIVE_STATE_PATH": path}):
                with self.assertRaisesRegex(raydium_live.LiveExecutionError, "unresolved"):
                    raydium_live._state()

    def test_hard_caps_are_preserved(self):
        self.assertEqual(raydium_live.MAX_TRADE_USD, 2.0)
        self.assertEqual(raydium_live.MAX_DAILY_SPEND_SOL, 0.10)
        self.assertEqual(raydium_live.SOL_FEE_RESERVE, 0.02)


if __name__ == "__main__":
    unittest.main()
