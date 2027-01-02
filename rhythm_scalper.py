"""Single-mint, paper-only rhythm scalper.

This module evaluates completed 1m/5m candles and market-flow evidence. It
simulates fills at candle closes and deducts an explicitly supplied round-trip
cost estimate. It has no wallet, RPC, swap, or live-order imports.
"""
from __future__ import annotations

import math
import os
from dataclasses import dataclass
from typing import Any, Mapping, Sequence

from movement_intelligence import score_candidate

DESIGNATED_MINT = os.getenv(
    "RHYTHM_SCALPER_MINT",
    "no8XwMvnRRmRs9HSDPNPXWvqghp9cn49QpKyLT7pump",
).strip()
if not DESIGNATED_MINT:
    raise RuntimeError("RHYTHM_SCALPER_MINT must be a Solana mint address")


@dataclass(frozen=True)
class ScalperConfig:
    """All market and profitability gates must be explicitly configured."""
    min_liquidity_usd: float
    min_volume_5m_usd: float
    min_buy_ratio: float
    min_relative_volume: float
    round_trip_cost_bps: float
    take_profit_net_bps: float
    stop_loss_net_bps: float
    max_trade_usd: float = 3.0
    cooldown_candles: int = 2
    min_movement_score: float = 65.0
    require_ema_confirmation: bool = True
    require_five_minute_bullish: bool = True
    require_dip_rebound: bool = True
    min_candle_range_pct: float = 1.0
    max_candle_range_pct: float = 2.0
    exit_on_trend_break: bool = False


def new_state(mint: str = DESIGNATED_MINT) -> dict[str, Any]:
    if mint != DESIGNATED_MINT:
        raise ValueError("Only the designated mint is permitted")
    return {"mint": mint, "position": None, "last_exit_candle": None, "trades": []}


def _valid_config(config: ScalperConfig) -> None:
    values = (
        config.min_liquidity_usd, config.min_volume_5m_usd,
        config.min_buy_ratio, config.min_relative_volume,
        config.round_trip_cost_bps, config.take_profit_net_bps,
        config.stop_loss_net_bps, config.max_trade_usd,
        config.min_movement_score, config.min_candle_range_pct,
        config.max_candle_range_pct,
    )
    if any(isinstance(v, bool) or not isinstance(v, (int, float))
           or not math.isfinite(v) for v in values):
        raise ValueError("Scalper configuration values must be finite numbers")
    if any(v < 0 for v in values):
        raise ValueError("Scalper limits cannot be negative")
    if (config.min_buy_ratio > 1 or config.cooldown_candles < 0
            or config.min_movement_score > 100
            or config.min_candle_range_pct > config.max_candle_range_pct):
        raise ValueError("Invalid buying-pressure or cooldown setting")


