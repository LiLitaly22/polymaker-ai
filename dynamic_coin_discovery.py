"""Broad, read-only discovery of established Solana tokens with active markets.

Discovery is deliberately separate from trade authorization. A returned token is
only a candidate: the strategy must still obtain real 1m/5m candles, pass its
route/impact checks, and satisfy its execution safeguards. Live execution remains
restricted to the separately reviewed live allowlist.
"""
from __future__ import annotations

import time
from typing import Any

import requests

PROFILE_URL = "https://api.dexscreener.com/token-profiles/latest/v1"
BOOST_LATEST_URL = "https://api.dexscreener.com/token-boosts/latest/v1"
BOOST_TOP_URL = "https://api.dexscreener.com/token-boosts/top/v1"
GECKO_TOP_URL = "https://api.geckoterminal.com/api/v2/networks/solana/pools"
GECKO_TRENDING_URL = "https://api.geckoterminal.com/api/v2/networks/solana/trending_pools"
CACHE_TTL_SECONDS = 120
_CACHE_AT = 0.0
_CACHE: list[dict[str, Any]] = []
_GECKO_POOL_BY_MINT: dict[str, str] = {}
TOKENS_URL = "https://api.dexscreener.com/tokens/v1/solana/"
MIN_MARKET_CAP_USD = 500_000
MIN_LIQUIDITY_USD = 100_000
MIN_HOURLY_VOLUME_USD = 25_000
MIN_POOL_AGE_SECONDS = 30 * 24 * 60 * 60
MAX_CANDIDATES = 200
MAX_MINTS_PER_REQUEST = 30
TIMEOUT = 12
_SESSION = requests.Session()


def _fetch_mints(url: str) -> list[str]:
    response = _SESSION.get(url, timeout=TIMEOUT)
    response.raise_for_status()
    payload = response.json()
    found: list[str] = []
    seen: set[str] = set()
    for item in payload if isinstance(payload, list) else []:
        if not isinstance(item, dict) or item.get("chainId") != "solana":
            continue
        mint = item.get("tokenAddress")
        if isinstance(mint, str) and mint and mint not in seen:
            seen.add(mint)
            found.append(mint)
    return found


def _chunks(items: list[str], size: int):
    for offset in range(0, len(items), size):
        yield items[offset:offset + size]


def _number(value: Any) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number >= 0 else None


def _fetch_gecko_mints() -> list[str]:
    """Collect token mints from volume-ranked and 5m-trending Solana pools."""
    found: list[str] = []
    seen: set[str] = set()
    _GECKO_POOL_BY_MINT.clear()
    for url, params in (
        (GECKO_TOP_URL, {"sort": "h24_volume_usd_desc"}),
        (GECKO_TRENDING_URL, {"duration": "5m"}),
    ):
        for page in range(1, 3):
            response = _SESSION.get(url, params={**params, "page": page}, timeout=TIMEOUT,
                                    headers={"Accept": "application/json"})
            response.raise_for_status()
            payload = response.json()
            rows = (payload.get("data") or []) if isinstance(payload, dict) else []
            if not rows:
                break
            for row in rows:
                attrs = row.get("attributes") or {}
                relationships = row.get("relationships") or {}
                base_rel = ((relationships.get("base_token") or {}).get("data") or {})
                mint = attrs.get("base_token_address") or str(base_rel.get("id") or "").removeprefix("solana_")
                if isinstance(mint, str) and mint:
                    pool_id = str(row.get("id") or "").removeprefix("solana_")
                    if pool_id:
                        _GECKO_POOL_BY_MINT.setdefault(mint, pool_id)
                    if mint not in seen:
                        seen.add(mint)
                        found.append(mint)
    return found


