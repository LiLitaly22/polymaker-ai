"""Read-only Massive (formerly Polygon.io) crypto aggregate diagnostics.

This provider covers centralized-exchange crypto pairs, not Solana DEX pool
markets. Its candles are diagnostic/reference data only and are never substituted
for the strategy's token-specific GeckoTerminal 1m/5m candles.
"""
from __future__ import annotations

import os
import time

import requests

BASE_URL = "https://api.massive.com/v2/aggs/ticker/{ticker}/range/{multiplier}/minute/{start}/{end}"
TIMEOUT_SECONDS = 15
MIN_COMPLETED_BARS = 30
SESSION = requests.Session()


class MassiveDataError(RuntimeError):
    """Sanitized upstream/provider error; never contains a URL or API key."""


def _api_key() -> str:
    return (os.environ.get("POLYGON_API_KEY") or
            os.environ.get("MASSIVE_API_KEY") or "").strip()


def fetch_completed_bars(interval_minutes: int, ticker: str = "X:BTCUSD",
                         now: float | None = None) -> list[dict[str, float]]:
    """Fetch completed OHLCV bars for a supported Massive crypto pair."""
    if interval_minutes not in (1, 5):
        raise ValueError("Only 1m and 5m bars are supported")
    key = _api_key()
    if not key:
        raise MassiveDataError("api_key_missing")
    observed_now = time.time() if now is None else float(now)
    end_ms = int(observed_now * 1000)
    start_ms = end_ms - (48 * 60 * 60 * 1000)
    url = BASE_URL.format(
        ticker=ticker, multiplier=interval_minutes,
        start=start_ms, end=end_ms,
    )
    try:
        response = SESSION.get(
            url, params={"adjusted": "true", "sort": "asc", "limit": 50000,
                         "apiKey": key}, timeout=TIMEOUT_SECONDS,
        )
        if response.status_code in (401, 403):
            raise MassiveDataError("authentication_or_plan_access_denied")
        if response.status_code == 429:
            raise MassiveDataError("provider_rate_limited")
        response.raise_for_status()
        payload = response.json()
    except MassiveDataError:
        raise
    except requests.Timeout as exc:
        raise MassiveDataError("provider_timeout") from exc
    except requests.RequestException as exc:
        raise MassiveDataError("provider_request_failed") from exc
    except ValueError as exc:
        raise MassiveDataError("provider_invalid_json") from exc

    if not isinstance(payload, dict):
        raise MassiveDataError("provider_response_invalid")
    status = str(payload.get("status") or "").upper()
    if status == "DELAYED":
        raise MassiveDataError("provider_data_delayed")
    if status == "ERROR":
        raise MassiveDataError("provider_rejected_request")
    rows = payload.get("results")
    if not isinstance(rows, list):
        raise MassiveDataError("aggregate_results_missing")

    interval_ms = interval_minutes * 60 * 1000
    bars = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            timestamp = float(row["t"])
            open_ = float(row["o"])
            high = float(row["h"])
            low = float(row["l"])
            close = float(row["c"])
            volume = float(row.get("v", 0))
        except (KeyError, TypeError, ValueError):
            continue
        values = (timestamp, open_, high, low, close, volume)
        if (not all(value == value and abs(value) != float("inf") for value in values)
                or timestamp <= 0 or min(open_, high, low, close) <= 0
                or volume < 0 or high < max(open_, close)
                or low > min(open_, close) or high < low
                or timestamp + interval_ms > end_ms):
            continue
        bars.append({"timestamp": timestamp / 1000.0, "open": open_,
                     "high": high, "low": low, "close": close,
                     "volume": volume})
    bars.sort(key=lambda bar: bar["timestamp"])
    unique = {bar["timestamp"]: bar for bar in bars}
    bars = [unique[key] for key in sorted(unique)]
    if len(bars) < MIN_COMPLETED_BARS:
        raise MassiveDataError("insufficient_completed_bars")
    stale_after_seconds = interval_minutes * 60 * 3
    latest_bar_close = bars[-1]["timestamp"] + interval_minutes * 60
    if observed_now - latest_bar_close > stale_after_seconds:
        raise MassiveDataError(f"aggregate_bars_stale_{interval_minutes}m")
    return bars


def verify_connection(now: float | None = None) -> dict:
    """Authenticate and verify recent completed BTC/USD 1m and 5m bars."""
    one = fetch_completed_bars(1, now=now)
    five = fetch_completed_bars(5, now=now)
    return {
        "provider": "Massive (formerly Polygon.io)",
        "authenticated": True,
        "ticker": "X:BTCUSD",
        "one_minute_bars": len(one),
        "five_minute_bars": len(five),
        "latest_1m_timestamp": one[-1]["timestamp"],
        "latest_5m_timestamp": five[-1]["timestamp"],
        "strategy_feed": False,
        "note": "Reference crypto pair only; not Solana DEX token candles.",
    }
