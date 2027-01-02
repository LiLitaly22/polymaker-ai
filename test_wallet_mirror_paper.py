import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import wallet_mirror_paper as mirror


WALLET = "5KhMUK6yK6FtDkXVmS5Tdy3Jnkd8yuRuUKWQKmGua1WV"
TOKEN = "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"


def buy_trade(tx="buy-1", timestamp=1_900_000_000):
    return {
        "tx": tx,
        "swapIndex": 0,
        "timestamp": timestamp,
        "type": "buy",
        "wallet": {"owner": WALLET, "feePayer": "different-fee-payer"},
        "token": {"mint": TOKEN, "symbol": "POPCAT", "name": "Popcat"},
        "from": {"mint": mirror.SOL_MINT, "symbol": "SOL"},
        "to": {"mint": TOKEN, "symbol": "POPCAT"},
        "priceUsd": 0.5,
        "volumeUsd": 57.34,
        "amount": 100.0,
        "platform": "pumpfun",
    }


def sell_trade(tx="sell-1", timestamp=1_900_000_010):
    trade = buy_trade(tx=tx, timestamp=timestamp)
    trade["type"] = "sell"
    trade["from"] = {"mint": TOKEN, "symbol": "POPCAT"}
    trade["to"] = {"mint": mirror.SOL_MINT, "symbol": "SOL"}
    trade["priceUsd"] = 0.6
    trade["volumeUsd"] = 75.0
    trade["amount"] = 25.0
    return trade


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, params=None, headers=None, timeout=None):
        self.calls.append((url, params, headers, timeout))
        if not self.responses:
            raise AssertionError("unexpected HTTP request: " + url)
        return self.responses.pop(0)


