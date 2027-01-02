import tempfile
import time
import unittest
from pathlib import Path

from rhythm_scalper import DESIGNATED_MINT, ScalperConfig
from rhythm_scalper_runner import (
    HistoricalCandleFeed, Ledger, MarketSnapshot, PaperRunner,
    aggregate_five_minute,
)


def cfg():
    return ScalperConfig(
        min_liquidity_usd=10000, min_volume_5m_usd=1000,
        min_buy_ratio=0.55, min_relative_volume=1.2,
        round_trip_cost_bps=150, take_profit_net_bps=100,
        stop_loss_net_bps=200, max_trade_usd=3.0,
    )


def make_one_minute(count=180, aligned=False):
    if aligned:
        last = int(time.time() // 300) * 300 - 60
    else:
        last = int(time.time() // 60) * 60 - 60
    first = last - (count - 1) * 60
    rows = []
    price = 0.0001
    for index in range(count):
        previous = price
        price *= 1.002
        volume = 100.0 * (1.8 if index >= count - 5 else 1.0)
        rows.append({
            "timestamp": first + index * 60,
            "open": previous,
            "high": price * 1.002,
            "low": previous * 0.998,
            "close": price,
            "volume": volume,
        })
    return rows


class FakeMarket:
    def __init__(self):
        self.data = {
            "pair_address": "pool-123", "price_usd": 0.0002,
            "liquidity_usd": 25000.0, "volume_5m_usd": 3000.0,
            "buys_m5": 12, "sells_m5": 2,
            "flow_metric": "transaction_count",
        }

    def refresh(self, force=False):
        return True


class FakeCandleFeed:
    def __init__(self):
        self.rows = make_one_minute()

    def refresh(self, pair_address):
        return self.rows, aggregate_five_minute(self.rows)


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return FakeResponse(self.payload)


class RhythmScalperRunnerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "paper.sqlite3"
        self.ledger = Ledger(self.path)

    def tearDown(self):
        self.ledger.close()
        self.tmp.cleanup()

    def test_market_snapshot_selects_highest_liquidity_designated_mint_pair(self):
        payload = {"pairs": [
            {"chainId": "ethereum", "pairAddress": "wrong-chain",
             "baseToken": {"address": DESIGNATED_MINT}, "liquidity": {"usd": 999999}},
            {"chainId": "solana", "pairAddress": "low-liq",
             "baseToken": {"address": DESIGNATED_MINT}, "liquidity": {"usd": 100}},
            {"chainId": "solana", "pairAddress": "best",
             "baseToken": {"address": DESIGNATED_MINT}, "priceUsd": "0.0002",
             "liquidity": {"usd": 20000}, "volume": {"m5": 2500},
             "txns": {"m5": {"buys": 12, "sells": 2}}},
        ]}
        session = FakeSession(payload)
        market = MarketSnapshot(session)
        self.assertTrue(market.refresh(force=True))
        self.assertEqual(market.data["pair_address"], "best")
        self.assertEqual(market.data["buys_m5"], 12)
        self.assertEqual(market.data["sells_m5"], 2)

    def test_market_snapshot_fails_closed_when_no_matching_pool(self):
        market = MarketSnapshot(FakeSession({"pairs": []}))
        self.assertFalse(market.refresh(force=True))
        self.assertEqual(market.data, {})

    def test_aggregate_five_minute_only_uses_complete_groups(self):
        rows = make_one_minute(10, aligned=True)
        rows.pop(3)
        five = aggregate_five_minute(rows)
        self.assertEqual(len(five), 1)
        self.assertEqual(five[0]["volume"], sum(
            row["volume"] for row in rows
            if int(row["timestamp"]) // 300 * 300 == five[0]["timestamp"]
        ))

    def test_gecko_feed_parses_real_ohlcv_and_aggregates(self):
        rows = make_one_minute(10, aligned=True)
        payload = {"data": {"attributes": {"ohlcv_list": [
            [row["timestamp"], row["open"], row["high"], row["low"], row["close"], row["volume"]]
            for row in reversed(rows)
        ]}}}
        session = FakeSession(payload)
        feed = HistoricalCandleFeed(session)
        one, five = feed.refresh("pool-123")
        self.assertEqual(len(one), 10)
        self.assertEqual(len(five), 2)
        self.assertIn("pool-123", session.calls[0][0])
        self.assertEqual(session.calls[0][1]["params"]["token"], "base")

    def test_low_volume_probe_is_isolated_and_keeps_three_dollar_cap(self):
        runner = PaperRunner(self.ledger, cfg(), FakeMarket(), FakeCandleFeed())
        profile = runner.experimental_profiles["low_volume_probe"]
        self.assertEqual(profile.min_liquidity_usd, 5000.0)
        self.assertEqual(profile.min_volume_5m_usd, 50.0)
        self.assertEqual(profile.min_buy_ratio, 0.45)
        self.assertEqual(profile.min_relative_volume, 0.80)
        self.assertEqual(profile.min_movement_score, 45.0)
        self.assertEqual(profile.max_trade_usd, 3.0)
        aggressive = runner.experimental_profiles["aggressive_probe"]
        self.assertEqual(aggressive.min_liquidity_usd, 5000.0)
        self.assertEqual(aggressive.min_volume_5m_usd, 50.0)
        self.assertEqual(aggressive.min_buy_ratio, 0.35)
        self.assertEqual(aggressive.min_relative_volume, 0.50)
        self.assertEqual(aggressive.min_movement_score, 20.0)
        self.assertEqual(aggressive.max_trade_usd, 3.0)
        self.assertEqual(runner.cfg.min_liquidity_usd, 10000.0)
        self.assertEqual(runner.cfg.min_volume_5m_usd, 1000.0)

    def test_runner_opens_paper_position_when_real_candle_data_confirms_entry(self):
        runner = PaperRunner(self.ledger, cfg(), FakeMarket(), FakeCandleFeed())
        result = runner.tick(force=True)
        self.assertIsNotNone(result)
        self.assertEqual(result["action"], "BUY")
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_order_submitted"])
        self.assertEqual(runner.state["position"]["budget_usd"], 3.0)
        self.assertEqual(
            self.ledger.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1
        )

    def test_runner_does_not_repeat_decision_for_same_closed_candle(self):
        runner = PaperRunner(self.ledger, cfg(), FakeMarket(), FakeCandleFeed())
        first = runner.tick(force=True)
        second = runner.tick(force=True)
        self.assertEqual(first["action"], "BUY")
        self.assertIsNone(second)
        self.assertEqual(
            self.ledger.db.execute("SELECT COUNT(*) FROM decisions").fetchone()[0], 1
        )

    def test_ledger_accepts_recently_published_closed_minute_candles(self):
        closed_bucket = int(time.time() // 60) * 60
        latest = closed_bucket - 180
        rows = []
        for index in range(40):
            price = 0.0001 + index * 0.000001
            rows.append({
                "timestamp": latest - (39 - index) * 60,
                "open": price, "high": price * 1.01,
                "low": price * 0.99, "close": price,
                "volume": 10.0,
            })
        self.ledger.upsert_candles(60, rows)
        result = self.ledger.candles(60)
        self.assertEqual(len(result), 40)
        self.assertEqual(result[-1]["timestamp"], latest)

    def test_ledger_rejects_stale_minute_candles(self):
        closed_bucket = int(time.time() // 60) * 60
        latest = closed_bucket - 300
        rows = []
        for index in range(40):
            price = 0.0001 + index * 0.000001
            rows.append({
                "timestamp": latest - (39 - index) * 60,
                "open": price, "high": price * 1.01,
                "low": price * 0.99, "close": price,
                "volume": 10.0,
            })
        self.ledger.upsert_candles(60, rows)
        self.assertEqual(self.ledger.candles(60), [])

    def test_state_survives_ledger_reopen(self):
        runner = PaperRunner(self.ledger, cfg(), FakeMarket(), FakeCandleFeed())
        runner.tick(force=True)
        self.ledger.save_state(runner.state)
        self.ledger.close()
        reopened = Ledger(self.path)
        try:
            self.assertEqual(reopened.load_state()["position"]["budget_usd"], 3.0)
        finally:
            reopened.close()


if __name__ == "__main__":
    unittest.main()
