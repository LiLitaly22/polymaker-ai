import unittest

from polymarket_us_coordinator import PolymarketUSCoordinator


class FakeClient:
    def get_account_balances(self):
        return {"balances": []}

    def get_portfolio_positions(self):
        return {"positions": []}


class FakeLedger:
    def snapshot(self):
        return {"utc_day": "test", "realized_loss_usd": 0.0,
                "reserved_usd": 0.0, "order_count": 0}


class CoordinatorTests(unittest.TestCase):
    def test_no_strategy_never_submits_orders_even_when_live_gates_are_armed(self):
        env = {
            "POLYMARKET_US_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_US_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_US_EXECUTION_ARMED": "true",
        }
        coordinator = PolymarketUSCoordinator(
            client=FakeClient(), env=env,
            scanner=lambda **kwargs: [{"slug": "btc-up-down"}],
        )
        result = coordinator.tick()
        self.assertEqual(result["status"], "strategy_not_configured")
        self.assertEqual(result["orders_submitted"], 0)

    def test_strategy_signals_still_blocked_until_order_lifecycle_verified(self):
        env = {
            "POLYMARKET_US_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_US_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_US_EXECUTION_ARMED": "true",
        }
        coordinator = PolymarketUSCoordinator(
            client=FakeClient(), ledger=FakeLedger(), env=env,
            scanner=lambda **kwargs: [{"slug": "btc-up-down"}],
            signal_provider=lambda *args: [{"market_slug": "btc-up-down", "side": "yes", "amount_usd": 3}],
        )
        result = coordinator.tick()
        self.assertEqual(result["status"], "signals_blocked")
        self.assertEqual(result["orders_submitted"], 0)
        self.assertEqual(result["qualified_signals"], 1)

    def test_strategy_is_evaluated_while_live_execution_is_locked(self):
        calls = []
        coordinator = PolymarketUSCoordinator(
            env={},
            scanner=lambda **kwargs: [{"slug": "btc-up-down"}],
            signal_provider=lambda *args: calls.append(args) or [],
        )
        result = coordinator.tick()
        self.assertEqual(result["status"], "live_execution_locked")
        self.assertEqual(result["qualified_signals"], 0)
        self.assertEqual(len(calls), 1)

    def test_without_live_gates_only_read_only_preflight_runs(self):
        coordinator = PolymarketUSCoordinator(
            client=FakeClient(), env={},
            scanner=lambda **kwargs: [],
            signal_provider=lambda *args: [],
        )
        result = coordinator.tick()
        self.assertEqual(result["status"], "live_execution_locked")
        self.assertEqual(result["orders_submitted"], 0)


if __name__ == "__main__":
    unittest.main()