class WalletMirrorPaperTests(unittest.TestCase):
    def setUp(self):
        self.now = datetime(2030, 3, 17, 12, 0, tzinfo=timezone.utc)
        self.state = mirror.new_state(WALLET)
        self.tempdir = TemporaryDirectory()
        self.addCleanup(self.tempdir.cleanup)
        self.state_path_patch = patch.object(
            mirror, "STATE_PATH", Path(self.tempdir.name) / "mirror-state.json"
        )
        self.state_path_patch.start()
        self.addCleanup(self.state_path_patch.stop)

    def test_parser_uses_owner_not_fee_payer(self):
        parsed = mirror._parse_trade(buy_trade(), WALLET)
        self.assertEqual(parsed["side"], "buy")
        self.assertEqual(parsed["mint"], TOKEN)
        self.assertIsNone(mirror._parse_trade({
            **buy_trade(),
            "wallet": {"owner": "another-owner", "feePayer": WALLET},
        }, WALLET))


    def test_trade_identity_is_stable_when_provider_timestamp_changes(self):
        first = mirror._parse_trade(buy_trade(timestamp=1_900_000_000), WALLET)
        second = mirror._parse_trade(buy_trade(timestamp=1_900_000_005), WALLET)
        self.assertEqual(first["id"], second["id"])

    def test_first_poll_seeds_history_without_backfilling_old_buys(self):
        session = FakeSession([FakeResponse({"trades": [buy_trade()]})])
        with patch.object(mirror, "API_KEY", "test-key"):
            result = mirror.poll_once(self.state, session, now=self.now)
        self.assertEqual(result["seeded"], 1)
        self.assertEqual(result["buys"], 0)
        self.assertTrue(self.state["initialized"])
        self.assertEqual(self.state["open_positions"], [])

    def test_new_source_buy_creates_fixed_100_dollar_lot_with_30_minute_exit(self):
        self.state["initialized"] = True
        session = FakeSession([FakeResponse({"trades": [buy_trade()]})])
        with patch.object(mirror, "API_KEY", "test-key"):
            result = mirror.poll_once(self.state, session, now=self.now)
        self.assertEqual(result["buys"], 1)
        lot = self.state["open_positions"][0]
        self.assertEqual(lot["paper_buy_usd"], 100.0)
        self.assertEqual(lot["hold_seconds"], 1800)
        self.assertEqual(lot["entry_price_source"], "source_wallet_trade_price")
        self.assertEqual(
            mirror._parse_time(lot["exit_at"]),
            self.now + timedelta(seconds=1800),
        )
        self.assertAlmostEqual(lot["entry_price_usd"], 0.5025)

    def test_buy_is_skipped_when_paper_cash_cannot_cover_fixed_budget(self):
        self.state["initialized"] = True
        self.state["cash_usd"] = 50.0
        session = FakeSession([FakeResponse({"trades": [buy_trade()]})])
        with patch.object(mirror, "API_KEY", "test-key"):
            result = mirror.poll_once(self.state, session, now=self.now)
        self.assertEqual(result["buys"], 0)
        self.assertEqual(self.state["open_positions"], [])
        self.assertEqual(
            self.state["skipped_trades"][-1]["reason"], "insufficient_paper_cash"
        )

    def test_source_sell_mirrors_proportional_paper_exit(self):
        self.state["initialized"] = True
        self.state["open_positions"] = [{
            "lot_id": "existing",
            "mint": TOKEN,
            "symbol": "POPCAT",
            "opened_at": mirror._utc_iso(self.now),
            "exit_at": mirror._utc_iso(self.now.timestamp() + 1800),
            "paper_buy_usd": 100.0,
            "entry_fee_usd": 0.3,
            "entry_price_usd": 0.5,
            "tokens": 200.0,
            "source_remaining_tokens": 100.0,
            "remaining_cost_usd": 100.3,
            "realized_pnl_usd": 0.0,
            "last_price_usd": 0.5,
        }]
        session = FakeSession([FakeResponse({"trades": [sell_trade()]})])
        with patch.object(mirror, "API_KEY", "test-key"):
            result = mirror.poll_once(self.state, session, now=self.now)
        self.assertEqual(result["sells"], 1)
        self.assertEqual(len(self.state["open_positions"]), 1)
        lot = self.state["open_positions"][0]
        self.assertAlmostEqual(lot["tokens"], 150.0)
        self.assertAlmostEqual(lot["source_remaining_tokens"], 75.0)
        self.assertEqual(len(self.state["realized_exits"]), 1)
        self.assertAlmostEqual(self.state["realized_exits"][0]["sell_fraction_pct"], 25.0)
        self.assertEqual(self.state["closed_positions"], [])

    def test_due_lot_exits_at_current_token_price_after_30_minutes(self):
        self.state["initialized"] = True
        opened = self.now - timedelta(seconds=1800)
        self.state["open_positions"] = [{
            "lot_id": "due-lot",
            "mint": TOKEN,
            "symbol": "POPCAT",
            "opened_at": mirror._utc_iso(opened),
            "exit_at": mirror._utc_iso(self.now - timedelta(seconds=1)),
            "paper_buy_usd": 100.0,
            "entry_fee_usd": 0.3,
            "entry_price_usd": 0.5,
            "tokens": 200.0,
            "last_price_usd": 0.5,
        }]
        session = FakeSession([
            FakeResponse({"trades": []}),
            FakeResponse({"price": {"usd": 0.6}}),
        ])
        with patch.object(mirror, "API_KEY", "test-key"):
            result = mirror.poll_once(self.state, session, now=self.now)
        self.assertEqual(result["closed"], 1)
        self.assertEqual(self.state["open_positions"], [])
        closed = self.state["closed_positions"][0]
        self.assertEqual(closed["exit_reason"], "fixed_30m_time_exit")
        self.assertEqual(closed["exit_price_source"], "solana_tracker_token_price")
        self.assertGreater(closed["pnl_usd"], 0)

    def test_due_lot_waits_when_exit_price_is_unavailable(self):
        self.state["initialized"] = True
        self.state["open_positions"] = [{
            "lot_id": "due-lot",
            "mint": TOKEN,
            "symbol": "POPCAT",
            "opened_at": mirror._utc_iso(self.now - timedelta(seconds=1800)),
            "exit_at": mirror._utc_iso(self.now - timedelta(seconds=1)),
            "paper_buy_usd": 100.0,
            "entry_fee_usd": 0.3,
            "entry_price_usd": 0.5,
            "tokens": 200.0,
            "last_price_usd": 0.5,
        }]
        session = FakeSession([
            FakeResponse({"trades": []}),
            FakeResponse({"pools": []}),
        ])
        with patch.object(mirror, "API_KEY", "test-key"):
            result = mirror.poll_once(self.state, session, now=self.now)
        self.assertEqual(result["closed"], 0)
        self.assertEqual(len(self.state["open_positions"]), 1)
        self.assertTrue(self.state["open_positions"][0]["exit_pending"])

    def test_summary_does_not_expose_source_wallet_address(self):
        summary = mirror.paper_summary(self.state)
        self.assertTrue(summary["paper_only"])
        self.assertNotIn(WALLET, str(summary))


if __name__ == "__main__":
    unittest.main()
