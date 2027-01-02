import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import pumpfun_paper as pump


class PumpFunPaperTests(unittest.TestCase):
    def setUp(self):
        self.state = pump._new_state()

    def test_create_event_opens_separate_sol_paper_position(self):
        result = pump.process_event({
            "txType": "create", "mint": "mint-1",
            "traderPublicKey": "dev-1", "marketCapSol": 20,
            "vSolInBondingCurve": 30, "initialBuy": 1000,
            "name": "Test", "symbol": "TST",
        }, self.state)
        self.assertEqual(result, "paper_bought")
        self.assertIn("mint-1", self.state["positions"])
        self.assertEqual(self.state["cash_sol"], 0.99)
        self.assertEqual(self.state["positions"]["mint-1"]["creator_wallet"], "dev-1")

    def test_only_creator_sell_closes_position(self):
        pump.process_event({
            "txType": "create", "mint": "mint-1",
            "traderPublicKey": "dev-1", "marketCapSol": 20,
            "vSolInBondingCurve": 30, "initialBuy": 1000,
        }, self.state)
        wrong = pump.process_event({
            "txType": "sell", "mint": "mint-1",
            "traderPublicKey": "other", "marketCapSol": 25,
        }, self.state)
        self.assertEqual(wrong, "hold")
        self.assertIn("mint-1", self.state["positions"])
        creator_sell = pump.process_event({
            "txType": "sell", "mint": "mint-1",
            "traderPublicKey": "dev-1", "marketCapSol": 25,
        }, self.state)
        self.assertEqual(creator_sell, "hold")
        self.assertIn("mint-1", self.state["positions"])

        entry = self.state["positions"]["mint-1"]["entry_price_sol"]
        sold = pump.process_market_price(self.state, "mint-1", entry * 1.5)
        self.assertEqual(sold, "paper_sold")
        self.assertNotIn("mint-1", self.state["positions"])
        self.assertEqual(len(self.state["trades"]), 2)

    def test_duplicate_create_is_not_bought_twice(self):
        event = {
            "txType": "create", "mint": "mint-1",
            "traderPublicKey": "dev-1", "marketCapSol": 20,
            "vSolInBondingCurve": 30, "initialBuy": 1000,
        }
        self.assertEqual(pump.process_event(event, self.state), "paper_bought")
        self.assertEqual(pump.process_event(event, self.state), "duplicate")
        self.assertEqual(len(self.state["positions"]), 1)

    def test_rejects_low_liquidity_and_bad_values(self):
        event = {
            "txType": "create", "mint": "mint-1",
            "traderPublicKey": "dev-1", "marketCapSol": 20,
            "vSolInBondingCurve": 1, "initialBuy": 1000,
        }
        self.assertEqual(pump.process_event(event, self.state), "rejected")
        self.assertEqual(self.state["cash_sol"], 1.0)

    def test_state_persists_atomically(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "paper.json")
            pump.save_state(self.state, path)
            loaded = pump.load_state(path)
            self.assertEqual(loaded["cash_sol"], 1.0)
            self.assertEqual(loaded["positions"], {})

    def test_price_preflight_rejects_launch_without_helius_curve_quote(self):
        with patch.object(pump, "REQUIRE_PRICE_PREFLIGHT", True), \
             patch.object(pump, "solana_bonding_curve_price", return_value=None):
            result = pump.process_event({
                "txType": "create", "mint": "mint-no-curve",
                "traderPublicKey": "dev-no-curve", "marketCapSol": 20,
                "vSolInBondingCurve": 30,
            }, self.state)
        self.assertEqual(result, "rejected_no_verified_curve_price")
        self.assertNotIn("mint-no-curve", self.state["positions"])

    def test_price_preflight_uses_verified_helius_curve_quote(self):
        with patch.object(pump, "REQUIRE_PRICE_PREFLIGHT", True), \
             patch.object(pump, "solana_bonding_curve_price", return_value=0.00000001):
            result = pump.process_event({
                "txType": "create", "mint": "mint-with-curve",
                "traderPublicKey": "dev-with-curve", "marketCapSol": 20,
                "vSolInBondingCurve": 30,
            }, self.state)
        self.assertEqual(result, "paper_bought")
        position = self.state["positions"]["mint-with-curve"]
        self.assertEqual(position["entry_price_sol"], 0.00000001)
        self.assertEqual(position["entry_price_source"], "helius_solana_rpc_curve")

    def test_rejects_low_market_cap_launches(self):
        result = pump.process_event({
            "txType": "create", "mint": "mint-too-small",
            "traderPublicKey": "dev-small", "marketCapSol": 14.99,
            "vSolInBondingCurve": 30,
        }, self.state)
        self.assertEqual(result, "rejected")
        self.assertEqual(self.state["positions"], {})
        self.assertEqual(self.state["cash_sol"], pump.STARTING_CASH_SOL)

    def test_allows_three_concurrent_paper_positions(self):
        for index in range(3):
            result = pump.process_event({
                "txType": "create", "mint": f"mint-{index}",
                "traderPublicKey": f"dev-{index}", "marketCapSol": 20,
                "vSolInBondingCurve": 30,
            }, self.state)
            self.assertEqual(result, "paper_bought")
        self.assertEqual(len(self.state["positions"]), 3)
        self.assertEqual(
            pump.process_event({
                "txType": "create", "mint": "mint-overflow",
                "traderPublicKey": "dev-overflow", "marketCapSol": 20,
                "vSolInBondingCurve": 30,
            }, self.state),
            "slot_busy",
        )

    def test_public_price_poll_take_profit_closes_position(self):
        pump.process_event({
            "txType": "create", "mint": "mint-price",
            "traderPublicKey": "dev-price", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        position = self.state["positions"]["mint-price"]
        result = pump.process_market_price(
            self.state, "mint-price", position["entry_price_sol"] * 1.51
        )
        self.assertEqual(result, "paper_sold")
        self.assertEqual(self.state["trades"][-1]["exit_reason"], "take_profit_50_percent")

    def test_public_price_poll_does_not_stop_out_below_target(self):
        pump.process_event({
            "txType": "create", "mint": "mint-stop",
            "traderPublicKey": "dev-stop", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        position = self.state["positions"]["mint-stop"]
        result = pump.process_market_price(
            self.state, "mint-stop", position["entry_price_sol"] * 0.49
        )
        self.assertEqual(result, "hold")
        self.assertIn("mint-stop", self.state["positions"])

    def test_public_price_poll_time_exit_closes_after_one_hour(self):
        from datetime import datetime, timedelta, timezone
        pump.process_event({
            "txType": "create", "mint": "mint-time",
            "traderPublicKey": "dev-time", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        position = self.state["positions"]["mint-time"]
        now = datetime.now(timezone.utc) + timedelta(seconds=3601)
        result = pump.process_market_price(
            self.state, "mint-time", position["entry_price_sol"] * 1.02, now=now
        )
        self.assertEqual(result, "paper_sold")
        self.assertEqual(self.state["trades"][-1]["exit_reason"], "time_exit_60m")

    def test_solana_rpc_curve_price_validates_owner_discriminator_and_reserves(self):
        import base64
        import struct
        raw = bytearray(49)
        raw[:8] = pump.BONDING_CURVE_DISCRIMINATOR
        struct.pack_into("<Q", raw, 8, 1_000_000_000_000_000)
        struct.pack_into("<Q", raw, 16, 30_000_000_000)
        raw[48] = 0
        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return {"result": {"value": {
                    "owner": pump.PUMP_PROGRAM_ID,
                    "data": [base64.b64encode(raw).decode("ascii"), "base64"],
                }}}
        class Session:
            def post(self, url, json, timeout):
                self.request = json
                return Response()
        with patch.dict("os.environ", {"SOLANA_RPC_URL": "https://rpc.example"}):
            price = pump.solana_bonding_curve_price(pump.SOL_MINT, Session())
        self.assertAlmostEqual(price, 0.00000003)

    def test_pumpfun_curve_price_uses_virtual_sol_and_token_reserves(self):
        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return {
                    "complete": False,
                    "quote_mint": pump.SOL_MINT,
                    "virtual_sol_reserves": "30000000000",
                    "virtual_token_reserves": "1000000000000000",
                }
        class Session:
            def get(self, url, timeout, headers=None):
                self.url = url
                return Response()
        price = pump.pumpfun_bonding_curve_price("mint-curve", Session())
        self.assertAlmostEqual(price, 0.00000003)

    def test_unpriced_position_is_not_falsely_closed_at_entry_price(self):
        from datetime import datetime, timedelta, timezone
        pump.process_event({
            "txType": "create", "mint": "mint-unpriced",
            "traderPublicKey": "dev-unpriced", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        position = self.state["positions"]["mint-unpriced"]
        now = datetime.now(timezone.utc)
        position["opened_at"] = (
            now - timedelta(seconds=pump.MAX_HOLD_SECONDS + 1)
        ).isoformat()
        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return []
        class Session:
            def get(self, url, timeout, headers=None):
                return Response()
        with patch.dict("os.environ", {"SOLANA_RPC_URL": ""}):
            result = pump.poll_open_positions_once(self.state, Session(), now=now)
        self.assertEqual(result["mint-unpriced"], "one_hour_exit_due_but_price_unavailable_hold_for_verified_quote")
        self.assertIn("mint-unpriced", self.state["positions"])

    def test_public_price_poll_uses_verified_sol_quote_and_deepest_pool(self):
        pump.process_event({
            "txType": "create", "mint": "mint-poll",
            "traderPublicKey": "dev-poll", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        entry = self.state["positions"]["mint-poll"]["entry_price_sol"]
        class Response:
            def raise_for_status(self):
                return None
            def json(self):
                return [
                    {"chainId": "solana", "baseToken": {"address": "mint-poll"},
                     "quoteToken": {"address": pump.SOL_MINT}, "priceNative": str(entry * 1.51),
                     "liquidity": {"usd": 1000}},
                    {"chainId": "solana", "baseToken": {"address": "mint-poll"},
                     "quoteToken": {"address": pump.SOL_MINT}, "priceNative": str(entry * 1.52),
                     "liquidity": {"usd": 2000}},
                    {"chainId": "solana", "baseToken": {"address": "mint-poll"},
                     "quoteToken": {"address": "not-sol"}, "priceNative": str(entry * 2),
                     "liquidity": {"usd": 999999}},
                ]
        class Session:
            def get(self, url, timeout, headers=None):
                self.url = url
                return Response()
        result = pump.poll_open_positions_once(self.state, Session())
        self.assertEqual(result["mint-poll"], "paper_sold:dexscreener_sol_pool")
        self.assertEqual(self.state["trades"][-1]["exit_reason"], "take_profit_50_percent")

    def test_recovers_legacy_multi_position_state_and_archives_it(self):
        with tempfile.TemporaryDirectory() as directory:
            path = str(Path(directory) / "paper.json")
            legacy = pump._new_state()
            legacy["cash_sol"] = 0.0
            legacy["positions"] = {
                f"mint-{i}": {"mint": f"mint-{i}", "status": "paper_open"}
                for i in range(100)
            }
            legacy["trades"] = [{"status": "paper_sold", "realized_pnl_sol": 0.1}]
            legacy["creator_wallets"] = [f"creator-{i}" for i in range(100)]
            pump.save_state(legacy, path)

            recovered = pump.load_state(path)

            self.assertEqual(recovered["positions"], {})
            self.assertEqual(recovered["cash_sol"], pump.STARTING_CASH_SOL)
            self.assertEqual(recovered["creator_wallets"], [])
            self.assertEqual(len(recovered["trades"]), 1)
            self.assertEqual(len(list(Path(directory).glob("paper.json.legacy-*.json"))), 1)

    def test_take_profit_at_50_percent_closes_on_any_token_trade(self):
        pump.process_event({
            "txType": "create", "mint": "mint-tp",
            "traderPublicKey": "dev-1", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        event_result = pump.process_event({
            "txType": "buy", "mint": "mint-tp",
            "traderPublicKey": "buyer-2", "marketCapSol": 30,
        }, self.state)
        self.assertEqual(event_result, "hold")
        self.assertIn("mint-tp", self.state["positions"])

        entry = self.state["positions"]["mint-tp"]["entry_price_sol"]
        result = pump.process_market_price(self.state, "mint-tp", entry * 1.5)
        self.assertEqual(result, "paper_sold")
        closed = self.state["trades"][-1]
        self.assertEqual(closed["exit_reason"], "take_profit_50_percent")
        self.assertGreater(closed["realized_pnl_sol"], 0)

    def test_non_creator_sell_below_target_does_not_close(self):
        pump.process_event({
            "txType": "create", "mint": "mint-hold",
            "traderPublicKey": "dev-1", "marketCapSol": 20,
            "vSolInBondingCurve": 30,
        }, self.state)
        result = pump.process_event({
            "txType": "sell", "mint": "mint-hold",
            "traderPublicKey": "other", "marketCapSol": 22,
        }, self.state)
        self.assertEqual(result, "hold")
        self.assertIn("mint-hold", self.state["positions"])


    def test_paper_summary_reports_win_rate_holds_profit_factor_and_exit_reasons(self):
        state = {
            "cash_sol": 1.0,
            "positions": {},
            "trades": [
                {
                    "status": "paper_sold", "cost_sol": 0.1,
                    "realized_pnl_sol": 0.02,
                    "opened_at": "2027-01-01T00:00:00+00:00",
                    "sold_at": "2027-01-01T00:10:00+00:00",
                    "exit_reason": "take_profit_50_percent",
                },
                {
                    "status": "paper_sold", "cost_sol": 0.1,
                    "realized_pnl_sol": -0.01,
                    "opened_at": "2027-01-01T00:00:00+00:00",
                    "sold_at": "2027-01-01T00:10:00+00:00",
                    "exit_reason": "stop_loss_20_percent",
                },
            ],
        }
        summary = pump.paper_summary(state)
        self.assertEqual(summary["wins"], 1)
        self.assertEqual(summary["losses"], 1)
        self.assertEqual(summary["win_rate_pct"], 50.0)
        self.assertEqual(summary["average_return_pct"], 5.0)
        self.assertEqual(summary["average_hold_minutes"], 10.0)
        self.assertEqual(summary["profit_factor"], 2.0)
        self.assertEqual(summary["max_drawdown_sol"], 0.01)
        self.assertEqual(summary["exit_reasons"]["take_profit_50_percent"], 1)

if __name__ == "__main__":
    unittest.main()
