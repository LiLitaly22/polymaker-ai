import unittest
from unittest.mock import patch

import bitquery_readonly


class BitqueryReadOnlyTests(unittest.TestCase):
    def test_missing_token_fails_closed_without_network(self):
        with patch.dict("os.environ", {}, clear=True):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertFalse(result["configured"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "token_missing")

    def test_http_402_enters_cooldown_and_suppresses_repeat_requests(self):
        from urllib.error import HTTPError
        error = HTTPError(bitquery_readonly.ENDPOINT, 402, "Payment Required", {}, None)
        with patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}), \\
             patch.object(bitquery_readonly, "_HTTP_402_COOLDOWN_UNTIL", 0.0), \\
             patch.object(bitquery_readonly.time, "monotonic", return_value=100.0), \\
             patch.object(bitquery_readonly, "urlopen", side_effect=error) as request:
            first = bitquery_readonly.query_latest_solana_trade()
            self.assertEqual(first["error"], "http_402")
            second = bitquery_readonly.query_latest_solana_trade()
            self.assertEqual(second["error"], "http_402")
            self.assertTrue(second["cooldown"])
            request.assert_called_once()

    def test_graphql_errors_are_sanitized(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{"errors":[{"message":"private detail"}]}'

        with patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}), \
             patch.object(bitquery_readonly, "urlopen", return_value=Response()):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "graphql_error")
        self.assertNotIn("private detail", str(result))

    def test_success_returns_only_read_only_telemetry(self):
        payload = {
            "data": {"Solana": {"DEXTrades": [{
                "Block": {"Time": "2026-12-30T00:00:00Z"},
                "Trade": {"Dex": {"ProtocolName": "raydium"}},
            }]}}
        }
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return __import__("json").dumps(payload).encode()

        with patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}), \
             patch.object(bitquery_readonly, "urlopen", return_value=Response()):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertTrue(result["ok"])
        self.assertTrue(result["trade_found"])
        self.assertEqual(result["latest_dex"], "raydium")
        self.assertNotIn("token", result)
        self.assertNotIn("signature", result)


if __name__ == "__main__":
    unittest.main()
