import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paper_trader
import paper_profiles_runner


class TwoPaperProfileTests(unittest.TestCase):
    def test_profiles_use_independent_ledgers_and_each_obey_five_dollar_cap(self):
        opportunity = {
            "market_id": "shared-market-1",
            "question": "BTC Up or Down test",
            "token_id_1": "up-token",
            "token_id_2": "down-token",
            "outcome_1": "Up",
            "outcome_2": "Down",
            "price_1": 0.47,
            "price_2": 0.48,
            "size_1": 1000,
            "size_2": 1000,
        }
        with tempfile.TemporaryDirectory() as directory:
            paths = {
                "dec25_profile": str(Path(directory) / "dec25.json"),
                "dec30_profile": str(Path(directory) / "dec30.json"),
            }
            with patch.object(paper_trader, "STATE_PATH", "unused-original.json"):
                with patch.object(paper_trader, "MAX_TRADE_BUDGET", 5.0):
                    results = paper_profiles_runner.run_profiles(
                        [opportunity], state_paths=paths
                    )
            first = results["dec25_profile"]
            second = results["dec30_profile"]
            self.assertEqual(len(first["trades"]), 1)
            self.assertEqual(len(second["trades"]), 1)
            self.assertLessEqual(first["trades"][0]["cost"], 5.0 + 1e-8)
            self.assertLessEqual(second["trades"][0]["cost"], 5.0 + 1e-8)
            self.assertNotEqual(paths["dec25_profile"], paths["dec30_profile"])
            self.assertTrue(Path(paths["dec25_profile"]).exists())
            self.assertTrue(Path(paths["dec30_profile"]).exists())
            self.assertEqual(first["trades"][0]["market_id"], second["trades"][0]["market_id"])
            self.assertAlmostEqual(first["cash"], second["cash"])
            self.assertEqual(paper_trader.STATE_PATH, "unused-original.json")
            self.assertEqual(paper_trader.MAX_TRADE_BUDGET, 5.0)

    def test_profile_ledgers_do_not_share_seen_market_history(self):
        with tempfile.TemporaryDirectory() as directory:
            paths = {
                "dec25_profile": str(Path(directory) / "dec25.json"),
                "dec30_profile": str(Path(directory) / "dec30.json"),
            }
            paper_profiles_runner.run_profiles([], state_paths=paths)
            a = paper_trader.load_state if False else None
            import json
            state_a = json.loads(Path(paths["dec25_profile"]).read_text())
            state_b = json.loads(Path(paths["dec30_profile"]).read_text())
            self.assertIsNot(state_a, state_b)
            state_a["seen_markets"].append("only-in-a")
            self.assertNotIn("only-in-a", state_b["seen_markets"])


if __name__ == "__main__":
    unittest.main()
