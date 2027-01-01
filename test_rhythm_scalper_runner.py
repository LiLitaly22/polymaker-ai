import tempfile
import unittest
from pathlib import Path

from rhythm_scalper import DESIGNATED_MINT, ScalperConfig
from rhythm_scalper_runner import Ledger, PaperRunner


class FakeMarket:
    def __init__(self):
        self.data = {"sol_usd": 150.0, "liquidity_usd": 25000.0,
                     "volume_5m_usd": 3000.0, "price_usd": 0.0001}

    def refresh(self, force=False):
        return True


def cfg():
    return ScalperConfig(
        min_liquidity_usd=10000, min_volume_5m_usd=1000,
        min_buy_ratio=0.55, min_relative_volume=1.2,
        round_trip_cost_bps=150, take_profit_net_bps=100,
        stop_loss_net_bps=200, max_trade_usd=3.0,
    )


class PaperRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.ledger = Ledger(Path(self.tmp.name) / "paper.sqlite3")
        self.runner = PaperRunner(self.ledger, cfg())
        self.runner.market = FakeMarket()

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def event(self, **overrides):
        data = {
            "type": "tokenTrade", "mint": DESIGNATED_MINT,
            "txType": "buy", "tokenAmount": 1000000,
            "solAmount": 0.01, "signature": "sig-unique-1",
        }
        data.update(overrides)
        return data

    def test_wrong_mint_is_ignored(self):
        self.runner.handle_trade(self.event(mint="not-the-designated-mint"))
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 0)

    def test_valid_trade_is_persisted_and_builds_both_candles(self):
        self.runner.handle_trade(self.event())
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM candles").fetchone()[0], 2)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1)

    def test_duplicate_signature_is_ignored(self):
        event = self.event()
        self.runner.handle_trade(event)
        self.runner.handle_trade(event)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 1)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM candles").fetchone()[0], 2)

    def test_sell_event_is_counted_as_sell_flow(self):
        self.runner.handle_trade(self.event(txType="sell", signature="sig-sell"))
        self.assertEqual(self.runner.flow[-1][1], "sell")


    def test_event_without_unique_signature_is_ignored(self):
        event = self.event()
        event.pop("signature")
        self.runner.handle_trade(event)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM events").fetchone()[0], 0)
        self.assertEqual(self.ledger.db.execute("SELECT COUNT(*) FROM candles").fetchone()[0], 0)

    def test_state_survives_ledger_reopen(self):
        self.runner.state["trades"].append({"paper_only": True, "realized_net_pnl_usd": 0.12})
        self.ledger.save_state(self.runner.state)
        path = Path(self.tmp.name) / "paper.sqlite3"
        self.ledger.close()
        reopened = Ledger(path)
        try:
            state = reopened.load_state()
            self.assertEqual(len(state["trades"]), 1)
            self.assertEqual(state["mint"], DESIGNATED_MINT)
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
