"""Read-only Raydium LaunchLab bonding-curve quotes via the pinned official SDK."""
from __future__ import annotations

import json
import os
import subprocess
import threading
import time
from pathlib import Path


class LaunchLabQuoteError(RuntimeError):
    pass


_CACHE = {}
_LOCK = threading.Lock()
_LAST_CALL = 0.0
_COOLDOWN_UNTIL = 0.0
_FAILURES = 0
_CACHE_TTL_SECONDS = 12.0
_STALE_TTL_SECONDS = 45.0
_MIN_CALL_INTERVAL_SECONDS = 10.0


def quote_roundtrip(mint, pool_id, buy_amount_lamports, sell_amount_raw=None, allow_stale=False, sol_price_usd=None):
    global _LAST_CALL, _COOLDOWN_UNTIL, _FAILURES
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44:
        raise LaunchLabQuoteError("Invalid LaunchLab mint")
    if not isinstance(pool_id, str) or not 32 <= len(pool_id) <= 44:
        raise LaunchLabQuoteError("Invalid LaunchLab pool id")
    try:
        buy_amount = int(buy_amount_lamports)
        sell_amount = int(sell_amount_raw) if sell_amount_raw is not None else 0
    except (TypeError, ValueError):
        raise LaunchLabQuoteError("Invalid LaunchLab quote amount")
    if buy_amount <= 0 or sell_amount < 0:
        raise LaunchLabQuoteError("LaunchLab quote amounts must be positive")
    try:
        sol_price_key = round(float(sol_price_usd), 6) if sol_price_usd is not None else None
    except (TypeError, ValueError):
        raise LaunchLabQuoteError("Invalid SOL/USD price for LaunchLab quote")
    if sol_price_key is not None and sol_price_key <= 0:
        raise LaunchLabQuoteError("Invalid SOL/USD price for LaunchLab quote")
    payload = {
        "mint": mint,
        "poolId": pool_id,
        "buyAmountLamports": str(buy_amount),
        "sellAmountRaw": str(sell_amount) if sell_amount else None,
        "solPriceUsd": str(sol_price_key) if sol_price_key is not None else None,
    }
    cache_key = (mint, pool_id, buy_amount, sell_amount, sol_price_key)
    now = time.monotonic()
    with _LOCK:
        cached = _CACHE.get(cache_key)
        cache_age = now - cached[0] if cached else float("inf")
        if cached and cache_age <= _CACHE_TTL_SECONDS:
            return cached[1]
        if now < _COOLDOWN_UNTIL:
            if allow_stale and cached and cache_age <= _STALE_TTL_SECONDS:
                return cached[1]
            raise LaunchLabQuoteError("LaunchLab RPC cooldown active after provider rate limit")
        if now - _LAST_CALL < _MIN_CALL_INTERVAL_SECONDS:
            if allow_stale and cached and cache_age <= _STALE_TTL_SECONDS:
                return cached[1]
            raise LaunchLabQuoteError("LaunchLab quote request throttled locally")
        _LAST_CALL = now
    helper = Path(__file__).with_name("raydium_launchlab_quote.mjs")
    command = [os.environ.get("NODE_BINARY", "node"), str(helper)]
    primary_env = os.environ.copy()
    try:
        result = subprocess.run(
            command, input=json.dumps(payload), capture_output=True,
            text=True, timeout=30, check=False, env=primary_env,
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise LaunchLabQuoteError("LaunchLab SDK quote helper unavailable") from error
    try:
        response = json.loads(result.stdout)
    except (TypeError, ValueError) as error:
        raise LaunchLabQuoteError("LaunchLab SDK returned an unreadable response") from error
    primary_reason = ""
    if isinstance(response, dict):
        primary_reason = str(response.get("error", ""))
    if result.returncode != 0 and (
            "429" in primary_reason or "-32029" in primary_reason
            or "rate limit" in primary_reason.lower()):
        fallback_rpc = (
            os.environ.get("SOLANA_RPC_FALLBACK_URL", "").strip()
            or "https://api.mainnet-beta.solana.com"
        )
        primary_rpc = primary_env.get("SOLANA_RPC_URL", "").strip()
        if fallback_rpc and fallback_rpc != primary_rpc:
            fallback_env = primary_env.copy()
            fallback_env["SOLANA_RPC_URL"] = fallback_rpc
            try:
                fallback_result = subprocess.run(
                    command, input=json.dumps(payload), capture_output=True,
                    text=True, timeout=30, check=False, env=fallback_env,
                )
                fallback_response = json.loads(fallback_result.stdout)
                if fallback_result.returncode == 0 and isinstance(fallback_response, dict) and fallback_response.get("ok") is True:
                    response = fallback_response
                    response["rpcFallbackUsed"] = True
                    result = fallback_result
                else:
                    response = fallback_response
                    result = fallback_result
            except (OSError, subprocess.TimeoutExpired, TypeError, ValueError):
                pass
    if result.returncode != 0 or not isinstance(response, dict) or response.get("ok") is not True:
        reason = response.get("error", "LaunchLab quote failed") if isinstance(response, dict) else "LaunchLab quote failed"
        reason = str(reason)[:240]
        with _LOCK:
            if "429" in reason or "-32029" in reason or "rate limit" in reason.lower():
                _FAILURES += 1
                cooldown = min(300.0, 15.0 * (2 ** min(_FAILURES - 1, 4)))
                _COOLDOWN_UNTIL = max(_COOLDOWN_UNTIL, time.monotonic() + cooldown)
                cached = _CACHE.get(cache_key)
                if allow_stale and cached and time.monotonic() - cached[0] <= _STALE_TTL_SECONDS:
                    return cached[1]
        raise LaunchLabQuoteError(reason)
    with _LOCK:
        _CACHE[cache_key] = (time.monotonic(), response)
        _FAILURES = 0
        _COOLDOWN_UNTIL = 0.0
    return response
