import json
import os
import tempfile
import unittest
from urllib.parse import urlparse, parse_qs

from smart_money_hunter import (
    PAPER_BUY_USD,
    SmartMoneyHunter,
    WATCHED_WALLETS,
    _normalize_trade,
)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False

    def read(self):
        return json.dumps(self.payload).encode("utf-8")


def trade(wallet, side, tx, amount, price, timestamp_ms, mint="Mint111"):
    return {
        "tx": tx, "slot": 100, "swapIndex": 0, "time": timestamp_ms,
        "type": side, "wallet": wallet, "owner": wallet,
        "feePayer": wallet, "token": mint, "amount": amount,
        "priceUsd": price, "volumeUsd": amount * price,
        "marketCapUsd": 100000, "quoteAmount": amount * price,
        "quoteToken": "So11111111111111111111111111111111111111112",
        "program": "raydium", "platform": "test", "pools": ["Pool111"],
        "fees": {"totalUsd": 0.01}, "priceEstimated": False,
    }


class SmartMoneyHunterTests(unittest.TestCase):
    def setUp(self):
        self.tempdir = tempfile.TemporaryDirectory()
        self.db_path = os.path.join(self.tempdir.name, "hunter.sqlite3")
        self.now = [1_800_000_000]
        self.env = {
            "SMART_MONEY_HUNTER_ENABLED": "true",
            "SOLANA_TRACKER_API_KEY": "test-key",
        }
        self.feed = {}
        self.requests = []

        def opener(request, timeout=25):
            self.requests.append((request.full_url, request.get_header("X-api-key"), timeout))
            wallet = urlparse(request.full_url).path.split("/")[-2]
            return FakeResponse({
                "trades": self.feed.get(wallet, []),
                "hasNextPage": False,
                "nextCursor": None,
            })

        self.hunter = SmartMoneyHunter(
            db_path=self.db_path, env=self.env,
            clock=lambda: self.now[0], opener=opener,
        )

    def tearDown(self):
        self.hunter.stop()
        self.tempdir.cleanup()

    def test_missing_api_key_fails_closed(self):
        hunter = SmartMoneyHunter(
            db_path=os.path.join(self.tempdir.name, "missing.sqlite3"),
            env={"SMART_MONEY_HUNTER_ENABLED": "true"},
            clock=lambda: self.now[0],
        )
        with self.assertRaisesRegex(Exception, "api_key_missing"):
            hunter.poll_once()

    def test_fee_payer_only_trade_is_not_attributed_to_wallet(self):
        row = trade(WATCHED_WALLETS[0], "buy", "sig1", 5, 2, self.now[0] * 1000)
        row["owner"] = "DifferentOwner"
        self.assertIsNone(_normalize_trade(WATCHED_WALLETS[0], row))

    def test_poll_records_exact_wallet_trades_and_paper_mirrors_partial_sell(self):
        wallet = WATCHED_WALLETS[0]
        start_ms = self.now[0] * 1000
        buy = trade(wallet, "buy", "buy-signature", 100, 2, start_ms + 1000)
        self.feed[wallet] = [buy]

        result = self.hunter.poll_once()
        self.assertEqual(result["wallets_checked"], 3)
        self.assertEqual(result["new_events"], 1)
        self.assertEqual(len(self.requests), 3)
        self.assertTrue(all(item[1] == "test-key" for item in self.requests))

        # Repeated page is deduplicated by wallet + transaction + swap + mint + side.
        result = self.hunter.poll_once()
        self.assertEqual(result["new_events"], 0)

        self.now[0] += 3600
        sell = trade(wallet, "sell", "sell-signature", 25, 3, self.now[0] * 1000)
        self.feed[wallet] = [sell]
        result = self.hunter.poll_once()
        self.assertEqual(result["new_events"], 1)

        status = self.hunter.status()
        self.assertEqual(status["trade_events"], 2)
        self.assertEqual(status["watched_wallets"], 3)
        self.assertFalse(status["live_orders_enabled"])
        self.assertFalse(status["execution_enabled"])
        self.assertAlmostEqual(status["realized_paper_pnl_usd"], 0.375, places=6)
        self.assertEqual(PAPER_BUY_USD, 3.0)

    def test_disabled_by_default(self):
        hunter = SmartMoneyHunter(
            db_path=os.path.join(self.tempdir.name, "disabled.sqlite3"),
            env={"SOLANA_TRACKER_API_KEY": "test-key"},
            clock=lambda: self.now[0],
        )
        self.assertIsNone(hunter.start())
        self.assertEqual(hunter.status()["state"], "disabled")


if __name__ == "__main__":
    unittest.main()
