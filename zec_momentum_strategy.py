"""Fail-closed ZEC momentum decision rules.

Decision-only: no wallet access, signing, transaction submission, or retry.
The executor must revalidate every condition immediately before execution.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

ZEC_SOL_MINT = "A7bdiYdS5GjqGFtxf17ppRHtDKPkkRqbKtR27dxvQXaS"
MAX_TRADE_USD = 3.00
MIN_LIQUIDITY_USD = 100_000.0
MIN_5M_VOLUME_USD = 10_000.0
MIN_BUY_SELL_RATIO = 1.15
MAX_CHASE_1M_PCT = 3.0
MAX_PULLBACK_PCT = 4.0
MIN_RECOVERY_FROM_LOW_PCT = 0.5
MIN_NET_ROUND_TRIP_PCT = 0.75
MIN_15M_TREND_PCT = 0.20
MIN_1H_TREND_PCT = 0.0
MIN_VOLUME_EXPANSION = 1.20
MAX_5M_VOLATILITY_PCT = 2.50
MAX_QUOTE_AGE_SECONDS = 5.0
MAX_PRICE_IMPACT_PCT = 0.50
HARD_STOP_LOSS_PCT = 2.0
TAKE_PROFIT_PCT = 2.0
EXIT_REVERSAL_1M_PCT = -1.5
EXIT_REVERSAL_5M_PCT = -2.5


@dataclass(frozen=True)
class MarketSnapshot:
    mint: str
    price_usd: float
    change_1m_pct: float
    change_5m_pct: float
    buy_sell_ratio_5m: float
    volume_5m_usd: float
    liquidity_usd: float
    pullback_from_recent_high_pct: float
    recovery_from_recent_low_pct: float
    round_trip_net_pnl_pct: float
    route_buy_available: bool
    route_sell_available: bool
    developer_sold: bool = False
    trend_15m_pct: Optional[float] = None
    trend_1h_pct: Optional[float] = None
    volume_expansion_5m: Optional[float] = None
    volatility_5m_pct: Optional[float] = None
    quote_age_seconds: Optional[float] = None
    estimated_price_impact_pct: Optional[float] = None


@dataclass(frozen=True)
class Decision:
    action: str
    reason: str
    trade_usd: float = 0.0


def _finite(value: float) -> bool:
    try:
        number = float(value)
        return number == number and abs(number) < float("inf")
    except (TypeError, ValueError):
        return False


def _finite_nonnegative(value: float) -> bool:
    return _finite(value) and float(value) >= 0


def evaluate_entry(snapshot: MarketSnapshot, trade_usd: float = 3.0) -> Decision:
    """Enter only after a pullback, recovery, and independently confirmed edge."""
    if snapshot.mint != ZEC_SOL_MINT:
        return Decision("HOLD", "mint_not_allowlisted")
    if not _finite(trade_usd) or not (0.5 <= float(trade_usd) <= MAX_TRADE_USD):
        return Decision("HOLD", "trade_size_outside_cap")

    nonnegative = (
        snapshot.price_usd, snapshot.buy_sell_ratio_5m, snapshot.volume_5m_usd,
        snapshot.liquidity_usd, snapshot.pullback_from_recent_high_pct,
        snapshot.recovery_from_recent_low_pct,
    )
    signed = (snapshot.change_1m_pct, snapshot.change_5m_pct,
              snapshot.round_trip_net_pnl_pct)
    if not all(_finite_nonnegative(v) for v in nonnegative) or not all(_finite(v) for v in signed):
        return Decision("HOLD", "invalid_market_data")
    if not isinstance(snapshot.route_buy_available, bool) or not isinstance(snapshot.route_sell_available, bool):
        return Decision("HOLD", "invalid_route_data")
    if not snapshot.route_buy_available or not snapshot.route_sell_available:
        return Decision("HOLD", "two_way_route_unavailable")
    if snapshot.liquidity_usd < MIN_LIQUIDITY_USD:
        return Decision("HOLD", "liquidity_below_floor")
    if snapshot.volume_5m_usd < MIN_5M_VOLUME_USD:
        return Decision("HOLD", "volume_below_floor")
    if snapshot.round_trip_net_pnl_pct < MIN_NET_ROUND_TRIP_PCT:
        return Decision("HOLD", "fees_and_slippage_leave_no_edge")

    required = (
        snapshot.trend_15m_pct, snapshot.trend_1h_pct,
        snapshot.volume_expansion_5m, snapshot.volatility_5m_pct,
        snapshot.quote_age_seconds, snapshot.estimated_price_impact_pct,
    )
    if any(v is None for v in required):
        return Decision("HOLD", "missing_confirmation_data")
    if not all(_finite(v) for v in required):
        return Decision("HOLD", "invalid_confirmation_data")
    if not all(_finite_nonnegative(v) for v in (
        snapshot.volume_expansion_5m, snapshot.volatility_5m_pct,
        snapshot.quote_age_seconds, snapshot.estimated_price_impact_pct,
    )):
        return Decision("HOLD", "invalid_confirmation_data")
    if snapshot.trend_15m_pct < MIN_15M_TREND_PCT or snapshot.trend_1h_pct <= MIN_1H_TREND_PCT:
        return Decision("HOLD", "higher_timeframe_trend_not_confirmed")
    if snapshot.volume_expansion_5m < MIN_VOLUME_EXPANSION:
        return Decision("HOLD", "volume_not_expanding")
    if snapshot.volatility_5m_pct > MAX_5M_VOLATILITY_PCT:
        return Decision("HOLD", "volatility_too_high")
    if snapshot.quote_age_seconds > MAX_QUOTE_AGE_SECONDS:
        return Decision("HOLD", "quote_too_old")
    if snapshot.estimated_price_impact_pct > MAX_PRICE_IMPACT_PCT:
        return Decision("HOLD", "price_impact_too_high")
    if snapshot.developer_sold:
        return Decision("HOLD", "developer_sell_detected")
    if snapshot.change_1m_pct > MAX_CHASE_1M_PCT:
        return Decision("HOLD", "avoid_chasing_spike")
    if snapshot.change_5m_pct <= 0 or snapshot.buy_sell_ratio_5m < MIN_BUY_SELL_RATIO:
        return Decision("HOLD", "buying_pressure_not_confirmed")
    if not (0 < snapshot.pullback_from_recent_high_pct <= MAX_PULLBACK_PCT):
        return Decision("HOLD", "no_qualifying_pullback")
    if snapshot.recovery_from_recent_low_pct < MIN_RECOVERY_FROM_LOW_PCT:
        return Decision("HOLD", "pullback_not_recovering")
    return Decision("BUY", "pullback_recovery_with_buying_pressure", round(float(trade_usd), 2))


def evaluate_position(
    snapshot: MarketSnapshot,
    entry_price_usd: float,
    net_return_pct: Optional[float] = None,
) -> Decision:
    """Use fee-inclusive net return; never silently substitute price-only P&L."""
    if snapshot.mint != ZEC_SOL_MINT:
        return Decision("HOLD", "mint_not_allowlisted")
    if snapshot.developer_sold:
        return Decision("SELL", "developer_wallet_sell")
    if not _finite_nonnegative(snapshot.price_usd) or not _finite(entry_price_usd) or entry_price_usd <= 0:
        return Decision("HOLD", "invalid_position_or_market_data")
    if net_return_pct is None or not _finite(net_return_pct):
        return Decision("HOLD", "net_return_unavailable")
    if float(net_return_pct) <= -HARD_STOP_LOSS_PCT:
        return Decision("SELL", "hard_stop_loss_net")
    if float(net_return_pct) >= TAKE_PROFIT_PCT:
        return Decision("SELL", "take_profit_net")
    if (_finite(snapshot.change_1m_pct) and _finite(snapshot.change_5m_pct)
            and snapshot.change_1m_pct <= EXIT_REVERSAL_1M_PCT
            and snapshot.change_5m_pct <= EXIT_REVERSAL_5M_PCT):
        return Decision("SELL", "momentum_reversal")
    return Decision("HOLD", "position_within_exit_rules")
