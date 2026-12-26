"""Fail-closed live trading preflight.

This module does NOT submit orders. It validates the explicit operator
configuration that a future Polymarket execution adapter must require.
"""
import math
import os


class LiveTradingConfigurationError(ValueError):
    """Raised when live trading must remain disabled."""


def _positive_finite_amount(raw_value, name):
    if raw_value is None or isinstance(raw_value, bool):
        raise LiveTradingConfigurationError(f"{name} must be a positive finite amount")
    try:
        value = float(raw_value)
    except (OverflowError, TypeError, ValueError):
        raise LiveTradingConfigurationError(f"{name} must be a positive finite amount")
    if not math.isfinite(value) or value <= 0:
        raise LiveTradingConfigurationError(f"{name} must be a positive finite amount")
    return value


def validate_order_amount(order_usd, limits):
    """Validate a proposed order against the preflight's per-order cap."""
    if not isinstance(limits, dict) or "max_order_usd" not in limits:
        raise LiveTradingConfigurationError("Validated live-trading limits are required")
    amount = _positive_finite_amount(order_usd, "Order amount")
    maximum = _positive_finite_amount(limits["max_order_usd"], "Maximum order amount")
    if amount > maximum:
        raise LiveTradingConfigurationError("Order amount exceeds the configured per-order limit")
    return amount



def validate_daily_loss(current_daily_loss_usd, limits):
    """Block new orders once the configured daily loss budget is exhausted."""
    if not isinstance(limits, dict) or "max_daily_loss_usd" not in limits:
        raise LiveTradingConfigurationError("Validated live-trading limits are required")
    if current_daily_loss_usd is None or isinstance(current_daily_loss_usd, bool):
        raise LiveTradingConfigurationError("Current daily loss must be a finite nonnegative amount")
    try:
        current_loss = float(current_daily_loss_usd)
    except (OverflowError, TypeError, ValueError):
        raise LiveTradingConfigurationError("Current daily loss must be a finite nonnegative amount")
    if not math.isfinite(current_loss) or current_loss < 0:
        raise LiveTradingConfigurationError("Current daily loss must be a finite nonnegative amount")
    maximum = _positive_finite_amount(
        limits["max_daily_loss_usd"], "Maximum daily loss"
    )
    if current_loss >= maximum:
        raise LiveTradingConfigurationError("Configured daily loss limit has been reached")
    return maximum - current_loss

def validate_order_risk(order_usd, current_daily_loss_usd, limits):
    """Require an order to fit both its per-order cap and remaining daily loss budget."""
    amount = validate_order_amount(order_usd, limits)
    remaining_loss_budget = validate_daily_loss(current_daily_loss_usd, limits)
    if amount > remaining_loss_budget:
        raise LiveTradingConfigurationError(
            "Order amount exceeds the remaining daily loss budget"
        )
    return amount


def validate_live_trading_config(env=None):
    """Return validated limits only when explicit live-trading opt-in is present."""
    env = os.environ if env is None else env
    if not callable(getattr(env, "get", None)):
        raise LiveTradingConfigurationError("Live-trading configuration must be a mapping")

    if env.get("POLYMARKET_LIVE_TRADING_ENABLED") != "true":
        raise LiveTradingConfigurationError("Live trading is not explicitly enabled")
    if env.get("POLYMARKET_LIVE_KILL_SWITCH", "true") != "false":
        raise LiveTradingConfigurationError("Live trading kill switch is active")

    max_order_usd = _positive_finite_amount(
        env.get("POLYMARKET_MAX_ORDER_USD"), "Maximum order amount"
    )
    max_daily_loss_usd = _positive_finite_amount(
        env.get("POLYMARKET_MAX_DAILY_LOSS_USD"), "Maximum daily loss"
    )
    if max_order_usd > max_daily_loss_usd:
        raise LiveTradingConfigurationError(
            "Maximum order amount cannot exceed maximum daily loss"
        )

    return {
        "max_order_usd": max_order_usd,
        "max_daily_loss_usd": max_daily_loss_usd,
    }
