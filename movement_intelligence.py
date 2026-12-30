"""Read-only multi-signal movement scoring for Solana candidates.

This module calculates independent 1m/5m chart features, market-flow and
liquidity features, and optional external-provider evidence. It ranks candidates
but NEVER authorizes, submits, or changes a trade. Callers must retain all
existing candle, route, wallet, fee, position and risk gates.
"""
from __future__ import annotations

import math
from typing import Any, Iterable, Mapping, Sequence

WEIGHTS = {
    "momentum": 20.0, "volume": 20.0, "buy_pressure": 20.0,
    "trend_alignment": 15.0, "accumulation": 10.0,
    "breakout": 10.0, "liquidity": 5.0,
}
MIN_CANDLES = 30


class MovementDataError(ValueError):
    """Raised when completed candle data cannot support a movement score."""


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
        return number if math.isfinite(number) else default
    except (TypeError, ValueError):
        return default


def _clamp(value: float, low: float = 0.0, high: float = 100.0) -> float:
    return max(low, min(high, value))


def _ema(values: Sequence[float], period: int) -> float:
    if len(values) < period:
        return sum(values) / len(values) if values else 0.0
    alpha = 2.0 / (period + 1.0)
    result = sum(values[:period]) / period
    for value in values[period:]:
        result = alpha * value + (1.0 - alpha) * result
    return result


def _rsi(values: Sequence[float], period: int = 14) -> float:
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    if len(changes) < period:
        return 50.0
    gains = [max(0.0, x) for x in changes[-period:]]
    losses = [max(0.0, -x) for x in changes[-period:]]
    avg_gain, avg_loss = sum(gains) / period, sum(losses) / period
    if avg_loss == 0:
        return 100.0 if avg_gain else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def _features(candles: Sequence[Mapping[str, Any]]) -> dict[str, float]:
    rows = list(candles)
    closes = [_finite(row.get("close")) for row in rows]
    highs = [_finite(row.get("high")) for row in rows]
    lows = [_finite(row.get("low")) for row in rows]
    volumes = [_finite(row.get("volume")) for row in rows]
    if len(rows) < MIN_CANDLES or any(x <= 0 for x in closes):
        raise ValueError("At least 30 valid completed candles are required")
    last = closes[-1]
    ema9, ema21, ema50 = (_ema(closes, n) for n in (9, 21, 50))
    ema12, ema26 = _ema(closes, 12), _ema(closes, 26)
    macd = (ema12 - ema26) / last * 100.0
    rsi = _rsi(closes)
    roc1 = (closes[-1] / closes[-2] - 1.0) * 100.0
    roc3 = (closes[-1] / closes[-4] - 1.0) * 100.0
    roc5 = (closes[-1] / closes[-6] - 1.0) * 100.0
    recent_vol = sum(volumes[-5:]) / 5.0
    baseline = sum(volumes[-25:-5]) / 20.0
    relative_volume = recent_vol / baseline if baseline > 0 else 0.0
    previous_peak = max(highs[-21:-1])
    breakout_pct = (last / previous_peak - 1.0) * 100.0 if previous_peak > 0 else 0.0
    typical = [(highs[i] + lows[i] + closes[i]) / 3.0 for i in range(len(rows))]
    vwap_den = sum(volumes[-20:])
    vwap = (sum(typical[-20+i] * volumes[-20+i] for i in range(20)) / vwap_den
            if vwap_den > 0 else last)
    vwap_gap_pct = (last / vwap - 1.0) * 100.0 if vwap else 0.0
    true_ranges = []
    for i in range(1, len(rows)):
        true_ranges.append(max(highs[i] - lows[i], abs(highs[i] - closes[i-1]),
                               abs(lows[i] - closes[i-1])))
    atr_pct = (sum(true_ranges[-14:]) / min(14, len(true_ranges[-14:])) / last * 100.0
               if true_ranges else 0.0)
    window = closes[-20:]
    mean = sum(window) / len(window)
    variance = sum((x - mean) ** 2 for x in window) / len(window)
    std = math.sqrt(variance)
    bb_position = (last - (mean - 2 * std)) / (4 * std) if std else 0.5
    up_candles = sum(1 for row in rows[-10:] if _finite(row.get("close")) > _finite(row.get("open")))
    down_candles = 10 - up_candles
    return {
        "rsi": rsi, "macd_pct": macd, "roc1_pct": roc1, "roc3_pct": roc3,
        "roc5_pct": roc5, "ema9": ema9, "ema21": ema21, "ema50": ema50,
        "relative_volume": relative_volume, "breakout_pct": breakout_pct,
        "vwap_gap_pct": vwap_gap_pct, "atr_pct": atr_pct,
        "bollinger_position": bb_position, "up_candles_10": float(up_candles),
        "down_candles_10": float(down_candles),
    }


