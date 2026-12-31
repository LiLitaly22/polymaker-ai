import unittest
from types import SimpleNamespace

from polymarket_execution import (
    ExecutionBlocked,
    load_execution_limits,
    live_execution_is_armed,
    submit_market_buy,
    validate_market_buy,
)


class ExecutionAdapterTests(unittest.TestCase):
    def test_hard_three_dollar_ceiling_cannot_be_raised(self):
        limits = load_execution_limits({"POLYMARKET_MAX_ORDER_USD": "50"})
        self.assertEqual(limits.max_order_usd, 3.0)

    def test_order_and_daily_loss_caps(self):
        limits = load_execution_limits({})
        self.assertEqual(validate_market_buy("asset-1", 3, 0, limits), 3.0)
        for amount, loss in ((3.01, 0), (1, 3), (2, 2)):
            with self.subTest(amount=amount, loss=loss):
                with self.assertRaises(ExecutionBlocked):
                    validate_market_buy("asset-1", amount, loss, limits)

    def test_invalid_inputs_fail_closed(self):
        limits = load_execution_limits({})
        for asset, amount, loss in (("", 1, 0), ("asset", float("nan"), 0),
                                    ("asset", 1, -1), ("asset", True, 0)):
            with self.subTest(asset=asset, amount=amount, loss=loss):
                with self.assertRaises(ExecutionBlocked):
                    validate_market_buy(asset, amount, loss, limits)

    def test_requires_three_independent_live_switches(self):
        self.assertFalse(live_execution_is_armed({}))
        partial = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_LIVE_KILL_SWITCH": "false",
        }
        self.assertFalse(live_execution_is_armed(partial))
        partial["POLYMARKET_EXECUTION_ARMED"] = "true"
        self.assertTrue(live_execution_is_armed(partial))

    def test_live_order_is_blocked_by_default_and_never_calls_client(self):
        class FakeClient:
            called = False
            async def place_market_order(self, **kwargs):
                self.called = True
                return SimpleNamespace(ok=True, order_id="test", status="matched")
        client = FakeClient()
        with self.assertRaises(ExecutionBlocked):
            import asyncio
            asyncio.run(submit_market_buy(client, "asset-1", 1, 0, env={}))
        self.assertFalse(client.called)

    def test_armed_order_uses_exact_cap_and_fak(self):
        class FakeClient:
            kwargs = None
            async def place_market_order(self, **kwargs):
                self.kwargs = kwargs
                return SimpleNamespace(ok=True, order_id="paper-test-id", status="matched")
        client = FakeClient()
        env = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_EXECUTION_ARMED": "true",
        }
        import asyncio
        result = asyncio.run(submit_market_buy(client, "asset-1", 2.50, 0, env))
        self.assertTrue(result["ok"])
        self.assertEqual(client.kwargs["max_spend"], "2.50")
        self.assertEqual(client.kwargs["order_type"], "FAK")


if __name__ == "__main__":
    unittest.main()
