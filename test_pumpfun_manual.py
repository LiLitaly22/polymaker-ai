import unittest
from unittest.mock import patch

import pumpfun_live
import pumpfun_manual


class PumpFunManualCommandTests(unittest.TestCase):
    def test_requires_supported_action_and_valid_mint(self):
        with self.assertRaises(pumpfun_live.LiveTradingError):
            pumpfun_manual.validate_command({"action": "auto", "mint": "1" * 32,
                                             "request_id": "11111111-1111-4111-8111-111111111111"})
        with self.assertRaises(pumpfun_live.LiveTradingError):
            pumpfun_manual.validate_command({"action": "buy", "mint": "0" * 32,
                                             "request_id": "11111111-1111-4111-8111-111111111111"})

    def test_requires_canonical_uuid(self):
        with self.assertRaises(pumpfun_live.LiveTradingError):
            pumpfun_manual.validate_command({"action": "buy",
                "mint": "So11111111111111111111111111111111111111112",
                "request_id": "not-a-uuid"})

    @patch.object(pumpfun_live, "live_readiness", return_value={"enabled": False, "ready": False})
    def test_readiness_blocks_without_order(self, _readiness):
        with self.assertRaises(pumpfun_live.LiveTradingError):
            pumpfun_manual.execute_manual_command({
                "action": "buy", "mint": "So11111111111111111111111111111111111111112",
                "request_id": "11111111-1111-4111-8111-111111111111"})

    @patch.object(pumpfun_live, "execute_trade")
    @patch.object(pumpfun_live, "_sol_usd", return_value=150.0)
    @patch.object(pumpfun_live, "live_readiness", return_value={"enabled": True, "ready": True})
    def test_buy_is_exactly_three_usd_in_sol(self, _ready, _price, execute):
        execute.return_value = {"status": "confirmed", "signature": "sig",
                                "explorer_url": "https://solscan.io/tx/sig"}
        pumpfun_manual.execute_manual_command({
            "action": "buy", "mint": "So11111111111111111111111111111111111111112",
            "request_id": "11111111-1111-4111-8111-111111111111"})
        kwargs = execute.call_args.kwargs
        self.assertAlmostEqual(kwargs["amount"], 0.02)
        self.assertEqual(kwargs["max_trade_usd"] if "max_trade_usd" in kwargs else 3.0, 3.0)
        self.assertEqual(kwargs["action"], "buy")

    @patch.object(pumpfun_live, "execute_trade")
    @patch.object(pumpfun_live, "live_readiness", return_value={"enabled": True, "ready": True})
    def test_sell_is_always_full_balance(self, _ready, execute):
        execute.return_value = {"status": "confirmed", "signature": "sig",
                                "explorer_url": "https://solscan.io/tx/sig"}
        pumpfun_manual.execute_manual_command({
            "action": "sell", "mint": "So11111111111111111111111111111111111111112",
            "request_id": "11111111-1111-4111-8111-111111111111"})
        kwargs = execute.call_args.kwargs
        self.assertEqual(kwargs["amount"], "100%")
        self.assertFalse(kwargs["denominated_in_sol"])

    def test_submission_status_distinguishes_failed_and_ambiguous(self):
        self.assertIs(
            pumpfun_manual.transaction_submission_status(
                pumpfun_live.LiveTradingError("Submitted transaction failed on-chain")
            ),
            True,
        )
        self.assertEqual(
            pumpfun_manual.transaction_submission_status(
                pumpfun_live.LiveTradingError("Transaction was submitted but confirmation is unresolved")
            ),
            "unknown",
        )
        self.assertIs(
            pumpfun_manual.transaction_submission_status(
                pumpfun_live.LiveTradingError("Live trading is disabled; no transaction was submitted")
            ),
            False,
        )


if __name__ == "__main__":
    unittest.main()
