import time
import unittest
from unittest.mock import Mock, patch

import candle_signals


class CandleSignalTests(unittest.TestCase):
    def setUp(self):
        candle_signals.clear_cache()
        candle_signals._RATE_LIMIT_UNTIL = 0.0

    def response(self, rows):
        response = Mock()
        response.raise_for_status.return_value = None
        response.json.return_value = {"data": {"attributes": {"ohlcv_list": rows}}}
        return response

    def test_returns_only_completed_sorted_candles(self):
        now = 1_900_000_000.0
        rows = [[now - 60, 10, 11, 9, 10.5, 100],
                [now - 120, 9, 10, 8, 9.5, 90],
                [now - 180, 8, 9, 7, 8.5, 80],
                [now - 240, 7, 8, 6, 7.5, 70],
                [now - 300, 6, 7, 5, 6.5, 60],
                [now - 360, 5, 6, 4, 5.5, 50],
                [now - 420, 4, 5, 3, 4.5, 40],
                [now - 480, 3, 4, 2, 3.5, 30],
                [now - 540, 2, 3, 1, 2.5, 20],
                [now - 600, 1, 2, 0.5, 1.5, 10]]
        rows += [[now - 660 - i * 60, 1, 2, 0.5, 1.1, 10] for i in range(25)]
        rows.insert(0, [now, 10, 12, 9, 11, 100])
        with patch.object(candle_signals._SESSION, "get", return_value=self.response(rows)), patch.object(candle_signals, "_LAST_REQUEST", time.monotonic() - 10):
            candles = candle_signals.fetch_closed_candles("pool", "mint", "1m", now=now)
        self.assertGreaterEqual(len(candles), candle_signals.MIN_CANDLES)
        self.assertEqual(candles, sorted(candles, key=lambda item: item["timestamp"]))
        self.assertNotEqual(candles[-1]["timestamp"], now)


    def test_429_sets_shared_retry_after_cooldown(self):
        import requests
        now = 1_900_000_000.0
        response = self.response([])
        response.status_code = 429
        response.headers = {"Retry-After": "45"}
        response.raise_for_status.side_effect = requests.HTTPError("429", response=response)
        with patch.object(candle_signals._SESSION, "get", return_value=response), patch.object(candle_signals, "_LAST_REQUEST", time.monotonic() - 10):
            with self.assertRaises(requests.HTTPError):
                candle_signals.fetch_closed_candles("pool", "mint", "1m", now=now)
        self.assertGreaterEqual(candle_signals._RATE_LIMIT_UNTIL - time.monotonic(), 44)

    def test_shared_cooldown_is_honored_before_next_interval_request(self):
        now = 1_900_000_000.0
        candle_signals._RATE_LIMIT_UNTIL = time.monotonic() + 45
        response = self.response([])
        with patch.object(candle_signals._SESSION, "get", return_value=response), patch.object(candle_signals.time, "sleep") as sleep, patch.object(candle_signals, "_LAST_REQUEST", time.monotonic()):
            with self.assertRaises(candle_signals.CandleDataError):
                candle_signals.fetch_closed_candles("pool", "mint", "5m", now=now)
        self.assertTrue(sleep.called)
        self.assertGreaterEqual(sleep.call_args.args[0], 44)

    def test_rejects_insufficient_completed_history(self):
        now = 1_900_000_000.0
        rows = [[now - 60 * (i + 2), 1, 2, 0.5, 1.1, 10] for i in range(5)]
        with patch.object(candle_signals._SESSION, "get", return_value=self.response(rows)), patch.object(candle_signals, "_LAST_REQUEST", time.monotonic()):
            with self.assertRaises(candle_signals.CandleDataError):
                candle_signals.fetch_closed_candles("pool", "mint", "1m", now=now)

    def test_rejects_stale_candles(self):
        now = 1_900_000_000.0
        rows = [[now - 600 - i * 60, 1, 2, 0.5, 1.1, 10] for i in range(35)]
        with patch.object(candle_signals._SESSION, "get", return_value=self.response(rows)), patch.object(candle_signals, "_LAST_REQUEST", time.monotonic()):
            with self.assertRaises(candle_signals.CandleDataError):
                candle_signals.fetch_closed_candles("pool", "mint", "1m", now=now)


if __name__ == "__main__":
    unittest.main()
