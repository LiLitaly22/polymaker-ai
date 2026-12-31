import unittest

from polymarket_us_auth_check import run_check


class FakeClient:
    def get_account_balances(self):
        return {"balances": [{"currency": "USD", "value": "123.45"}]}

    def get_portfolio_positions(self):
        return {"positions": [{"marketSlug": "btc-up"}]}


class AuthPreflightTests(unittest.TestCase):
    def test_checks_both_authenticated_read_only_endpoints_without_exposing_values(self):
        result = run_check(FakeClient())
        self.assertTrue(result["authenticated"])
        self.assertEqual(result["balance_endpoint"], "passed")
        self.assertEqual(result["positions_endpoint"], "passed")
        self.assertEqual(result["positions_count"], 1)
        self.assertEqual(result["orders_submitted"], 0)
        self.assertFalse(result["account_values_printed"])
        self.assertNotIn("balances", result)
        self.assertNotIn("value", result)


if __name__ == "__main__":
    unittest.main()
