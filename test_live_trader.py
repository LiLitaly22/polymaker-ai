import unittest

from live_trader import (
    LiveTradingConfigurationError,
    validate_daily_loss,
    validate_live_trading_config,
    validate_order_amount,
    validate_order_risk,
)


class LiveTradingPreflightTests(unittest.TestCase):
    def test_malformed_environment_container_fails_closed(self):
        for env in ([], "bad", 123):
            with self.subTest(env=env):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_live_trading_config(env)

    def test_live_trading_is_disabled_by_default(self):
        with self.assertRaises(LiveTradingConfigurationError):
            validate_live_trading_config({})

    def test_requires_exact_explicit_enable_flag(self):
        env = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "TRUE",
            "POLYMARKET_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_MAX_ORDER_USD": "2",
            "POLYMARKET_MAX_DAILY_LOSS_USD": "5",
        }
        with self.assertRaises(LiveTradingConfigurationError):
            validate_live_trading_config(env)

    def test_kill_switch_blocks_live_trading(self):
        env = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_LIVE_KILL_SWITCH": "true",
            "POLYMARKET_MAX_ORDER_USD": "2",
            "POLYMARKET_MAX_DAILY_LOSS_USD": "5",
        }
        with self.assertRaises(LiveTradingConfigurationError):
            validate_live_trading_config(env)

    def test_requires_both_positive_finite_limits(self):
        base = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_MAX_ORDER_USD": "2",
            "POLYMARKET_MAX_DAILY_LOSS_USD": "5",
        }
        for key, value in (
            ("POLYMARKET_MAX_ORDER_USD", "0"),
            ("POLYMARKET_MAX_ORDER_USD", "nan"),
            ("POLYMARKET_MAX_ORDER_USD", "inf"),
            ("POLYMARKET_MAX_DAILY_LOSS_USD", "-1"),
            ("POLYMARKET_MAX_DAILY_LOSS_USD", "true"),
            ("POLYMARKET_MAX_DAILY_LOSS_USD", ""),
        ):
            env = dict(base)
            env[key] = value
            with self.subTest(key=key, value=value):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_live_trading_config(env)

    def test_order_limit_cannot_exceed_daily_loss_limit(self):
        env = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_MAX_ORDER_USD": "10",
            "POLYMARKET_MAX_DAILY_LOSS_USD": "5",
        }
        with self.assertRaises(LiveTradingConfigurationError):
            validate_live_trading_config(env)

    def test_order_amount_must_be_within_validated_cap(self):
        limits = {"max_order_usd": 2.5, "max_daily_loss_usd": 10.0}
        self.assertEqual(validate_order_amount(2.5, limits), 2.5)
        for amount in (2.51, 0, -1, True, float("nan"), float("inf")):
            with self.subTest(amount=amount):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_order_amount(amount, limits)

    def test_order_amount_requires_validated_limits(self):
        with self.assertRaises(LiveTradingConfigurationError):
            validate_order_amount(1, {})
        
    def test_daily_loss_budget_blocks_at_or_above_limit(self):
        limits = {"max_order_usd": 2.0, "max_daily_loss_usd": 10.0}
        self.assertEqual(validate_daily_loss(0, limits), 10.0)
        self.assertEqual(validate_daily_loss(4.25, limits), 5.75)
        for loss in (10, 10.01):
            with self.subTest(loss=loss):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_daily_loss(loss, limits)

    def test_order_must_fit_remaining_daily_loss_budget(self):
        limits = {"max_order_usd": 5.0, "max_daily_loss_usd": 10.0}
        self.assertEqual(validate_order_risk(4.0, 5.0, limits), 4.0)
        with self.assertRaises(LiveTradingConfigurationError):
            validate_order_risk(5.0, 6.0, limits)

    def test_order_risk_rejects_exhausted_daily_budget(self):
        limits = {"max_order_usd": 5.0, "max_daily_loss_usd": 10.0}
        with self.assertRaises(LiveTradingConfigurationError):
            validate_order_risk(1.0, 10.0, limits)

    def test_order_risk_rejects_invalid_order_and_loss_inputs(self):
        limits = {"max_order_usd": 5.0, "max_daily_loss_usd": 10.0}
        for amount, loss in ((0, 0), (6, 0), (1, -1), (1, float("nan"))):
            with self.subTest(amount=amount, loss=loss):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_order_risk(amount, loss, limits)

    def test_daily_loss_rejects_invalid_values_and_missing_limits(self):
        limits = {"max_daily_loss_usd": 10.0}
        for loss in (True, -0.01, float("nan"), float("inf"), "bad", None):
            with self.subTest(loss=loss):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_daily_loss(loss, limits)
        with self.assertRaises(LiveTradingConfigurationError):
            validate_daily_loss(0, {})

    def test_order_amount_rejects_overflowing_numeric_values(self):
        with self.assertRaises(LiveTradingConfigurationError):
            validate_order_amount(10**10000, {"max_order_usd": 5})

    def test_daily_loss_rejects_overflowing_numeric_values(self):
        with self.assertRaises(LiveTradingConfigurationError):
            validate_daily_loss(10**10000, {"max_daily_loss_usd": 20})

    def test_order_amount_rejects_malformed_caps(self):
        for cap in (True, 0, -1, float("nan"), float("inf"), "bad", None):
            with self.subTest(cap=cap):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_order_amount(1, {"max_order_usd": cap})

    def test_daily_loss_rejects_malformed_daily_loss_caps(self):
        for cap in (True, 0, -1, float("nan"), float("inf"), "bad", None):
            with self.subTest(cap=cap):
                with self.assertRaises(LiveTradingConfigurationError):
                    validate_daily_loss(0, {"max_daily_loss_usd": cap})

    def test_valid_explicit_limits_are_returned(self):
        env = {
            "POLYMARKET_LIVE_TRADING_ENABLED": "true",
            "POLYMARKET_LIVE_KILL_SWITCH": "false",
            "POLYMARKET_MAX_ORDER_USD": "2.50",
            "POLYMARKET_MAX_DAILY_LOSS_USD": "10",
        }
        self.assertEqual(
            validate_live_trading_config(env),
            {"max_order_usd": 2.5, "max_daily_loss_usd": 10.0},
        )


if __name__ == "__main__":
    unittest.main()
