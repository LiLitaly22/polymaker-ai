"""Raydium LaunchLab discovery + Jupiter quote-only sellability screening.

This module deliberately does not sign or submit transactions. It replaces the
PumpPortal market-data dependency with Raydium's LaunchLab API and Jupiter's
Swap API V2 read-only order quotes. Live execution is a separate, opt-in stage.
"""
from __future__ import annotations

import os
import threading
import time
from urllib.parse import urlencode

import requests

LAUNCHLAB_LIST_URL = "https://launch-mint-v1.raydium.io/get/list"
LAUNCHLAB_MINT_URL = "https://launch-mint-v1.raydium.io/get/by/mints"
JUPITER_ORDER_URL = "https://api.jup.ag/swap/v2/order"
SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000
DEFAULT_BUY_SOL = 0.001
DEFAULT_INTERVAL = 15
MAX_PRICE_IMPACT_PCT = 5.0
MAX_ROUNDTRIP_LOSS_PCT = 15.0
MAX_LAUNCHES_PER_CYCLE = 3
_SESSION = requests.Session()
_JUPITER_RATE_LOCK = threading.Lock()
_LAST_JUPITER_REQUEST = 0.0
_STOP = threading.Event()
_STARTED = False


class LaunchLabError(RuntimeError):
    pass


def _jupiter_headers():
    headers = {"Accept": "application/json"}
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    if key:
        headers["x-api-key"] = key
    return headers


def _unwrap(payload):
    if not isinstance(payload, dict):
        raise LaunchLabError("LaunchLab returned a non-object response")
    if payload.get("success") is False:
        raise LaunchLabError("LaunchLab API reported an unsuccessful response")
    data = payload.get("data", payload)
    if isinstance(data, dict):
        rows = data.get("rows")
        if isinstance(rows, list):
            return rows
        for key in ("list", "items", "records"):
            if isinstance(data.get(key), list):
                return data[key]
    if isinstance(data, list):
        return data
    raise LaunchLabError("LaunchLab list response did not contain a recognized row list")


def fetch_latest_launches(limit=50):
    """Fetch the LaunchLab latest-list endpoint; no guessed query parameters."""
    response = _SESSION.get(LAUNCHLAB_LIST_URL, timeout=15)
    response.raise_for_status()
    rows = _unwrap(response.json())
    valid = []
    for row in rows[:max(1, min(int(limit), 100))]:
        if not isinstance(row, dict):
            continue
        mint = row.get("mint") or row.get("mintA") or row.get("baseMint")
        if isinstance(mint, str) and 32 <= len(mint) <= 44:
            valid.append(dict(row, _mint=mint))
    return valid


def get_launch_metadata(mint):
    response = _SESSION.get(
        LAUNCHLAB_MINT_URL, params={"ids": mint}, timeout=12
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise LaunchLabError("LaunchLab mint metadata lookup failed")
    data = payload.get("data") or {}
    rows = data.get("rows") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not rows or not isinstance(rows[0], dict):
        raise LaunchLabError("LaunchLab did not return mint metadata")
    return rows[0]


def jupiter_quote(input_mint, output_mint, amount):
    """Request a quote only. Omitting taker guarantees no transaction is built."""
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(int(amount)),
        "slippageBps": "500",
    }
    global _LAST_JUPITER_REQUEST
    # Keyless Jupiter access is limited to 0.5 requests/second. Keep this
    # conservative even when a key is configured; never burst the quote API.
    with _JUPITER_RATE_LOCK:
        delay = 2.05 - (time.monotonic() - _LAST_JUPITER_REQUEST)
        if delay > 0:
            time.sleep(delay)
        response = _SESSION.get(
            JUPITER_ORDER_URL, params=params, headers=_jupiter_headers(), timeout=12
        )
        _LAST_JUPITER_REQUEST = time.monotonic()
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise LaunchLabError("Jupiter returned a non-object quote")
    if payload.get("errorCode") or payload.get("errorMessage"):
        raise LaunchLabError("Jupiter could not quote this token route")
    return payload


