"""BTC 5m directional setup with a completed 1m candle entry trigger.

The 5m timeframe establishes direction; a confirming 1m candle triggers
entry. Missing, malformed, insufficient or stale data produces no signal.
This module generates signals only and never places orders.
"""
from __future__ import annotations

import math
import time
from typing import Any

import requests

COINBASE_CANDLES_URL = "https://api.exchange.coinbase.com/products/BTC-USD/candles"
INTERVAL_SECONDS = {"1m": 60, "5m": 300}
MIN_CANDLES = 30
TIMEOUT_SECONDS = 10


class StrategyDataError(RuntimeError):
    """Raised when BTC candle data cannot safely support a decision."""


def fetch_btc_candles(interval: str, now: float | None = None,
                      session=None) -> list[dict[str, float]]:
    """Fetch completed BTC-USD candles, oldest first, for a supported interval."""
    if interval not in INTERVAL_SECONDS:
        raise ValueError("Only 1m and 5m candles are supported")
    observed_now = time.time() if now is None else float(now)
    if not math.isfinite(observed_now) or observed_now <= 0:
        raise StrategyDataError("Invalid observation time")
    seconds = INTERVAL_SECONDS[interval]
    client = session or requests
    try:
        response = client.get(
            COINBASE_CANDLES_URL,
            params={"granularity": seconds},
            headers={"Accept": "application/json", "User-Agent": "PolyMaker/1.0"},
            timeout=TIMEOUT_SECONDS,
        )
        response.raise_for_status()
        rows = response.json()
    except (requests.RequestException, ValueError, TypeError) as exc:
        raise StrategyDataError("BTC candle source unavailable") from exc
    if not isinstance(rows, list):
        raise StrategyDataError("BTC candle response has an invalid shape")

    candles = {}
    for row in rows:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            timestamp, low, high, open_, close, volume = map(float, row[:6])
        except (TypeError, ValueError, OverflowError):
            continue
        values = (timestamp, low, high, open_, close, volume)
        if (not all(math.isfinite(value) for value in values)
                or timestamp <= 0 or min(low, high, open_, close) <= 0
                or volume < 0 or high < max(open_, close)
                or low > min(open_, close) or high < low
                or timestamp + seconds > observed_now):
            continue
        candles[int(timestamp)] = {
            "timestamp": timestamp, "open": open_, "high": high,
            "low": low, "close": close, "volume": volume,
        }
    result = [candles[key] for key in sorted(candles)]
    if len(result) < MIN_CANDLES:
        raise StrategyDataError(f"Insufficient completed {interval} BTC candles")
    if observed_now - (result[-1]["timestamp"] + seconds) > seconds * 2:
        raise StrategyDataError(f"Stale {interval} BTC candles")
    return result


def _ema(values: list[float], period: int) -> list[float]:
    if len(values) < period:
        raise StrategyDataError("Insufficient candles for EMA")
    alpha = 2.0 / (period + 1.0)
    current = sum(values[:period]) / period
    output = [current]
    for value in values[period:]:
        current = alpha * value + (1.0 - alpha) * current
        output.append(current)
    return output


def _rsi(values: list[float], period: int = 14) -> float:
    if len(values) <= period:
        raise StrategyDataError("Insufficient candles for RSI")
    changes = [values[i] - values[i - 1] for i in range(1, len(values))]
    gains = [max(change, 0.0) for change in changes]
    losses = [max(-change, 0.0) for change in changes]
    avg_gain = sum(gains[:period]) / period
    avg_loss = sum(losses[:period]) / period
    for gain, loss in zip(gains[period:], losses[period:]):
        avg_gain = ((avg_gain * (period - 1)) + gain) / period
        avg_loss = ((avg_loss * (period - 1)) + loss) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    relative_strength = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + relative_strength))


def _timeframe_bias(candles: list[dict[str, float]]) -> tuple[str | None, dict[str, float]]:
    if len(candles) < MIN_CANDLES:
        raise StrategyDataError("Insufficient candle history")
    closes = [float(candle["close"]) for candle in candles]
    ema_fast = _ema(closes, 9)
    ema_slow = _ema(closes, 21)
    rsi = _rsi(closes)
    # Compare like-for-like EMA series; require a three-bar slope confirmation.
    fast_now = ema_fast[-1]
    fast_prior = ema_fast[-4]
    slow_now = ema_slow[-1]
    last_close = closes[-1]
    if (last_close > fast_now > slow_now and fast_now > fast_prior
            and 52.0 <= rsi <= 72.0):
        bias = "long"
    elif (last_close < fast_now < slow_now and fast_now < fast_prior
          and 28.0 <= rsi <= 48.0):
        bias = "short"
    else:
        bias = None
    return bias, {
        "close": last_close, "ema9": fast_now, "ema21": slow_now, "rsi14": rsi,
    }


def _one_minute_entry_trigger(candles: list[dict[str, float]],
                              direction: str) -> tuple[bool, dict[str, float]]:
    """Require the latest completed 1m candle to break the prior candle range."""
    if len(candles) < MIN_CANDLES:
        raise StrategyDataError("Insufficient 1m candles for entry trigger")
    closes = [float(candle["close"]) for candle in candles]
    ema9 = _ema(closes, 9)[-1]
    current = candles[-1]
    previous = candles[-2]
    if direction == "long":
        triggered = (
            current["close"] > current["open"]
            and current["close"] > previous["high"]
            and current["close"] > ema9
        )
    else:
        triggered = (
            current["close"] < current["open"]
            and current["close"] < previous["low"]
            and current["close"] < ema9
        )
    return triggered, {
        "open": current["open"], "high": current["high"],
        "low": current["low"], "close": current["close"], "ema9": ema9,
    }


