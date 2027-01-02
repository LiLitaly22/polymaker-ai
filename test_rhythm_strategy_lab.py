import tempfile
import unittest
from pathlib import Path

from test_rhythm_scalper_runner import FakeCandleFeed, FakeMarket, cfg
from rhythm_scalper_runner import Ledger, PaperRunner


class RhythmStrategyLabTests(unittest.TestCase):
    def test_experimental_profiles_run_in_parallel_with_independent_state(self):
        with tempfile.TemporaryDirectory() as directory:
            ledger = Ledger(Path(directory) / "lab.sqlite3")
            try:
                runner = PaperRunner(ledger, cfg(), FakeMarket(), FakeCandleFeed())
                baseline = runner.tick(force=True)
                rows = ledger.db.execute(
                    "SELECT profile, action FROM strategy_lab_decisions ORDER BY profile"
                ).fetchall()
                self.assertEqual(baseline["action"], "BUY")
                self.assertEqual(
                    {row[0] for row in rows},
                    {"earlier_momentum", "faster_exit", "lower_activity_gates",
                     "low_volume_probe", "aggressive_probe", "early_flow_probe"},
                )
                self.assertEqual(len(runner.experimental_states), 6)
                self.assertEqual(
                    runner.experimental_profiles["early_flow_probe"].min_buy_ratio, 0.55
                )
                self.assertTrue(all(
                    state["mint"] == baseline["paper_position"]["mint"]
                    for state in runner.experimental_states.values()
                ))
                self.assertEqual(
                    ledger.db.execute(
                        "SELECT COUNT(*) FROM strategy_lab_states"
                    ).fetchone()[0],
                    6,
                )
                # The baseline account remains in its original state table.
                self.assertEqual(
                    ledger.db.execute("SELECT COUNT(*) FROM state").fetchone()[0],
                    1,
                )
            finally:
                ledger.close()


if __name__ == "__main__":
    unittest.main()
