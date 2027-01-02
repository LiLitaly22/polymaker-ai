import unittest
import os
from unittest.mock import patch

import worker


class WorkerTests(unittest.TestCase):
    def test_start_paper_monitors_forces_live_off_before_starting(self):
        with patch.dict("os.environ", {
            "PUMP_FUN_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
        }), patch.object(worker.pumpfun_paper, "start_monitor", return_value=None) as pump, \
             patch.object(worker.established_strategy, "start_monitor", return_value=None) as established, \
             patch.object(worker.wallet_mirror_paper, "start_monitor", return_value=None) as mirror:
            self.assertEqual(worker.start_paper_monitors(), (None, None, None))
            self.assertEqual(os.environ["PUMP_FUN_LIVE_TRADING_ENABLED"], "false")
            self.assertEqual(os.environ["RAYDIUM_LIVE_TRADING_ENABLED"], "false")
            self.assertEqual(os.environ["RAYDIUM_LAUNCHLAB_LIVE_ENABLED"], "false")
        pump.assert_called_once()
        established.assert_called_once()
        mirror.assert_called_once()
        self.assertIsNone(worker._PAPER_MONITOR_THREADS["pumpfun"])
        self.assertIsNone(worker._PAPER_MONITOR_THREADS["established_coin"])
        self.assertIsNone(worker._PAPER_MONITOR_THREADS["wallet_mirror"])

    def test_paper_status_snapshot_is_sanitized_and_reports_paper_ledgers(self):
        pump_state = {
            "cash_sol": 0.9,
            "positions": {"mint-secret": {"mint": "mint-secret"}},
            "trades": [{"status": "paper_sold", "realized_pnl_sol": 0.02}],
        }
        established_state = {
            "position": {"symbol": "cbBTC", "mint": "hidden-mint", "live": False},
            "history": [
                {"mode": "paper", "pnl_lamports": 1234},
                {"mode": "live", "pnl_lamports": 9999},
            ],
        }
        with (
            patch.object(worker.pumpfun_paper, "load_state", return_value=pump_state),
            patch.object(worker.pumpfun_paper, "paper_summary", return_value={
                "cash_sol": 0.9, "open_positions": 1,
                "closed_positions": 1, "realized_pnl_sol": 0.02,
            }),
            patch.object(worker.established_strategy, "_load_state",
                         return_value=established_state),
            patch.object(worker.wallet_mirror_paper, "paper_summary", return_value={
                "enabled": False, "paper_only": True, "open_positions": 0,
                "closed_positions": 0, "realized_pnl_usd": 0.0,
            }),
        ):
            result = worker.paper_status_snapshot()
        self.assertEqual(result["pumpfun"]["open_positions"], 1)
        self.assertEqual(result["pumpfun"]["min_market_cap_sol"], 15.0)
        self.assertEqual(result["pumpfun"]["min_virtual_sol"], 10.0)
        self.assertEqual(result["pumpfun"]["max_unpriced_seconds"], 60)
        self.assertEqual(result["established_coin"]["position_mode"], "paper")
        self.assertEqual(result["established_coin"]["realized_paper_pnl_lamports"], 1234)
        self.assertNotIn("mint-secret", str(result))
        self.assertNotIn("hidden-mint", str(result))
        self.assertFalse(result["live_orders_enabled"])
        self.assertTrue(result["wallet_mirror_paper"]["paper_only"])
        self.assertFalse(result["monitors"]["wallet_mirror"])
        self.assertEqual(result["paper_execution_mode"], "simulation_only")
        self.assertFalse(result["monitors"]["pumpfun_price_poller"])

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

    def test_scan_once_runs_dec25_scanner_and_persistent_paper_ledger(self):
        opportunities = [{
            "market_id": "btc-window",
            "price_1": 0.49,
            "price_2": 0.50,
            "size_1": 30,
            "size_2": 30,
        }]
        state = {"cash": 985.15, "positions": {}, "settled_positions": [],
                 "trades": [], "seen_markets": []}
        with patch.object(worker.polymaker_scanner, "scan_markets",
                          return_value=opportunities) as scan, \
             patch.object(worker.polymaker_paper, "process_opportunities",
                          return_value=state) as process, \
             patch.object(worker.polymaker_paper, "paper_performance_summary",
                          return_value={"open_positions": 0, "settled_trades": 0,
                                        "realized_pnl": 0.0, "cash": 985.15}), \
             patch("builtins.print"):
            self.assertIs(worker.scan_once(), state)
        scan.assert_called_once_with()
        process.assert_called_once_with(opportunities)

    def test_polymarket_us_readonly_snapshot_reports_missing_credentials(self):
        self.assertEqual(
            worker.polymarket_us_readonly_snapshot({}),
            {
                "status": "credentials_missing",
                "error": "Polymarket US API Key ID and Secret Key are not configured.",
                "orders_submitted": False,
                "state_mutated": False,
            },
        )

    def test_polymarket_us_readonly_snapshot_uses_local_adapter_without_order_calls(self):
        class FakeClient:
            def __init__(self, env):
                self.env = env
                self.calls = []

            def get_account_balances(self):
                self.calls.append("balances")
                return {"balances": []}

            def get_portfolio_positions(self):
                self.calls.append("positions")
                return {"positions": []}

        clients = []

        def factory(env):
            client = FakeClient(env)
            clients.append(client)
            return client

        result = worker.polymarket_us_readonly_snapshot(
            {
                "POLYMARKET_US_API_KEY_ID": "test-key",
                "POLYMARKET_US_SECRET_KEY": "test-secret",
            },
            client_factory=factory,
        )
        self.assertEqual(clients[0].calls, ["balances", "positions"])
        self.assertEqual(result["status"], "read_only_account_snapshot")
        self.assertFalse(result["orders_submitted"])
        self.assertFalse(result["state_mutated"])


if __name__ == "__main__":
    unittest.main()