def evaluate_tick(
    mint: str,
    candles_1m: Sequence[Mapping[str, Any]],
    candles_5m: Sequence[Mapping[str, Any]],
    market_data: Mapping[str, Any],
    state: dict[str, Any],
    config: ScalperConfig,
) -> dict[str, Any]:
    """Update one paper-only tick and return a transparent HOLD/BUY/SELL result."""
    _valid_config(config)
    if mint != DESIGNATED_MINT or state.get("mint") != DESIGNATED_MINT:
        return {"action": "HOLD", "reason": "mint_not_designated", "paper_only": True}
    if state.get("position") and state["position"].get("mint") != mint:
        return {"action": "HOLD", "reason": "position_mint_mismatch", "paper_only": True}
    if len(candles_1m) < 30 or len(candles_5m) < 30:
        return {"action": "HOLD", "reason": "insufficient_completed_candles", "paper_only": True}

    try:
        movement = score_candidate(candles_1m, candles_5m, market_data)
        latest = candles_1m[-1]
        candle_open = float(latest["open"])
        candle_high = float(latest["high"])
        candle_low = float(latest["low"])
        close = float(latest["close"])
        prior_close = float(candles_1m[-2]["close"])
        recent_low = min(float(row["low"]) for row in candles_1m[-4:-1])
        liquidity = float(market_data.get("liquidity_usd", 0))
        volume_5m = float(market_data.get("volume_5m_usd", 0))
        buys = float(market_data.get("buys_m5", 0))
        sells = float(market_data.get("sells_m5", 0))
    except (KeyError, TypeError, ValueError, OverflowError):
        return {"action": "HOLD", "reason": "invalid_market_data", "paper_only": True}

    if not all(math.isfinite(v) for v in
               (candle_open, candle_high, candle_low, close, prior_close, recent_low, liquidity, volume_5m, buys, sells)):
        return {"action": "HOLD", "reason": "non_finite_market_data", "paper_only": True}
    if (candle_open <= 0 or candle_high < candle_low or candle_low <= 0
            or close <= 0 or prior_close <= 0 or liquidity < 0 or volume_5m < 0
            or buys < 0 or sells < 0):
        return {"action": "HOLD", "reason": "invalid_market_data", "paper_only": True}
    market_checks = {
        "liquidity_usd": round(liquidity, 2),
        "min_liquidity_usd": float(config.min_liquidity_usd),
        "volume_5m_usd": round(volume_5m, 2),
        "min_volume_5m_usd": float(config.min_volume_5m_usd),
        "buys_m5": int(buys),
        "sells_m5": int(sells),
    }
    features = movement["features"]["1m"]
    buy_ratio = buys / (buys + sells) if buys + sells > 0 else 0.0
    relative_volume = features["relative_volume"]
    candle_range_pct = (candle_high - candle_low) / candle_open * 100.0
    position = state.get("position")
    candle_id = candles_1m[-1].get("timestamp")

    if position is not None:
        if position.get("mint") != mint:
            return {"action": "HOLD", "reason": "position_mint_mismatch", "paper_only": True}
        entry = float(position["entry_price"])
        units = float(position["units"])
        budget = float(position["budget_usd"])
        gross_pnl = (close - entry) * units
        estimated_cost = budget * config.round_trip_cost_bps / 10000.0
        net_pnl = gross_pnl - estimated_cost
        net_bps = net_pnl / budget * 10000.0
        trend_broken = (
            features["ema9"] <= features["ema21"]
            or buy_ratio < 0.5
            or movement["group_scores"]["buy_pressure"] < 45
        )
        reason = None
        if net_bps >= config.take_profit_net_bps:
            reason = "net_take_profit"
        elif net_bps <= -config.stop_loss_net_bps:
            reason = "net_stop_loss"
        elif config.exit_on_trend_break and trend_broken:
            reason = "momentum_or_buy_pressure_broke"
        if reason:
            trade = {
                "mint": mint, "entry_price": entry, "exit_price": close,
                "budget_usd": budget, "units": units,
                "estimated_round_trip_cost_usd": round(estimated_cost, 8),
                "realized_net_pnl_usd": round(net_pnl, 8),
                "realized_net_bps": round(net_bps, 4),
                "exit_reason": reason, "paper_only": True,
            }
            state.setdefault("trades", []).append(trade)
            state["position"] = None
            state["last_exit_candle"] = candle_id
            return {"action": "SELL", "reason": reason, "trade": trade,
                    "movement": movement, "paper_only": True}
        return {"action": "HOLD", "reason": "position_open_no_exit_signal",
                "net_pnl_estimate_usd": round(net_pnl, 8),
                "movement": movement, "market_checks": market_checks,
                "paper_only": True}

    # Liquidity and volume gates apply to new entries only. They must never
    # prevent an open paper position from reaching its stop, target, or trend exit.
    if liquidity < config.min_liquidity_usd or volume_5m < config.min_volume_5m_usd:
        return {"action": "HOLD", "reason": "liquidity_or_volume_below_minimum",
                "movement": movement, "market_checks": market_checks,
                "paper_only": True}

    if state.get("last_exit_candle") is not None:
        try:
            elapsed = float(candle_id) - float(state["last_exit_candle"])
        except (TypeError, ValueError):
            return {"action": "HOLD", "reason": "cooldown_timestamp_unavailable",
                    "paper_only": True}
        if elapsed < config.cooldown_candles * 60:
            return {"action": "HOLD", "reason": "cooldown", "paper_only": True}

    dip_rebound = close > recent_low and close > prior_close
    entry_checks = {
        "movement_score": round(float(movement["score"]), 3),
        "min_movement_score": float(config.min_movement_score),
        "ema9_above_ema21": bool(features["ema9"] > features["ema21"]),
        "five_minute_bullish": bool(movement["chart_confirmation"]["5m_bullish"]),
        "buy_ratio": round(buy_ratio, 4),
        "min_buy_ratio": float(config.min_buy_ratio),
        "relative_volume": round(float(relative_volume), 4),
        "latest_1m_candle_range_pct": round(candle_range_pct, 4),
        "min_candle_range_pct": float(config.min_candle_range_pct),
        "max_candle_range_pct": float(config.max_candle_range_pct),
        "min_relative_volume": float(config.min_relative_volume),
        "dip_rebound": bool(dip_rebound),
        "require_ema_confirmation": bool(config.require_ema_confirmation),
        "require_five_minute_bullish": bool(config.require_five_minute_bullish),
        "require_dip_rebound": bool(config.require_dip_rebound),
    }
    confirmed = (
        movement["score"] >= config.min_movement_score
        and (not config.require_ema_confirmation or entry_checks["ema9_above_ema21"])
        and (not config.require_five_minute_bullish or entry_checks["five_minute_bullish"])
        and buy_ratio >= config.min_buy_ratio
        and relative_volume >= config.min_relative_volume
        and config.min_candle_range_pct <= candle_range_pct <= config.max_candle_range_pct
        and (not config.require_dip_rebound or dip_rebound)
    )
    if not confirmed:
        return {"action": "HOLD", "reason": "entry_confirmation_missing",
                "entry_checks": entry_checks, "market_checks": market_checks,
                "movement": movement, "paper_only": True}

    budget = min(float(config.max_trade_usd), 3.0)
    if budget <= 0:
        return {"action": "HOLD", "reason": "paper_budget_zero", "paper_only": True}
    state["position"] = {
        "mint": mint, "entry_price": close, "units": budget / close,
        "budget_usd": budget, "entry_candle": candle_id,
    }
    return {"action": "BUY", "reason": "dip_rebound_with_confirmed_flow",
            "paper_position": dict(state["position"]), "movement": movement,
            "entry_checks": entry_checks, "market_checks": market_checks,
            "paper_only": True, "live_order_submitted": False}
