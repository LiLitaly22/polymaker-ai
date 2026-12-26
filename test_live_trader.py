import unittest

from live_trader import (
    LiveTradingConfigurationError,
    validate_live_trading_config,
    validate_order_amount,
)


class LiveTradingPreflightTests(unittest.TestCase):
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
