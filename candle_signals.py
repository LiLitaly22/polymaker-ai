"""Verified completed 1m/5m OHLCV candles from GeckoTerminal.

The caller supplies a Solana pool address and token mint. Incomplete current
candles are discarded; stale or insufficient history raises and must HOLD.
"""
from __future__ import annotations

import math
import threading
import time
from typing import Any

import requests

BASE_URL = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
TIMEOUT = 12
MIN_CANDLES = 30
CACHE_SECONDS = {"1m": 12, "5m": 35}
_SESSION = requests.Session()
_LOCK = threading.RLock()
_CACHE: dict[tuple[str, str, str], tuple[float, list[dict[str, float]]]] = {}
_LAST_REQUEST = 0.0
_RATE_LIMIT_UNTIL = 0.0


class CandleDataError(RuntimeError):
    pass


def fetch_closed_candles(pool_address: str, token_mint: str, interval: str,
                         now: float | None = None) -> list[dict[str, float]]:
    """Return oldest-to-newest completed OHLCV candles for 1m or 5m."""
    global _LAST_REQUEST, _RATE_LIMIT_UNTIL
    if interval not in ("1m", "5m"):
        raise ValueError("Only 1m and 5m candles are supported")
    if not isinstance(pool_address, str) or not pool_address:
        raise CandleDataError("Pool address missing")
    observed_now = time.time() if now is None else float(now)
    cache_key = (pool_address, token_mint, interval)
    with _LOCK:
        cached = _CACHE.get(cache_key)
        ttl = CACHE_SECONDS[interval]
        if cached and observed_now - cached[0] < ttl:
            return list(cached[1])
        monotonic_now = time.monotonic()
        delay = max(10.0 - (monotonic_now - _LAST_REQUEST),
                    _RATE_LIMIT_UNTIL - monotonic_now)
        if delay > 0:
            time.sleep(delay)
        aggregate = 1 if interval == "1m" else 5
        response = _SESSION.get(
            BASE_URL.format(pool=pool_address),
            params={"aggregate": aggregate, "limit": 80, "currency": "usd",
                    "token": token_mint, "include_empty_intervals": "true"},
            headers={"Accept": "application/json"}, timeout=TIMEOUT,
        )
        _LAST_REQUEST = time.monotonic()
        if response.status_code == 429:
            retry_after = response.headers.get("Retry-After", "")
            try:
                cooldown = float(retry_after)
            except (TypeError, ValueError):
                cooldown = 30.0
            # Share cooldown across 1m/5m requests; never fall back to stale candles.
            _RATE_LIMIT_UNTIL = max(
                _RATE_LIMIT_UNTIL,
                time.monotonic() + max(30.0, min(cooldown, 120.0)),
            )
    response.raise_for_status()
    payload: Any = response.json()
    try:
        rows = payload["data"]["attributes"]["ohlcv_list"]
    except (KeyError, TypeError) as exc:
        raise CandleDataError("OHLCV response schema unavailable") from exc
    seconds = 60 if interval == "1m" else 300
    candles: list[dict[str, float]] = []
    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, list) or len(row) < 6:
            continue
        try:
            timestamp, open_, high, low, close, volume = map(float, row[:6])
        except (TypeError, ValueError):
            continue
        if (not all(math.isfinite(value) for value in
                    (timestamp, open_, high, low, close, volume))
                or timestamp <= 0 or close <= 0 or open_ <= 0 or high <= 0 or low <= 0
                or high < max(open_, close) or low > min(open_, close)
                or high < low or volume < 0 or timestamp + seconds > observed_now):
            continue
        candles.append({"timestamp": timestamp, "open": open_, "high": high,
                        "low": low, "close": close, "volume": volume})
    candles.sort(key=lambda item: item["timestamp"])
    # De-duplicate timestamps and reject malformed/partial history.
    unique = {item["timestamp"]: item for item in candles}
    candles = [unique[key] for key in sorted(unique)]
    if len(candles) < MIN_CANDLES:
        raise CandleDataError(f"Insufficient completed {interval} candle history")
    if observed_now - (candles[-1]["timestamp"] + seconds) > seconds * 3:
        raise CandleDataError(f"Stale {interval} candles")
    with _LOCK:
        _CACHE[cache_key] = (observed_now, candles)
    return list(candles)


def clear_cache() -> None:
    with _LOCK:
        _CACHE.clear()
