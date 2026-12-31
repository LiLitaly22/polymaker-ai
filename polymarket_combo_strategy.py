"""Conservative, fee-aware Polymarket US Combo edge calculations.

Pure calculations only: this module never creates RFQs or submits orders.
Fee formula follows the official Polymarket US Combo taker-fee schedule.
"""
from __future__ import annotations

from decimal import Decimal, InvalidOperation, ROUND_HALF_EVEN
from typing import Any

CENT = Decimal("0.01")
DEFAULT_THETA = Decimal("0.0695")
HARD_MAX_NOTIONAL_USD = Decimal("3.00")


class ComboStrategyError(ValueError):
    """Raised when Combo inputs are invalid or exceed the safety cap."""


def _decimal(value: Any, label: str) -> Decimal:
    if isinstance(value, bool) or value is None:
        raise ComboStrategyError(f"{label} must be a finite number")
    try:
        result = Decimal(str(value))
    except (InvalidOperation, ValueError, TypeError) as exc:
        raise ComboStrategyError(f"{label} must be a finite number") from exc
    if not result.is_finite():
        raise ComboStrategyError(f"{label} must be a finite number")
    return result


def combo_taker_fee(contracts: Any, price: Any, side: str,
                    theta: Any = DEFAULT_THETA) -> Decimal:
    """Return one Combo taker fee rounded to cents using half-even rounding."""
    count = _decimal(contracts, "Contracts")
    p = _decimal(price, "Combo price")
    coefficient = _decimal(theta, "Taker coefficient")
    if count <= 0:
        raise ComboStrategyError("Contracts must be positive")
    if not Decimal("0.01") <= p <= Decimal("0.99"):
        raise ComboStrategyError("Combo price must be between 0.01 and 0.99")
    if side not in ("BUY", "SELL"):
        raise ComboStrategyError("Side must be BUY or SELL")
    if coefficient < 0 or coefficient > 1:
        raise ComboStrategyError("Taker coefficient is outside the supported range")

    x = p if side == "BUY" else Decimal(1) - p
    fee = (
        count * x * (coefficient * (Decimal(1) - x)
                    + Decimal("0.06") * (Decimal(1) - x) ** 4)
        + Decimal("0.60") * p ** 8 * count * p * (Decimal(1) - p)
    )
    return fee.quantize(CENT, rounding=ROUND_HALF_EVEN)


def evaluate_combo_round_trip(buy_price: Any, sell_price: Any, contracts: Any,
                              theta: Any = DEFAULT_THETA,
                              max_notional_usd: Any = HARD_MAX_NOTIONAL_USD,
                              min_net_return: Any = Decimal("0.01")) -> dict:
    """Evaluate a complete buy-then-sell Combo using conservative gross fees.

    No future rebate is assumed. Both buy and sell notional are checked against
    the hard $3 per-order cap. A candidate is eligible only if the buy price is
    at most $0.99 and estimated net return after both taker fees is >= 1%.
    """
    buy = _decimal(buy_price, "Buy price")
    sell = _decimal(sell_price, "Sell price")
    count = _decimal(contracts, "Contracts")
    cap = min(_decimal(max_notional_usd, "Maximum notional"), HARD_MAX_NOTIONAL_USD)
    hurdle = _decimal(min_net_return, "Minimum net return")
    if count <= 0:
        raise ComboStrategyError("Contracts must be positive")
    if not Decimal("0.01") <= buy <= Decimal("0.99"):
        raise ComboStrategyError("Buy price must be between 0.01 and 0.99")
    if not Decimal("0.01") <= sell <= Decimal("0.99"):
        raise ComboStrategyError("Sell price must be between 0.01 and 0.99")
    if cap <= 0 or hurdle < 0:
        raise ComboStrategyError("Cap must be positive and return hurdle nonnegative")

    buy_notional = count * buy
    sell_notional = count * sell
    if buy_notional > cap or sell_notional > cap:
        raise ComboStrategyError("Combo order exceeds the hard $3.00 notional cap")

    buy_fee = combo_taker_fee(count, buy, "BUY", theta)
    sell_fee = combo_taker_fee(count, sell, "SELL", theta)
    gross_profit = count * (sell - buy)
    net_profit = gross_profit - buy_fee - sell_fee
    total_entry_cost = buy_notional + buy_fee
    net_return = net_profit / total_entry_cost if total_entry_cost else Decimal("-1")
    entry_price_ok = buy <= Decimal("0.99")
    return_ok = net_return >= hurdle
    return {
        "eligible": bool(entry_price_ok and return_ok),
        "buy_notional_usd": str(buy_notional.quantize(CENT)),
        "sell_notional_usd": str(sell_notional.quantize(CENT)),
        "buy_fee_usd": str(buy_fee),
        "sell_fee_usd": str(sell_fee),
        "gross_profit_usd": str(gross_profit.quantize(CENT)),
        "net_profit_usd": str(net_profit.quantize(CENT)),
        "net_return_pct": str((net_return * 100).quantize(Decimal("0.01"))),
        "entry_price_ok": entry_price_ok,
        "net_return_ok": return_ok,
        "rebate_assumed_usd": "0.00",
        "live_execution": False,
    }
