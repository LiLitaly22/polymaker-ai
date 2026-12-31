import io
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

import Scan_once


class ReadOnlyScanTests(unittest.TestCase):
    def test_scan_once_reports_results_without_trading(self):
        expected = [{"symbol": "BTC", "status": "observed"}]
        output = io.StringIO()
        with patch.object(Scan_once, "scan_markets", return_value=expected) as scan:
            with redirect_stdout(output):
                Scan_once.main()

        scan.assert_called_once_with()
        rendered = output.getvalue()
        self.assertIn("READ-ONLY MARKET SCAN", rendered)
        self.assertIn('"symbol": "BTC"', rendered)
        self.assertIn("NO PAPER OR LIVE ORDERS SUBMITTED", rendered)


if __name__ == "__main__":
    unittest.main()
