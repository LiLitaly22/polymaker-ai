import os
import unittest
from unittest.mock import Mock, patch

import massive_market_data


class MassiveMarketDataTests(unittest.TestCase):
    def setUp(self):
        self.env = patch.dict(os.environ, {"POLYGON_API_KEY": "test-key"})
        self.env.start()

    def tearDown(self):
        self.env.stop()

    def _response(self, now_ms, count=40, status="OK", age_minutes=3):
        rows = []
        for index in range(count):
            timestamp = now_ms - (count - index + age_minutes) * 60_000
            rows.append({"t": timestamp, "o": 100, "h": 102,
                         "l": 99, "c": 101, "v": 10})
        response = Mock()
        response.status_code = 200
        response.json.return_value = {"status": status, "results": rows}
        response.raise_for_status.return_value = None
        return response

    @patch.object(massive_market_data.SESSION, "get")
    def test_fetches_completed_bars_without_exposing_key(self, get):
        now = 1_800_000_000
        get.return_value = self._response(now * 1000)
        bars = massive_market_data.fetch_completed_bars(1, now=now)
        self.assertEqual(len(bars), 40)
        self.assertEqual(set(bars[-1]), {
            "timestamp", "open", "high", "low", "close", "volume"
        })
        self.assertEqual(get.call_args.kwargs["params"]["apiKey"], "test-key")

    @patch.object(massive_market_data.SESSION, "get")
    def test_delayed_provider_status_is_reported_separately(self, get):
        now = 1_800_000_000
        get.return_value = self._response(now * 1000, status="DELAYED")
        with self.assertRaisesRegex(
            massive_market_data.MassiveDataError, "provider_data_delayed"
        ):
            massive_market_data.fetch_completed_bars(1, now=now)

    @patch.object(massive_market_data.SESSION, "get")
    def test_stale_error_identifies_the_interval(self, get):
        now = 1_800_000_000
        get.return_value = self._response(now * 1000, age_minutes=20)
        with self.assertRaisesRegex(
            massive_market_data.MassiveDataError, "aggregate_bars_stale_1m"
        ):
            massive_market_data.fetch_completed_bars(1, now=now)

    @patch.object(massive_market_data.SESSION, "get")
    def test_auth_failure_is_sanitized(self, get):
        response = Mock()
        response.status_code = 401
        response.raise_for_status.return_value = None
        get.return_value = response
        with self.assertRaisesRegex(
            massive_market_data.MassiveDataError,
            "authentication_or_plan_access_denied",
        ):
            massive_market_data.fetch_completed_bars(1, now=1_800_000_000)

    def test_missing_key_fails_closed(self):
        with patch.dict(os.environ, {"POLYGON_API_KEY": "", "MASSIVE_API_KEY": ""}):
            with self.assertRaisesRegex(massive_market_data.MassiveDataError, "api_key_missing"):
                massive_market_data.fetch_completed_bars(1, now=1_800_000_000)

    def test_rejects_unsupported_interval(self):
        with self.assertRaises(ValueError):
            massive_market_data.fetch_completed_bars(15, now=1_800_000_000)


if __name__ == "__main__":
    unittest.main()
