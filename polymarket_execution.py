"""Fail-closed Polymarket execution adapter.

Uses Polymarket's official unified Python SDK. Live submission is disabled
unless two independent environment gates are explicitly armed. The bot worker
does not call this module automatically; integration requires a separately
reviewed strategy and persistent risk ledger.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any

POLYGON_CHAIN_ID = 137
DEFAULT_MAX_ORDER_USD = 5.00
CLOB_HOST = "https://clob.polymarket.com"


class ExecutionBlocked(ValueError):
    """Raised whenever an order cannot safely proceed."""


@dataclass(frozen=True)
class ExecutionLimits:
    max_order_usd: float
    max_daily_loss_usd: float


def _positive_amount(value: Any, label: str) -> float:
    if isinstance(value, bool) or value is None:
        raise ExecutionBlocked(f"{label} must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExecutionBlocked(f"{label} must be a positive finite number") from exc
    if not math.isfinite(number) or number <= 0:
        raise ExecutionBlocked(f"{label} must be a positive finite number")
    return number


def load_execution_limits(env=None) -> ExecutionLimits:
    env = os.environ if env is None else env
    if not callable(getattr(env, "get", None)):
        raise ExecutionBlocked("Execution configuration must be a mapping")
    # Hard ceiling is code-enforced: configuration cannot raise it.
    requested = _positive_amount(
        env.get("POLYMARKET_MAX_ORDER_USD", str(DEFAULT_MAX_ORDER_USD)),
        "Maximum order amount",
    )
    max_order = min(requested, DEFAULT_MAX_ORDER_USD)
    daily = _positive_amount(
        env.get("POLYMARKET_MAX_DAILY_LOSS_USD", "3"),
        "Maximum daily loss",
    )
    return ExecutionLimits(max_order_usd=max_order, max_daily_loss_usd=daily)


def live_execution_is_armed(env=None) -> bool:
    env = os.environ if env is None else env
    return (
        callable(getattr(env, "get", None))
        and env.get("POLYMARKET_LIVE_TRADING_ENABLED") == "true"
        and env.get("POLYMARKET_LIVE_KILL_SWITCH", "true") == "false"
        and env.get("POLYMARKET_EXECUTION_ARMED") == "true"
    )


def validate_market_buy(asset_id: str, amount_usd: Any, daily_loss_usd: Any,
                        limits: ExecutionLimits) -> float:
    if not isinstance(asset_id, str) or not asset_id.strip() or len(asset_id) > 256:
        raise ExecutionBlocked("A valid outcome asset ID is required")
    amount = _positive_amount(amount_usd, "Order amount")
    loss = daily_loss_usd
    if isinstance(loss, bool) or loss is None:
        raise ExecutionBlocked("Current daily loss must be finite and nonnegative")
    try:
        loss = float(loss)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ExecutionBlocked("Current daily loss must be finite and nonnegative") from exc
    if not math.isfinite(loss) or loss < 0:
        raise ExecutionBlocked("Current daily loss must be finite and nonnegative")
    if amount > limits.max_order_usd:
        raise ExecutionBlocked("Order exceeds the hard per-order spending cap")
    if loss >= limits.max_daily_loss_usd:
        raise ExecutionBlocked("Daily loss limit reached; trading is stopped")
    if amount > limits.max_daily_loss_usd - loss:
        raise ExecutionBlocked("Order exceeds the remaining daily loss budget")
    return amount


async def create_authenticated_client(env=None):
    """Create an official SDK client; credentials remain in Railway secrets."""
    env = os.environ if env is None else env
    wallet = str(env.get("POLYMARKET_WALLET_ADDRESS", "")).strip()
    private_key = str(env.get("POLYMARKET_PRIVATE_KEY", "")).strip()
    if not wallet or not private_key:
        raise ExecutionBlocked(
            "Polymarket signer is not configured. Add credentials only in Railway Variables."
        )
    try:
        from polymarket import AsyncSecureClient
    except ImportError as exc:
        raise ExecutionBlocked("Official polymarket-client SDK is not installed") from exc
    return await AsyncSecureClient.create(private_key=private_key, wallet=wallet)


async def submit_market_buy(client, asset_id: str, amount_usd: Any,
                            daily_loss_usd: Any, env=None):
    """Submit one capped FAK buy only when all explicit gates are armed.

    This is deliberately not called by the continuous worker. Daily loss must
    come from a durable, reconciled account ledger before this function is used.
    """
    env = os.environ if env is None else env
    limits = load_execution_limits(env)
    amount = validate_market_buy(asset_id, amount_usd, daily_loss_usd, limits)
    if not live_execution_is_armed(env):
        raise ExecutionBlocked("Live execution is locked; paper mode remains active")
    response = await client.place_market_order(
        asset_id=asset_id,
        side="BUY",
        amount=f"{amount:.2f}",
        max_spend=f"{amount:.2f}",
        order_type="FAK",
    )
    if not getattr(response, "ok", False):
        message = getattr(response, "message", "CLOB rejected the order")
        raise ExecutionBlocked(str(message))
    return {
        "ok": True,
        "order_id": getattr(response, "order_id", None),
        "status": getattr(response, "status", None),
        "amount_usd": amount,
        "mode": "live",
    }