def discover_candidates(now: float | None = None) -> list[dict[str, Any]]:
    """Return up to 200 established, liquid Solana tokens ranked by movement and volume.

    Candidate sources are merged by mint (not symbol), then independently
    verified against Solana DEX pair data. A pool must be at least 30 days old,
    have reported market cap >= $500k, liquidity >= $100k, and 1h volume >=
    $25k. FDV is never substituted for market cap. Any unavailable source is
    skipped; if every source fails, the function raises rather than returning
    an apparently empty/healthy market.
    """
    global _CACHE_AT, _CACHE
    now = time.time() if now is None else float(now)
    if _CACHE_AT and now - _CACHE_AT < CACHE_TTL_SECONDS:
        return list(_CACHE)
    source_errors: list[Exception] = []
    mints: list[str] = []
    seen: set[str] = set()
    for url in (PROFILE_URL, BOOST_LATEST_URL, BOOST_TOP_URL):
        try:
            for mint in _fetch_mints(url):
                if mint not in seen:
                    seen.add(mint)
                    mints.append(mint)
        except (requests.RequestException, ValueError) as exc:
            source_errors.append(exc)

    try:
        for mint in _fetch_gecko_mints():
            if mint not in seen:
                seen.add(mint)
                mints.append(mint)
    except (requests.RequestException, ValueError, TypeError) as exc:
        source_errors.append(exc)

    if not mints:
        if source_errors:
            raise requests.RequestException("All Solana discovery sources failed")
        _CACHE = []
        _CACHE_AT = now
        return []

    best: dict[str, dict[str, Any]] = {}
    for batch in _chunks(mints, MAX_MINTS_PER_REQUEST):
        try:
            response = _SESSION.get(TOKENS_URL + ",".join(batch), timeout=TIMEOUT)
            response.raise_for_status()
            payload = response.json()
        except (requests.RequestException, ValueError) as exc:
            source_errors.append(exc)
            continue
        pairs = payload.get("pairs") if isinstance(payload, dict) else payload
        for pair in pairs or []:
            if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                continue
            base = pair.get("baseToken") or {}
            mint = base.get("address")
            if mint not in seen:
                continue
            market_cap = _number(pair.get("marketCap"))
            liquidity = _number((pair.get("liquidity") or {}).get("usd"))
            volume_1h = _number((pair.get("volume") or {}).get("h1"))
            created_ms = _number(pair.get("pairCreatedAt"))
            if None in (market_cap, liquidity, volume_1h, created_ms):
                continue
            pool_age = now - created_ms / 1000.0
            if (pool_age < MIN_POOL_AGE_SECONDS
                    or market_cap < MIN_MARKET_CAP_USD
                    or liquidity < MIN_LIQUIDITY_USD
                    or volume_1h < MIN_HOURLY_VOLUME_USD):
                continue
            candidate = {
                "symbol": str(base.get("symbol") or mint[:8])[:16],
                "name": str(base.get("name") or "")[:80],
                "mint": mint,
                "market_cap_usd": market_cap,
                "liquidity_usd": liquidity,
                "volume_1h_usd": volume_1h,
                "price_change_5m_pct": _number((pair.get("priceChange") or {}).get("m5")) or 0.0,
                "price_change_1h_pct": _number((pair.get("priceChange") or {}).get("h1")) or 0.0,
                "pool_age_days": round(pool_age / 86400.0, 1),
                "pair_address": _GECKO_POOL_BY_MINT.get(mint) or pair.get("pairAddress"),
                "dex_id": pair.get("dexId"),
                "source": "dexscreener",
            }
            previous = best.get(mint)
            if previous is None or liquidity > previous["liquidity_usd"]:
                best[mint] = candidate

    if not best and source_errors:
        raise requests.RequestException("Solana pair verification failed")
    ranked = sorted(
        best.values(),
        key=lambda item: (
            abs(item["price_change_5m_pct"]) * 0.65
            + abs(item["price_change_1h_pct"]) * 0.35,
            item["volume_1h_usd"], item["liquidity_usd"],
        ),
        reverse=True,
    )[:MAX_CANDIDATES]
    _CACHE = ranked
    _CACHE_AT = now
    return list(ranked)