def screen_sellability(mint, buy_sol=DEFAULT_BUY_SOL):
    """Require a buy quote and a reverse sell quote for the quoted token amount."""
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44:
        return {"sellable": False, "reason": "invalid_mint"}
    if isinstance(buy_sol, bool) or not isinstance(buy_sol, (int, float)) or buy_sol <= 0:
        return {"sellable": False, "reason": "invalid_buy_size"}
    buy_amount = int(round(float(buy_sol) * LAMPORTS_PER_SOL))
    try:
        buy = jupiter_quote(SOL_MINT, mint, buy_amount)
        token_amount = int(buy.get("outAmount", "0"))
        if token_amount <= 0 or not buy.get("routePlan"):
            return {"sellable": False, "reason": "no_buy_route"}
        sell = jupiter_quote(mint, SOL_MINT, token_amount)
        sol_out = int(sell.get("outAmount", "0"))
        if sol_out <= 0 or not sell.get("routePlan"):
            return {"sellable": False, "reason": "no_sell_route"}
        if sell.get("priceImpact") is not None:
            impact = abs(float(sell["priceImpact"]))
        else:
            # Legacy priceImpactPct is a fractional ratio, not percentage points.
            impact = abs(float(sell.get("priceImpactPct", "0"))) * 100.0
        if impact > MAX_PRICE_IMPACT_PCT:
            return {"sellable": False, "reason": "sell_price_impact_too_high"}
        roundtrip_loss = max(0.0, (1.0 - sol_out / buy_amount) * 100.0)
        if roundtrip_loss > MAX_ROUNDTRIP_LOSS_PCT:
            return {"sellable": False, "reason": "roundtrip_loss_too_high"}
        return {
            "sellable": True,
            "reason": "two_way_quote_available",
            "buy_amount_lamports": buy_amount,
            "expected_token_amount": token_amount,
            "expected_sell_lamports": sol_out,
            "sell_price_impact_pct": impact,
            "roundtrip_loss_pct": roundtrip_loss,
            "buy_router": buy.get("router"),
            "sell_router": sell.get("router"),
        }
    except (requests.RequestException, ValueError, TypeError, KeyError, LaunchLabError):
        return {"sellable": False, "reason": "quote_unavailable"}


def scan_once():
    launches = fetch_latest_launches(limit=MAX_LAUNCHES_PER_CYCLE)
    checked = 0
    candidates = 0
    for row in launches:
        mint = row["_mint"]
        checked += 1
        result = screen_sellability(mint)
        if result["sellable"]:
            candidates += 1
            print("RAYDIUM LAUNCHLAB TWO-WAY QUOTE:",
                  "symbol=", str(row.get("symbol") or "")[:24],
                  "sell_route=available",
                  "expected_sell_lamports=", result["expected_sell_lamports"],
                  flush=True)
        else:
            print("RAYDIUM LAUNCHLAB SKIP:",
                  "mint_present=true", "reason=", result["reason"], flush=True)
    print("RAYDIUM/JUPITER SCAN:",
          "launches=", len(launches), "checked=", checked,
          "two_way_quotes=", candidates, "execution=disabled", flush=True)
    return {"launches": len(launches), "checked": checked,
            "two_way_quotes": candidates, "execution_enabled": False}


def _run():
    interval = int(os.environ.get("RAYDIUM_SCAN_INTERVAL_SECONDS", DEFAULT_INTERVAL))
    interval = max(10, min(interval, 300))
    while not _STOP.is_set():
        started = time.monotonic()
        try:
            scan_once()
        except Exception as error:
            print("RAYDIUM/JUPITER SCAN ERROR:", type(error).__name__, flush=True)
        _STOP.wait(max(1, interval - (time.monotonic() - started)))


def start_monitor():
    global _STARTED
    if _STARTED:
        return None
    _STARTED = True
    thread = threading.Thread(target=_run, name="raydium-jupiter-monitor", daemon=True)
    thread.start()
    return thread


def stop_monitor():
    _STOP.set()
