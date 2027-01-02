import tempfile
import unittest
from pathlib import Path

import pumpfun_callout_follower as follower


class CalloutFollowerTests(unittest.TestCase):
    def test_qualifies_only_repeatable_price_lift_with_real_tailing(self):
        row = {"totalCallouts": 30, "calloutsWithMultiple": 28,
               "onePointTwoXPercent": 75, "medianMultiple": 1.25}
        stats = {"monthly": {"tailUniqueBuyers": 22, "tailVolumeUsd": 1500}}
        self.assertTrue(follower.qualifies(row, stats))
        self.assertFalse(follower.qualifies(row, {"monthly": {
            "tailUniqueBuyers": 22, "tailVolumeUsd": 0}}))
        self.assertFalse(follower.qualifies({**row, "onePointTwoXPercent": 40}, stats))
        self.assertFalse(follower.qualifies({**row, "totalCallouts": 5}, stats))

    def test_paper_buy_requires_qualified_caller_and_exact_source_wallet(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = str(Path(directory) / "caller.json")
            state = follower._new_state()
            state["callers"]["caller-id"] = {"username": "test", "wallets": []}
            state["cash_sol"] = 1.0
            instance = follower.PumpFunCalloutFollower(
                env={}, price_reader=lambda mint: 0.01
            )
            instance._state = state
            instance._resolve_callout_wallet = lambda caller_id, event: None
            self.assertEqual(instance.process_callout({
                "chain": "solana", "coinMint": "mint-a",
                "position": {"userId": "caller-id", "callout": {"calloutId": "c1"}}
            }), "source_wallet_unresolved")
            self.assertEqual(state["positions"], {})

    def test_known_wallets_are_available_for_each_reconnected_trade_stream(self):
        state = follower._new_state()
        state["wallet_to_caller"] = {
            "A" * 32: "caller-a",
            "B" * 32: "caller-b",
            "not-a-wallet": "caller-c",
        }
        instance = follower.PumpFunCalloutFollower(env={})
        instance._state = state
        self.assertEqual(instance._known_source_wallets(), ["A" * 32, "B" * 32])

    def test_paper_buy_and_sell_only_when_exact_caller_wallet_sells_same_mint(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "caller.json")
            state = follower._new_state()
            state["callers"]["caller-id"] = {"username": "caller"}
            instance = follower.PumpFunCalloutFollower(
                env={}, price_reader=lambda mint: 0.02
            )
            instance._state = state
            instance._resolve_callout_wallet = lambda caller_id, event: "A" * 32
            original_path = follower.STATE_PATH
            follower.STATE_PATH = path
            try:
                result = instance.process_callout({
                    "chain": "solana", "coinMint": "mint-a",
                    "position": {"userId": "caller-id", "callout": {"calloutId": "c1"}}
                })
                self.assertEqual(result, "paper_bought")
                self.assertEqual(instance.process_source_trade({
                    "txType": "sell", "mint": "mint-a", "traderPublicKey": "B" * 32
                }), "ignored")
                self.assertIn("mint-a", state["positions"])
                self.assertEqual(instance.process_source_trade({
                    "txType": "sell", "mint": "mint-a", "traderPublicKey": "A" * 32
                }), "paper_sold")
                self.assertNotIn("mint-a", state["positions"])
                self.assertEqual(state["trades"][-1]["exit_reason"], "caller_wallet_sold")
            finally:
                follower.STATE_PATH = original_path


if __name__ == "__main__":
    unittest.main()
