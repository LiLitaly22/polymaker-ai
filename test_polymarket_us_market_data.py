import unittest
from polymarket_us_market_data import (
    PUBLIC_GATEWAY,
    PolymarketUSMarketData,
    PublicMarketDataError,
)


class FakeResponse:
    ok = True
    status_code = 200
    def __init__(self, body):
        self.body = body
    def json(self):
        return self.body


class FakeSession:
    def __init__(self, response=None):
        self.response = response or FakeResponse({"markets": []})
        self.calls = []
    def get(self, url, **kwargs):
        self.calls.append((url, kwargs))
        return self.response


class PublicMarketDataTests(unittest.TestCase):
    def test_market_list_uses_public_gateway_without_credentials(self):
        session = FakeSession(FakeResponse({"markets": [{"slug": "btc-up-down"}]}))
        client = PolymarketUSMarketData(session=session)
        result = client.list_markets(active=True, closed=False)
        self.assertEqual(result["markets"][0]["slug"], "btc-up-down")
        self.assertEqual(session.calls[0][0], PUBLIC_GATEWAY + "/v1/markets")
        self.assertEqual(session.calls[0][1]["params"], {"active": True, "closed": False})

    def test_market_list_accepts_documented_filter_names(self):
        session = FakeSession()
        client = PolymarketUSMarketData(session=session)
        client.list_markets(
            id=[101], slug=["btc-up-down"], volumeNumMin=100,
            volumeNumMax=500, relatedTags=["crypto"],
        )
        self.assertEqual(session.calls[0][1]["params"], {
            "id": [101], "slug": ["btc-up-down"], "volumeNumMin": 100,
            "volumeNumMax": 500, "relatedTags": ["crypto"],
        })

    def test_market_list_rejects_undocumented_legacy_filter_names(self):
        client = PolymarketUSMarketData(session=FakeSession())
        for filters in ({"ids": [101]}, {"minVolume": 100}, {"tagIds": ["crypto"]}):
            with self.subTest(filters=filters):
                with self.assertRaises(PublicMarketDataError):
                    client.list_markets(**filters)

    def test_bbo_and_book_use_encoded_exact_slug(self):
        session = FakeSession(FakeResponse({"marketData": {}}))
        client = PolymarketUSMarketData(session=session)
        client.get_bbo("btc/up-down")
        client.get_order_book("btc/up-down")
        self.assertTrue(session.calls[0][0].endswith("/v1/markets/btc%2Fup-down/bbo"))
        self.assertTrue(session.calls[1][0].endswith("/v1/markets/btc%2Fup-down/book"))

    def test_rejects_unknown_filters_and_bad_slugs(self):
        client = PolymarketUSMarketData(session=FakeSession())
        with self.assertRaises(PublicMarketDataError):
            client.list_markets(arbitrary=True)
        with self.assertRaises(PublicMarketDataError):
            client.get_bbo(" ")

    def test_non_success_and_malformed_responses_fail_closed(self):
        bad_status = FakeResponse({})
        bad_status.ok = False
        bad_status.status_code = 503
        with self.assertRaises(PublicMarketDataError):
            PolymarketUSMarketData(session=FakeSession(bad_status)).list_markets()
        with self.assertRaises(PublicMarketDataError):
            PolymarketUSMarketData(session=FakeSession(FakeResponse([]))).list_markets()


if __name__ == "__main__":
    unittest.main()