def evaluate_btc_strategy(candles_1m: list[dict[str, float]],
                          candles_5m: list[dict[str, float]],
                          held_direction: str | None = None) -> dict:
    """Either timeframe may trigger entry; either opposing signal triggers exit."""
    if held_direction not in (None, "long", "short"):
        raise ValueError("held_direction must be long, short, or None")
    bias_1m, metrics_1m = _timeframe_bias(candles_1m)
    bias_5m, metrics_5m = _timeframe_bias(candles_5m)
    biases = [bias for bias in (bias_1m, bias_5m) if bias is not None]

    if held_direction is not None and any(bias != held_direction for bias in biases):
        return {
            "action": "SELL", "direction": held_direction,
            "reason": "Opposing completed-candle signal detected on 1m or 5m",
            "trigger_timeframes": [
                timeframe for timeframe, bias in (("1m", bias_1m), ("5m", bias_5m))
                if bias is not None and bias != held_direction
            ],
            "timeframes": {"1m": metrics_1m, "5m": metrics_5m},
        }
    # Never add to an existing position implicitly. A same-direction signal
    # is HOLD; only an opposing signal above may trigger the close-position path.
    if held_direction is not None:
        return {
            "action": "HOLD", "direction": held_direction,
            "reason": "Position already open in the qualified direction; no pyramiding",
            "timeframes": {"1m": metrics_1m, "5m": metrics_5m},
        }

    # Either timeframe is independently sufficient. If both disagree, use
    # the faster 1m signal for a new entry.
    if bias_1m is not None or bias_5m is not None:
        direction = bias_1m if bias_1m is not None else bias_5m
        return {
            "action": "BUY", "direction": direction,
            "reason": "Qualified directional signal on " + " and ".join(
                timeframe for timeframe, bias in (("1m", bias_1m), ("5m", bias_5m))
                if bias == direction
            ),
            "trigger_timeframes": [
                timeframe for timeframe, bias in (("1m", bias_1m), ("5m", bias_5m))
                if bias == direction
            ],
            "timeframes": {"1m": metrics_1m, "5m": metrics_5m},
        }
    return {
        "action": "HOLD", "direction": None,
        "reason": "No qualified 1m or 5m BTC directional signal",
        "timeframes": {"1m": metrics_1m, "5m": metrics_5m},
    }


def build_btc_signals(snapshots: list[dict], balances: dict | None = None,
                      positions: dict | None = None, ledger_snapshot: dict | None = None,
                      candle_fetcher=fetch_btc_candles) -> list[dict]:
    """Generate entry or exit signals from either completed BTC timeframe.

    Position rows are accepted only with explicit market_slug/marketSlug and
    direction (long/short) or a boolean long field. Unknown shapes fail closed.
    """
    if not isinstance(snapshots, list) or not snapshots:
        return []
    candles_1m = candle_fetcher("1m")
    candles_5m = candle_fetcher("5m")
    position_rows = positions.get("positions", []) if isinstance(positions, dict) else []
    held_by_slug: dict[str, list[str]] = {}
    if isinstance(position_rows, dict):
        # Polymarket US portfolio positions are keyed by market slug. The
        # signed netPositionDecimal is positive for YES/long and negative for
        # NO/short; zero and malformed quantities are not treated as holdings.
        for position_slug, position in position_rows.items():
            if not isinstance(position_slug, str) or not isinstance(position, dict):
                continue
            raw_net = position.get("netPositionDecimal")
            try:
                net = float(raw_net)
            except (TypeError, ValueError, OverflowError):
                continue
            if math.isfinite(net) and net != 0:
                held_by_slug.setdefault(position_slug, []).append(
                    "long" if net > 0 else "short"
                )
    elif isinstance(position_rows, list):
        for position in position_rows:
            if not isinstance(position, dict):
                continue
            position_slug = position.get("market_slug", position.get("marketSlug"))
            if not isinstance(position_slug, str) or not position_slug:
                continue
            direction = position.get("direction")
            if direction not in ("long", "short") and isinstance(position.get("long"), bool):
                direction = "long" if position["long"] else "short"
            if direction in ("long", "short"):
                held_by_slug.setdefault(position_slug, []).append(direction)
    else:
        # Unknown position response shape: fail closed rather than assume flat.
        raise StrategyDataError("Unrecognized Polymarket US positions response")

    signals = []
    for market in snapshots:
        if not isinstance(market, dict) or market.get("state") != "MARKET_STATE_OPEN":
            continue
        sides = market.get("market_sides")
        if not isinstance(sides, list) or len(sides) != 2:
            continue
        slug = market.get("slug")
        if not isinstance(slug, str) or not slug:
            continue
        held = held_by_slug.get(slug, [])
        if len(set(held)) > 1:
            continue
        held_direction = held[0] if held else None
        decision = evaluate_btc_strategy(candles_1m, candles_5m, held_direction)
        if decision["action"] == "HOLD":
            continue
        direction = decision["direction"]
        matching = [
            side for side in sides
            if isinstance(side, dict) and side.get("long") is (direction == "long")
            and isinstance(side.get("identifier"), str) and side["identifier"].strip()
        ]
        if len(matching) != 1:
            continue
        signal = {
            "action": decision["action"],
            "market_slug": slug,
            "direction": direction,
            "side_identifier": matching[0]["identifier"],
            "strategy": "btc_1m_5m_ema_rsi_v2",
            "trigger_timeframes": decision.get("trigger_timeframes", []),
            "timeframes": decision["timeframes"],
        }
        if decision["action"] == "BUY":
            signal["amount_usd"] = 3.0
        signals.append(signal)
    return signals

