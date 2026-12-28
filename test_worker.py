import unittest
from unittest.mock import patch

import worker


class WorkerTests(unittest.TestCase):
    def test_diagnostic_token_requires_exact_bearer_secret(self):
        self.assertTrue(worker.diagnostic_token_matches("Bearer secret", "secret"))
        self.assertFalse(worker.diagnostic_token_matches("secret", "secret"))
        self.assertFalse(worker.diagnostic_token_matches("Bearer wrong", "secret"))
        self.assertFalse(worker.diagnostic_token_matches("Bearer secret", ""))

    def test_scan_interval_defaults_to_15_seconds(self):
        self.assertEqual(worker.scan_interval_seconds({}), 15)

    def test_scan_interval_accepts_configured_value(self):
        self.assertEqual(
            worker.scan_interval_seconds({"POLYMAKER_SCAN_INTERVAL_SECONDS": "10"}),
            10,
        )

    def test_scan_interval_rejects_out_of_range_and_invalid_values(self):
        for value in ("bad", "4", "301", "-1"):
            with self.subTest(value=value):
                with self.assertRaises(ValueError):
                    worker.scan_interval_seconds({
                        "POLYMAKER_SCAN_INTERVAL_SECONDS": value
                    })

    def test_scan_once_passes_scanner_results_to_paper_trader(self):
        opportunities = [{"market_id": "paper-test"}]
        with patch.object(worker, "scan_markets", return_value=opportunities), \
             patch.object(worker, "process_opportunities") as process:
            self.assertEqual(worker.scan_once(), 1)
        process.assert_called_once_with(opportunities)


if __name__ == "__main__":
    unittest.main()