def _group_scores(one: Mapping[str, float], five: Mapping[str, float],
                  market: Mapping[str, Any]) -> tuple[dict[str, float], list[str]]:
    # Signals are bounded so one extreme reading cannot dominate the ranking.
    momentum = _clamp(50 + one["roc3_pct"] * 7 + one["roc5_pct"] * 2
                     + one["macd_pct"] * 5)
    volume = _clamp(25 + max(0.0, one["relative_volume"] - 1.0) * 25
                    + max(0.0, five["relative_volume"] - 1.0) * 12)
    buys, sells = _finite(market.get("buys_m5"), -1), _finite(market.get("sells_m5"), -1)
    if buys < 0 or sells < 0 or buys + sells <= 0:
        pressure = 50.0
    else:
        pressure = _clamp(100.0 * buys / (buys + sells))
    aligned = (one["ema9"] > one["ema21"] and five["ema9"] > five["ema21"]
               and one["ema21"] >= one["ema50"] and five["ema21"] >= five["ema50"])
    trend = 85.0 if aligned else 25.0 if (one["ema9"] < one["ema21"]
                                          and five["ema9"] < five["ema21"]) else 50.0
    unique_buyers = _finite(market.get("unique_buyers_m5"), -1)
    unique_buyers_prev = _finite(market.get("unique_buyers_prev_m5"), -1)
    accumulation = ( _clamp(50 + (unique_buyers - unique_buyers_prev) * 5)
                    if unique_buyers >= 0 and unique_buyers_prev >= 0 else pressure)
    breakout = _clamp(50 + one["breakout_pct"] * 12
                      + max(0.0, five["breakout_pct"]) * 5)
    liquidity = _finite(market.get("liquidity_usd"), -1)
    impact = _finite(market.get("estimated_price_impact_pct"), -1)
    liquidity_score = ( _clamp(25 + math.log10(max(1.0, liquidity)) * 8
                               - max(0.0, impact) * 8)
                       if liquidity >= 0 and impact >= 0 else
                       _clamp(25 + math.log10(max(1.0, liquidity)) * 8)
                       if liquidity >= 0 else 50.0)
    scores = {"momentum": momentum, "volume": volume, "buy_pressure": pressure,
              "trend_alignment": trend, "accumulation": accumulation,
              "breakout": breakout, "liquidity": liquidity_score}
    warnings = []
    if one["rsi"] >= 78:
        warnings.append("1m_rsi_overbought")
    if one["roc1_pct"] < 0 and one["roc3_pct"] < 0:
        warnings.append("1m_momentum_fading")
    if buys >= 0 and sells >= 0 and sells > buys:
        warnings.append("recent_sell_pressure")
    if one["breakout_pct"] < -1.5:
        warnings.append("failed_or_below_recent_breakout")
    return scores, warnings


def score_candidate(candles_1m: Sequence[Mapping[str, Any]],
                    candles_5m: Sequence[Mapping[str, Any]],
                    market_data: Mapping[str, Any] | None = None,
                    provider_signals: Iterable[Mapping[str, Any]] = ()) -> dict[str, Any]:
    """Calculate transparent 0-100 score and evidence for one token.

    Provider signals are supplemental evidence only. Duplicate provider families
    are counted once, and their capped contribution cannot replace chart data.
    """
    one, five = _features(candles_1m), _features(candles_5m)
    market = market_data or {}
    groups, warnings = _group_scores(one, five, market)
    weighted = sum(groups[name] * weight for name, weight in WEIGHTS.items()) / 100.0
    providers: dict[str, float] = {}
    for item in provider_signals:
        if not isinstance(item, Mapping):
            continue
        family = str(item.get("family") or item.get("provider") or "").strip().lower()
        if not family:
            continue
        signal = str(item.get("signal") or "HOLD").upper()
        confidence = _clamp(_finite(item.get("confidence"), 50.0))
        contribution = confidence if signal == "BUY" else 100.0 - confidence if signal == "SELL" else 50.0
        providers[family] = max(providers.get(family, 0.0), contribution)
    provider_score = sum(providers.values()) / len(providers) if providers else 50.0
    # External providers can adjust ranking by at most 5 points in either direction.
    final_score = _clamp(weighted + (provider_score - 50.0) * 0.10)
    if one["ema9"] <= one["ema21"] or five["ema9"] <= five["ema21"]:
        warnings.append("1m_5m_trend_not_fully_aligned")
    if groups["buy_pressure"] < 45:
        warnings.append("buy_pressure_not_confirmed")
    return {
        "score": round(final_score, 2),
        "group_scores": {key: round(value, 2) for key, value in groups.items()},
        "features": {"1m": one, "5m": five},
        "provider_families_counted": sorted(providers),
        "warnings": sorted(set(warnings)),
        "chart_confirmation": {
            "1m_bullish": one["ema9"] > one["ema21"],
            "5m_bullish": five["ema9"] > five["ema21"],
        },
        "decision": "WATCH" if final_score >= 65 else "PASS",
        "trade_authorized": False,
    }


def rank_candidates(candidates: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Rank pre-scored candidates without changing their execution eligibility."""
    ranked = []
    for candidate in candidates:
        result = dict(candidate)
        result["movement_score"] = _finite((candidate.get("movement") or {}).get("score"))
        ranked.append(result)
    return sorted(ranked, key=lambda row: row["movement_score"], reverse=True)
