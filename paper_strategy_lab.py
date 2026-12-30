"""Isolated paper-only strategy laboratory for established Solana coins.

This module is deliberately independent of the production execution adapter.
It accepts completed 1m/5m candle features and market snapshots supplied by a
read-only caller. It never imports wallet, signer, Jupiter-order, or live-trade
code. Each strategy receives an independent paper ledger.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Mapping

STRATEGIES = (
    "baseline_current",
    "momentum_breakout",
    "pullback_reclaim",
    "ema_trend",
    "rsi_rebound",
    "vwap_reclaim",
    "volume_surge",
    "dual_timeframe_momentum",
    "macd_continuation",
    "range_breakout",
    "balanced_consensus",
)

DEFAULTS = {
    "starting_cash_usd": 100.0,
    "notional_usd": 5.0,
    "fee_bps_per_side": 30.0,
    "slippage_bps_per_side": 50.0,
    "stop_loss_pct": 4.0,
    "take_profit_pct": 7.0,
    "max_hold_bars": 30,
    "max_positions": 1,
}


def _num(obj: Mapping[str, Any], key: str, default: float = 0.0) -> float:
    try:
        return float(obj.get(key, default))
    except (TypeError, ValueError):
        return default


def strategy_signal(name: str, one: Mapping[str, Any], five: Mapping[str, Any],
                    market: Mapping[str, Any] | None = None) -> str:
    """Return BUY/HOLD/SELL from completed candle features only.

    DEX flow is optional confirmation, never a substitute for 1m/5m chart data.
    """
    if name not in STRATEGIES:
        raise ValueError(f"unknown strategy: {name}")
    m = market or {}
    rsi = _num(one, "rsi", 50)
    roc1, roc3, roc5 = (_num(one, k) for k in ("roc1_pct", "roc3_pct", "roc5_pct"))
    ema_up = _num(one, "ema9") > _num(one, "ema21")
    ema5_up = _num(five, "ema9") > _num(five, "ema21")
    ema_stack = (_num(one, "ema21") > _num(one, "ema50")
                 and _num(five, "ema21") > _num(five, "ema50"))
    rv = _num(one, "relative_volume")
    breakout = _num(one, "breakout_pct")
    vwap = _num(one, "vwap_gap_pct")
    macd = _num(one, "macd_pct")
    flow = _num(m, "buys_m5") > _num(m, "sells_m5")
    bullish = ema_up and ema5_up

    rules = {
        "baseline_current": bullish and roc3 > 0 and rv >= 1.0,
        "momentum_breakout": bullish and breakout >= 0.15 and roc1 > 0 and rv >= 1.3,
        "pullback_reclaim": ema5_up and -1.5 <= roc3 <= 0.15 and roc1 > 0 and rsi < 68,
        "ema_trend": bullish and ema_stack and roc5 > 0,
        "rsi_rebound": 38 <= rsi <= 55 and roc1 > 0 and roc3 > -0.5 and ema5_up,
        "vwap_reclaim": vwap > 0 and roc1 > 0 and ema_up and ema5_up,
        "volume_surge": rv >= 1.8 and roc1 > 0 and roc3 > 0 and bullish,
        "dual_timeframe_momentum": roc3 > 0.15 and _num(five, "roc3_pct") > 0.25 and bullish,
        "macd_continuation": macd > 0 and _num(five, "macd_pct") > 0 and bullish and roc1 > 0,
        "range_breakout": breakout > 0.4 and rv >= 1.15 and bullish,
        "balanced_consensus": bullish and roc3 > 0 and roc5 > 0 and rv >= 1.1
                              and rsi < 75 and (flow or _num(m, "buys_m5", -1) < 0),
    }
    return "BUY" if rules[name] else "HOLD"


@dataclass
class PaperPosition:
    mint: str
    quantity: float
    entry_price: float
    entry_cost: float
    bars_held: int = 0


@dataclass
class PaperAccount:
    strategy: str
    cash_usd: float = DEFAULTS["starting_cash_usd"]
    notional_usd: float = DEFAULTS["notional_usd"]
    fee_bps_per_side: float = DEFAULTS["fee_bps_per_side"]
    slippage_bps_per_side: float = DEFAULTS["slippage_bps_per_side"]
    stop_loss_pct: float = DEFAULTS["stop_loss_pct"]
    take_profit_pct: float = DEFAULTS["take_profit_pct"]
    max_hold_bars: int = DEFAULTS["max_hold_bars"]
    positions: dict[str, PaperPosition] = field(default_factory=dict)
    trades: list[dict[str, Any]] = field(default_factory=list)
    realized_pnl_usd: float = 0.0

    def _cost_rate(self) -> float:
        return (self.fee_bps_per_side + self.slippage_bps_per_side) / 10_000.0

    def step(self, mint: str, price: float, one: Mapping[str, Any],
             five: Mapping[str, Any], market: Mapping[str, Any] | None = None) -> str:
        """Advance one completed-candle observation for this strategy/mint."""
        if price <= 0:
            return "HOLD"
        pos = self.positions.get(mint)
        if pos:
            pos.bars_held += 1
            move_pct = (price / pos.entry_price - 1.0) * 100.0
            signal = strategy_signal(self.strategy, one, five, market)
            reason = None
            if move_pct <= -self.stop_loss_pct:
                reason = "stop_loss"
            elif move_pct >= self.take_profit_pct:
                reason = "take_profit"
            elif signal == "SELL":
                reason = "strategy_exit"
            elif pos.bars_held >= self.max_hold_bars:
                reason = "max_hold"
            if reason:
                fill = price * (1.0 - self._cost_rate())
                proceeds = pos.quantity * fill
                pnl = proceeds - pos.entry_cost
                self.cash_usd += proceeds
                self.realized_pnl_usd += pnl
                self.trades.append({"mint": mint, "side": "SELL", "reason": reason,
                                    "price": fill, "pnl_usd": pnl,
                                    "bars_held": pos.bars_held})
                del self.positions[mint]
                return "SELL"
            return "HOLD"
        if strategy_signal(self.strategy, one, five, market) != "BUY":
            return "HOLD"
        if self.cash_usd < self.notional_usd or len(self.positions) >= 1:
            return "HOLD"
        fill = price * (1.0 + self._cost_rate())
        cost = self.notional_usd
        quantity = cost / fill
        self.cash_usd -= cost
        self.positions[mint] = PaperPosition(mint, quantity, fill, cost)
        self.trades.append({"mint": mint, "side": "BUY", "price": fill,
                            "cost_usd": cost, "quantity": quantity})
        return "BUY"

    def summary(self, marks: Mapping[str, float] | None = None) -> dict[str, Any]:
        marks = marks or {}
        unrealized = sum(
            pos.quantity * float(marks.get(mint, pos.entry_price)) - pos.entry_cost
            for mint, pos in self.positions.items()
        )
        wins = sum(1 for row in self.trades if row.get("side") == "SELL"
                   and row.get("pnl_usd", 0) > 0)
        closed = sum(1 for row in self.trades if row.get("side") == "SELL")
        return {
            "strategy": self.strategy, "cash_usd": round(self.cash_usd, 4),
            "realized_pnl_usd": round(self.realized_pnl_usd, 4),
            "unrealized_pnl_usd": round(unrealized, 4),
            "equity_usd": round(self.cash_usd + unrealized
                                + sum(p.entry_cost for p in self.positions.values()), 4),
            "closed_trades": closed, "wins": wins,
            "win_rate_pct": round(100 * wins / closed, 2) if closed else None,
            "open_positions": len(self.positions), "paper_only": True,
        }


def create_accounts(**overrides: float) -> dict[str, PaperAccount]:
    """Create isolated accounts with identical assumptions for fair comparison."""
    config = {**DEFAULTS, **overrides}
    return {
        name: PaperAccount(
            strategy=name,
            cash_usd=float(config["starting_cash_usd"]),
            notional_usd=float(config["notional_usd"]),
            fee_bps_per_side=float(config["fee_bps_per_side"]),
            slippage_bps_per_side=float(config["slippage_bps_per_side"]),
            stop_loss_pct=float(config["stop_loss_pct"]),
            take_profit_pct=float(config["take_profit_pct"]),
            max_hold_bars=int(config["max_hold_bars"]),
        )
        for name in STRATEGIES
    }
