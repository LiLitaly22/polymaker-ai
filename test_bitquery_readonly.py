import unittest
from unittest.mock import patch

import bitquery_readonly


class BitqueryReadOnlyTests(unittest.TestCase):
    def test_health_query_uses_realtime_dataset(self):
        self.assertIn("Solana(dataset: realtime)", bitquery_readonly.QUERY)

    def test_classifies_expired_token_without_exposing_response_body(self):
        from io import BytesIO
        from urllib.error import HTTPError
        error = HTTPError(
            "https://streaming.bitquery.io/graphql", 403, "Forbidden", {},
            BytesIO(b"invalid token or expired token"),
        )
        with (
            patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}),
            patch.object(bitquery_readonly, "urlopen", side_effect=error),
        ):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertEqual(result["error"], "token_invalid_or_expired")
        self.assertNotIn("test-token", str(result))
        self.assertNotIn("invalid token", str(result))

    def test_classifies_plan_dataset_restriction(self):
        from io import BytesIO
        from urllib.error import HTTPError
        error = HTTPError(
            "https://streaming.bitquery.io/graphql", 403, "Forbidden", {},
            BytesIO(b'access restricted: your plan only allows "realtime"'),
        )
        with (
            patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}),
            patch.object(bitquery_readonly, "urlopen", side_effect=error),
        ):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertEqual(result["error"], "plan_dataset_restriction")

    def test_missing_token_fails_closed_without_network(self):
        with patch.dict("os.environ", {}, clear=True):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertFalse(result["configured"])
        self.assertFalse(result["ok"])
        self.assertEqual(result["error"], "token_missing")

    def test_graphql_errors_are_sanitized(self):
        class Response:
            def __enter__(self): return self
            def __exit__(self, *args): return False
            def read(self): return b'{"errors":[{"message":"private detail"}]}'

        with (
            patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}),
            patch.object(bitquery_readonly, "urlopen", return_value=Response()),
        ):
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

        with (
            patch.dict("os.environ", {"BITQUERY_ACCESS_TOKEN": "test-token"}),
            patch.object(bitquery_readonly, "urlopen", return_value=Response()),
        ):
            result = bitquery_readonly.query_latest_solana_trade()
        self.assertTrue(result["ok"])
        self.assertTrue(result["trade_found"])
        self.assertEqual(result["latest_dex"], "raydium")
        self.assertNotIn("token", result)
        self.assertNotIn("signature", result)


if __name__ == "__main__":
    unittest.main()
