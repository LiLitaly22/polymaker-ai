import json
import tempfile
import unittest
from pathlib import Path

from simulate_position_exit import simulate_exit


class SimulatedExitTests(unittest.TestCase):
    def test_closes_only_the_copied_test_state(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "live-state.json"
            destination = root / "test" / "simulated-state.json"
            original = {
                "seen_mints": ["mint-a"],
                "position": {"mint": "mint-a", "creator_wallet": "creator"},
                "pending": None,
            }
            source.write_text(json.dumps(original), encoding="utf-8")
            result = simulate_exit(source, destination)
            unchanged = json.loads(source.read_text(encoding="utf-8"))
            copied = json.loads(destination.read_text(encoding="utf-8"))
            self.assertEqual(unchanged, original)
            self.assertIsNone(copied["position"])
            self.assertIsNone(copied["pending"])
            self.assertEqual(copied["seen_mints"], ["mint-a"])
            self.assertTrue(result["simulated"])
            self.assertEqual(result["status"], "SIMULATED_NOT_ON_CHAIN")

    def test_refuses_unresolved_pending_action(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "state.json"
            source.write_text(json.dumps({
                "position": {"mint": "mint-a"},
                "pending": {"action": "sell", "mint": "mint-a"},
            }), encoding="utf-8")
            with self.assertRaisesRegex(ValueError, "unresolved"):
                simulate_exit(source, root / "copy.json")

    def test_refuses_to_overwrite_destination(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "state.json"
            destination = root / "copy.json"
            source.write_text(json.dumps({"position": {"mint": "mint-a"}, "pending": None}))
            destination.write_text("{}")
            with self.assertRaises(FileExistsError):
                simulate_exit(source, destination)


if __name__ == "__main__":
    unittest.main()
