import unittest
from unittest.mock import Mock, patch

import dynamic_coin_discovery as discovery


class DynamicCoinDiscoveryTests(unittest.TestCase):
    def setUp(self):
        discovery._CACHE_AT = 0.0
        discovery._CACHE = []

    def _pair(self, mint, symbol, *, age_days=60, market_cap=2_000_000,
              liquidity=250_000, volume=100_000):
        return {
            "chainId": "solana",
            "pairAddress": "pool-" + mint,
            "dexId": "raydium",
            "pairCreatedAt": int((1_900_000_000 - age_days * 86400) * 1000),
            "baseToken": {"address": mint, "symbol": symbol, "name": symbol},
            "marketCap": market_cap,
            "liquidity": {"usd": liquidity},
            "volume": {"h1": volume},
        }

    @patch.object(discovery, "_fetch_gecko_mints", return_value=[])
    @patch.object(discovery, "_SESSION")
    def test_merges_sources_deduplicates_mints_and_ranks_by_volume(self, session, gecko):
        profile = Mock()
        profile.json.return_value = [
            {"chainId": "solana", "tokenAddress": "mintA"},
            {"chainId": "solana", "tokenAddress": "mintB"},
        ]
        boost_latest = Mock()
        boost_latest.json.return_value = [
            {"chainId": "solana", "tokenAddress": "mintA"},
            {"chainId": "solana", "tokenAddress": "mintC"},
        ]
        boost_top = Mock()
        boost_top.json.return_value = [
            {"chainId": "ethereum", "tokenAddress": "not-solana"},
            {"chainId": "solana", "tokenAddress": "mintD"},
        ]
        pairs = Mock()
        pairs.json.return_value = {"pairs": [
            self._pair("mintA", "AAA", volume=90_000),
            self._pair("mintA", "AAA", volume=110_000, liquidity=300_000),
            self._pair("mintB", "BBB", volume=50_000),
            self._pair("mintC", "CCC", volume=70_000),
            self._pair("mintD", "DDD", volume=60_000),
        ]}
        session.get.side_effect = [profile, boost_latest, boost_top, pairs]
        results = discovery.discover_candidates(now=1_900_000_000)
        self.assertEqual([row["mint"] for row in results],
                         ["mintA", "mintC", "mintD", "mintB"])
        self.assertEqual(results[0]["liquidity_usd"], 300_000)
        self.assertEqual(len({row["mint"] for row in results}), 4)

    @patch.object(discovery, "_fetch_gecko_mints", return_value=[])
    @patch.object(discovery, "_SESSION")
    def test_rejects_new_or_illiquid_or_low_volume_pairs(self, session, gecko):
        profiles = Mock()
        profiles.json.return_value = [
            {"chainId": "solana", "tokenAddress": mint}
            for mint in ("young", "thin", "quiet", "good")
        ]
        empty = Mock()
        empty.json.return_value = []
        pairs = Mock()
        pairs.json.return_value = {"pairs": [
            self._pair("young", "YNG", age_days=3),
            self._pair("thin", "THN", liquidity=20_000),
            self._pair("quiet", "QUT", volume=1_000),
            self._pair("good", "GOOD"),
        ]}
        session.get.side_effect = [profiles, empty, empty, pairs]
        results = discovery.discover_candidates(now=1_900_000_000)
        self.assertEqual([row["mint"] for row in results], ["good"])

    @patch.object(discovery, "_fetch_gecko_mints", side_effect=discovery.requests.RequestException("offline"))
    @patch.object(discovery, "_SESSION")
    def test_caches_failure_when_every_discovery_source_fails(self, session, gecko):
        session.get.side_effect = discovery.requests.RequestException("offline")
        with self.assertRaises(discovery.requests.RequestException):
            discovery.discover_candidates(now=1_900_000_000)
        self.assertEqual(discovery._CACHE_AT, 1_900_000_000)
        self.assertEqual(discovery.discover_candidates(now=1_900_000_001), [])
        self.assertEqual(session.get.call_count, 3)
        gecko.assert_called_once()


if __name__ == "__main__":
    unittest.main()
