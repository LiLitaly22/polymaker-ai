import unittest
from unittest.mock import patch

import worker


class WorkerTests(unittest.TestCase):
    def test_diagnostic_token_requires_exact_bearer_secret(self):
        self.assertTrue(worker.diagnostic_token_matches("Bearer secret", "secret"))
        self.assertFalse(worker.diagnostic_token_matches("secret", "secret"))
        self.assertFalse(worker.diagnostic_token_matches("Bearer wrong", "secret"))
        self.assertFalse(worker.diagnostic_token_matches("Bearer secret", ""))

    def test_scan_interval_defaults_to_15_seconds(self):
        self.assertEqual(worker.scan_interval_seconds({}), 15)

    def test_scan_interval_accepts_configured_value(self):
        self.assertEqual(
            worker.scan_interval_seconds({"POLYMAKER_SCAN_INTERVAL_SECONDS": "10"}),
            10,
        )

    def test_scan_interval_rejects_out_of_range_and_invalid_values(self):
        for value in ("bad", "4", "301", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    worker.scan_interval_seconds({
                        "POLYMAKER_SCAN_INTERVAL_SECONDS": value
                    })

    def test_stale_jup_paper_record_clears_only_after_zero_balance_and_no_live_state(self):
        position = {
            "symbol": "JUP",
            "mint": "JUPmint111111111111111111111111111111111111",
            "live": False,
        }
        strategy_states = [
            {"position": dict(position), "history": []},
            {"position": dict(position), "history": []},
        ]
        execution_states = [
            {"pending": None, "position": None},
            {"pending": None, "position": None},
        ]
        signer = type("Signer", (), {"pubkey": lambda self: "wallet"})()
        with patch.object(worker.established_strategy, "_load_state",
                          side_effect=strategy_states), \
             patch.object(worker.established_strategy, "_save_state") as save, \
             patch.object(worker.live_adapter, "_state",
                          side_effect=execution_states), \
             patch.object(worker.live_adapter, "_wallet_keypair",
                          return_value=signer), \
             patch.object(worker.live_adapter, "_token_balance_raw",
                          return_value=0):
            self.assertTrue(worker.reconcile_stale_jup_paper_position_once())
        save.assert_called_once()
        self.assertIsNone(save.call_args.args[0]["position"])

    def test_stale_jup_paper_record_is_not_cleared_if_wallet_has_tokens(self):
        position = {
            "symbol": "JUP",
            "mint": "JUPmint111111111111111111111111111111111111",
            "live": False,
        }
        signer = type("Signer", (), {"pubkey": lambda self: "wallet"})()
        with patch.object(worker.established_strategy, "_load_state",
                          return_value={"position": position}), \
             patch.object(worker.established_strategy, "_save_state") as save, \
             patch.object(worker.live_adapter, "_state",
                          return_value={"pending": None, "position": None}), \
             patch.object(worker.live_adapter, "_wallet_keypair",
                          return_value=signer), \
             patch.object(worker.live_adapter, "_token_balance_raw",
                          return_value=1):
            self.assertFalse(worker.reconcile_stale_jup_paper_position_once())
        save.assert_not_called()

    def test_scan_once_returns_fail_closed_coordinator_result(self):
        result = {
            "status": "strategy_not_configured",
            "markets_seen": 1,
            "orders_submitted": 0,
            "live_armed": False,
            "execution_blocked_reason": "No verified strategy.",
        }
        with patch.object(worker.polymarket_us_coordinator, "tick",
                          return_value=result), \
             patch("builtins.print") as output:
            self.assertEqual(worker.scan_once(), result)
        output.assert_called_once()
        self.assertFalse(hasattr(worker, "process_opportunities"))


if __name__ == "__main__":
    unittest.main()
