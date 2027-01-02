import unittest
from datetime import datetime, timedelta, timezone

from polymarket_us_scanner import (
    MarketScanError,
    discover_btc_markets,
    fetch_btc_market_snapshots,
)


NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone.utc)


def market(slug="btc-window", symbol="btc", end="2026-12-31T12:10:00Z"):
    return {
        "id": "123",
        "slug": slug,
        "question": "Bitcoin Up or Down?",
        "active": True,
        "closed": False,
        "archived": False,
        "assetPriceTerms": {"asset": {"symbol": symbol}, "windowEnd": end},
        "marketSides": [
            {"identifier": "yes", "description": "Up", "long": True, "tradable": True},
            {"identifier": "no", "description": "Down", "long": False, "tradable": True},
        ],
    }


class FakeClient:
    def __init__(self, markets, bbo=None):
        self.markets = markets
        self.bbo = bbo or {}
        self.list_calls = []
        self.bbo_calls = []

    def list_markets(self, **filters):
        self.list_calls.append(filters)
        return {"markets": self.markets}

    def get_bbo(self, slug):
        self.bbo_calls.append(slug)
        return self.bbo[slug]


class PolymarketUSScannerTests(unittest.TestCase):
    def test_discovers_only_btc_binary_tradable_markets_ending_within_window(self):
        non_binary = market("not-binary")
        non_binary["marketSides"] = non_binary["marketSides"] + [
            {"identifier": "extra", "description": "Extra", "long": True, "tradable": True}
        ]
        client = FakeClient([
            market(),
            dict(market("eth-window", "eth"), question="Ethereum Up or Down?"),
            market("too-late", "btc", "2026-12-31T12:25:00Z"),
            non_binary,
        ])
        result = discover_btc_markets(client, NOW)
        self.assertEqual([item["slug"] for item in result], ["btc-window"])
        self.assertEqual(client.list_calls, [{
            "limit": 500, "active": True, "closed": False, "archived": False
        }])

    def test_reports_why_btc_candidates_were_filtered(self):
        next_window = market()
        next_window["id"] = "btc-in-window"
        next_window["assetPriceTerms"]["marketType"] = "ASSET_PRICE_MARKET_TYPE_UP_DOWN"
        eth_window = market("eth-window", "eth")
        eth_window["id"] = "eth-window-id"
        eth_window["question"] = "Ethereum Up or Down?"
        too_late = market("too-late", "btc", "2026-12-31T12:25:00Z")
        too_late["id"] = "btc-too-late"
        client = FakeClient([next_window, eth_window, too_late])
        diagnostics = {}
        result = discover_btc_markets(client, NOW, diagnostics=diagnostics)
        self.assertEqual(len(result), 1)
        self.assertEqual(diagnostics["pages_fetched"], 1)
        self.assertEqual(diagnostics["markets_returned"], 3)
        self.assertEqual(diagnostics["btc_asset_markets"], 2)
        self.assertEqual(diagnostics["btc_markets_in_window"], 1)
        self.assertEqual(diagnostics["tradable_binary_btc_markets"], 1)
        self.assertIn("assetPriceTerms", diagnostics["sample_market_keys"])
        self.assertEqual(diagnostics["sample_question"], "Bitcoin Up or Down?")
        self.assertEqual(
            diagnostics["next_btc_updown_window"]["minutes_until_end"], 10.0
        )

    def test_search_finds_btc_market_when_general_pages_are_sports_only(self):
        row = market("bitcoin-up-down", "eth")
        row["assetPriceTerms"] = None
        row["question"] = "Bitcoin Up or Down?"
        row["endDate"] = (NOW + timedelta(minutes=5)).isoformat()
        class SearchClient(FakeClient):
            def search(self, query, limit):
                self.assertions = (query, limit)
                return {"events": [{"markets": [row]}]}
        client = SearchClient([])
        result = discover_btc_markets(client, NOW)
        self.assertEqual([item["slug"] for item in result], ["bitcoin-up-down"])
        self.assertEqual(client.assertions, ("Bitcoin", 100))

    def test_paginates_past_a_full_first_page(self):
        first_page = []
        for index in range(500):
            row = market(f"eth-{index}", "eth")
            row["question"] = "Ethereum Up or Down?"
            row["id"] = str(index)
            first_page.append(row)
        second = market("btc-on-page-two")
        second["id"] = "500"
        second_page = [second]
        class PaginatedClient:
            def __init__(self):
                self.offsets = []
            def list_markets(self, **filters):
                offset = filters.get("offset", 0)
                self.offsets.append(offset)
                return {"markets": first_page if offset == 0 else second_page}
        client = PaginatedClient()
        result = discover_btc_markets(client, NOW)
        self.assertEqual([item["slug"] for item in result], ["btc-on-page-two"])
        self.assertEqual(client.offsets, [0, 500])

    def test_rejects_naive_clock_and_invalid_window(self):
        with self.assertRaises(ValueError):
            discover_btc_markets(FakeClient([]), datetime(2026, 12, 31, 12))
        with self.assertRaises(ValueError):
            discover_btc_markets(FakeClient([]), NOW, window_minutes=0)

    def test_missing_markets_array_fails_closed(self):
        class BadClient:
            def list_markets(self, **filters):
                return {}
        with self.assertRaises(MarketScanError):
            discover_btc_markets(BadClient(), NOW)

    def test_fetches_bbo_and_marks_snapshot_observational_only(self):
        slug = "btc-window"
        client = FakeClient([market(slug)], {
            slug: {"marketData": {
                "marketSlug": slug,
                "state": "MARKET_STATE_OPEN",
                "bestBid": {"value": 0.48, "currency": "USD"},
                "bestAsk": {"value": 0.52, "currency": "USD"},
                "longQuote": {"value": 0.50, "currency": "USD"},
                "shortQuote": {"value": 0.50, "currency": "USD"},
                "lastTradePx": {"value": 0.51, "currency": "USD"},
                "bidDepth": 12,
                "askDepth": 9,
                "lastPriceSample": {"ts": "2026-12-31T11:59:59Z"},
            }}
        })
        result = fetch_btc_market_snapshots(client, NOW)
        self.assertEqual(client.bbo_calls, [slug])
        self.assertEqual(result[0]["best_bid_usd"], "0.48")
        self.assertEqual(result[0]["best_ask_usd"], "0.52")
        self.assertEqual(result[0]["bid_depth"], 12)
        self.assertFalse(result[0]["paper_trade_eligible"])

    def test_skips_wrong_slug_or_non_open_market(self):
        slug = "btc-window"
        for data in (
            {"marketSlug": "wrong", "state": "MARKET_STATE_OPEN"},
            {"marketSlug": slug, "state": "MARKET_STATE_SUSPENDED"},
        ):
            client = FakeClient([market(slug)], {slug: {"marketData": data}})
            self.assertEqual(fetch_btc_market_snapshots(client, NOW), [])

    def test_bad_prices_are_not_converted(self):
        slug = "btc-window"
        client = FakeClient([market(slug)], {slug: {"marketData": {
            "marketSlug": slug,
            "state": "MARKET_STATE_OPEN",
            "bestBid": {"value": "NaN", "currency": "USD"},
            "bestAsk": {"value": 1.2, "currency": "USD"},
        }}})
        result = fetch_btc_market_snapshots(client, NOW)
        self.assertIsNone(result[0]["best_bid_usd"])
        self.assertIsNone(result[0]["best_ask_usd"])


if __name__ == "__main__":
    unittest.main()
