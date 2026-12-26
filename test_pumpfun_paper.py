import tempfile
import unittest
from pathlib import Path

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
        sold = pump.process_event({
            "txType": "sell", "mint": "mint-1",
            "traderPublicKey": "dev-1", "marketCapSol": 25,
        }, self.state)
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
        result = pump.process_event({
            "txType": "buy", "mint": "mint-tp",
            "traderPublicKey": "buyer-2", "marketCapSol": 30,
        }, self.state)
        self.assertEqual(result, "paper_sold")
        self.assertNotIn("mint-tp", self.state["positions"])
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


if __name__ == "__main__":
    unittest.main()
