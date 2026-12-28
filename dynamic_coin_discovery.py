"""Read-only discovery of liquid Solana tokens using DexScreener public data.

Market-cap filtering uses DexScreener's marketCap field only (never FDV).
Discovered tokens are paper candidates only; live execution remains allowlisted.
"""
from __future__ import annotations

import requests

PROFILE_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
TOKENS_URL = "https://api.dexscreener.com/latest/dex/tokens/"
MIN_MARKET_CAP_USD = 500_000
MIN_LIQUIDITY_USD = 100_000
MIN_HOURLY_VOLUME_USD = 25_000
MAX_CANDIDATES = 30
TIMEOUT = 12


def discover_candidates():
    response = requests.get(PROFILE_URL, timeout=TIMEOUT)
    response.raise_for_status()
    profiles = response.json()
    mints = []
    seen = set()
    for item in profiles if isinstance(profiles, list) else []:
        mint = item.get("tokenAddress")
        if item.get("chainId") == "solana" and isinstance(mint, str) and mint not in seen:
            seen.add(mint)
            mints.append(mint)
        if len(mints) >= MAX_CANDIDATES:
            break
    if not mints:
        return []

    response = requests.get(TOKENS_URL + ",".join(mints), timeout=TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    pairs = payload.get("pairs") if isinstance(payload, dict) else []
    best = {}
    for pair in pairs or []:
        if pair.get("chainId") != "solana":
            continue
        base = pair.get("baseToken") or {}
        mint = base.get("address")
        if mint not in seen:
            continue
        market_cap = pair.get("marketCap")
        liquidity = (pair.get("liquidity") or {}).get("usd") or 0
        volume_1h = (pair.get("volume") or {}).get("h1") or 0
        try:
            market_cap, liquidity, volume_1h = float(market_cap), float(liquidity), float(volume_1h)
        except (TypeError, ValueError):
            continue
        if market_cap < MIN_MARKET_CAP_USD or liquidity < MIN_LIQUIDITY_USD or volume_1h < MIN_HOURLY_VOLUME_USD:
            continue
        if mint not in best or liquidity > best[mint]["liquidity_usd"]:
            best[mint] = {
                "symbol": str(base.get("symbol") or mint[:8])[:16],
                "mint": mint,
                "market_cap_usd": market_cap,
                "liquidity_usd": liquidity,
                "volume_1h_usd": volume_1h,
                "source": "dexscreener",
            }
    return sorted(best.values(), key=lambda x: (x["volume_1h_usd"], x["liquidity_usd"]), reverse=True)
