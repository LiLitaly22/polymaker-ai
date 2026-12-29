import unittest
from unittest.mock import patch

import coin_due_diligence as dd


class DueDiligenceTests(unittest.TestCase):
    def test_rejects_missing_market_data(self):
        with patch.object(dd, "_get_json", return_value=[]):
            result = dd.assess_candidate({"mint": "missing-market"}, now_ms=2_000_000_000_000)
        self.assertFalse(result["approved"])

    def test_rejects_old_market_pair_with_negative_momentum(self):
        pair = {
            "chainId": "solana", "baseToken": {"address": "negative-momentum"},
            "pairCreatedAt": 1_700_000_000_000,
            "liquidity": {"usd": 3_000_000}, "volume": {"h24": 4_000_000},
            "txns": {"h1": {"buys": 100, "sells": 50}},
            "priceChange": {"m5": -0.2, "h1": 1.0},
        }
        with patch.object(dd, "_get_json", return_value=[pair]):
            result = dd.assess_candidate({"mint": "negative-momentum"}, now_ms=2_000_000_000_000)
        self.assertFalse(result["approved"])
        self.assertIn("momentum", result["reason"])

    def test_missing_insider_field_is_not_treated_as_zero(self):
        pair = {
            "chainId": "solana", "baseToken": {"address": "test-mint"},
            "pairCreatedAt": 1_900_000_000_000,
            "liquidity": {"usd": 3_000_000}, "volume": {"h24": 4_000_000},
            "txns": {"h1": {"buys": 100, "sells": 50}},
            "priceChange": {"m5": 0.2, "h1": 1.0},
        }
        report = {
            "mint": "test-mint", "totalHolders": 2000,
            "score_normalised": 10,
            "token": {"mintAuthority": None, "freezeAuthority": None},
            "topHolders": [{"pct": 2.0} for _ in range(10)],
            "markets": [{"lp": {"lpLockedPct": 80}}],
            "risks": [],
        }
        with patch.object(dd, "_get_json", side_effect=[[pair], report]):
            dd._CACHE.pop("test-mint", None)
            result = dd.assess_candidate({"mint": "test-mint"}, now_ms=2_000_000_000_000)
        self.assertFalse(result["approved"])
        self.assertIn("insider-network data missing", result["reason"])

    def test_top10_share_requires_ten_complete_holders(self):
        self.assertIsNone(dd._top10_share({"topHolders": [{"pct": 1}]}))

    def test_top10_share_sums_percentages(self):
        report = {"topHolders": [{"pct": 4.0} for _ in range(10)]}
        self.assertEqual(dd._top10_share(report), 40.0)


if __name__ == "__main__":
    unittest.main()
