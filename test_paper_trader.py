import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import paper_trader


class PaperTraderTests(unittest.TestCase):
    def test_opportunity_opens_pair_and_persists_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-1",
                "question": "Will BTC go up?",
                "token_id_1": "yes-token",
                "token_id_2": "no-token",
                "price_1": 0.47,
                "price_2": 0.48,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([opportunity])
                self.assertEqual(len(state["trades"]), 1)
                self.assertEqual(len(state["positions"]), 1)
                self.assertLess(state["cash"], paper_trader.STARTING_CASH)
                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(persisted["trades"]), 1)
                self.assertAlmostEqual(persisted["cash"], state["cash"])

                repeated = paper_trader.process_opportunities([opportunity])
                self.assertEqual(len(repeated["trades"]), 1)
                self.assertEqual(len(repeated["positions"]), 1)
                self.assertAlmostEqual(repeated["cash"], state["cash"])

    def test_rejects_pair_above_cost_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-2",
                "price_1": 0.50,
                "price_2": 0.49,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([opportunity])
                self.assertEqual(state["trades"], [])
                self.assertEqual(state["cash"], paper_trader.STARTING_CASH)


if __name__ == "__main__":
    unittest.main()
