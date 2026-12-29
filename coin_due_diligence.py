"""Fail-closed due diligence for the curated established Solana watchlist.

Market data is sourced from DexScreener and token risk data from RugCheck.
Missing/stale/ambiguous security fields reject the candidate; this module never
submits transactions.
"""
from __future__ import annotations

import time
import requests

DEX_TOKEN_URL = "https://api.dexscreener.com/token-pairs/v1/solana/{mint}"
RUGCHECK_REPORT_URL = "https://api.rugcheck.xyz/v1/tokens/{mint}/report"

MIN_TOKEN_AGE_DAYS = 90
MIN_LIQUIDITY_USD = 1_000_000
MIN_VOLUME_24H_USD = 1_000_000
MAX_RUGCHECK_SCORE = 30
MAX_TOP10_SHARE_PCT = 45.0
MIN_LP_LOCKED_PCT = 50.0
CACHE_SECONDS = 300

_SESSION = requests.Session()
_CACHE = {}


class DueDiligenceError(RuntimeError):
    pass


def _get_json(url):
    response = _SESSION.get(url, headers={"Accept": "application/json"}, timeout=12)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, (dict, list)):
        raise DueDiligenceError("Invalid due-diligence response")
    return payload


def _number(value, default=None):
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _top10_share(report):
    holders = report.get("topHolders")
    if not isinstance(holders, list) or len(holders) < 10:
        return None
    shares = []
    for holder in holders[:10]:
        if not isinstance(holder, dict):
            return None
        share = _number(holder.get("pct", holder.get("share")))
        if share is None:
            return None
        # RugCheck share is normally a fraction; pct is a percentage.
        if "pct" not in holder and share <= 1:
            share *= 100
        shares.append(share)
    return sum(shares)


def assess_candidate(coin, now_ms=None):
    """Return a scored approval or a fail-closed rejection with evidence."""
    mint = coin.get("mint")
    if not isinstance(mint, str) or not mint:
        return {"approved": False, "reason": "missing_mint"}
    now = int(now_ms if now_ms is not None else time.time() * 1000)
    cached = _CACHE.get(mint)
    if cached and time.time() - cached[0] < CACHE_SECONDS:
        return dict(cached[1])

    try:
        pairs = _get_json(DEX_TOKEN_URL.format(mint=mint))
        if not isinstance(pairs, list):
            raise DueDiligenceError("DexScreener pair list missing")
        matches = [p for p in pairs if isinstance(p, dict)
                   and p.get("chainId") == "solana"
                   and (p.get("baseToken") or {}).get("address") == mint]
        if not matches:
            raise DueDiligenceError("No verified Solana market pair")
        pair = max(matches, key=lambda p: _number((p.get("liquidity") or {}).get("usd"), 0))
        created = _number(pair.get("pairCreatedAt"))
        liquidity = _number((pair.get("liquidity") or {}).get("usd"))
        volume = _number((pair.get("volume") or {}).get("h24"))
        tx1h = pair.get("txns", {}).get("h1", {})
        buys = _number(tx1h.get("buys"))
        sells = _number(tx1h.get("sells"))
        change = pair.get("priceChange", {})
        change5m = _number(change.get("m5"))
        change1h = _number(change.get("h1"))
        if None in (created, liquidity, volume, buys, sells, change5m, change1h):
            raise DueDiligenceError("Market data incomplete")
        age_days = max(0, (now - created) / 86_400_000)
        if age_days < MIN_TOKEN_AGE_DAYS:
            raise DueDiligenceError("Token is not established (age below 90 days)")
        if liquidity < MIN_LIQUIDITY_USD or volume < MIN_VOLUME_24H_USD:
            raise DueDiligenceError("Liquidity or 24h volume below minimum")
        if buys < 10 or buys <= sells:
            raise DueDiligenceError("One-hour buy pressure is not positive")
        if change5m <= 0 or change1h <= 0:
            raise DueDiligenceError("Short-term momentum is not positive")

        report = _get_json(RUGCHECK_REPORT_URL.format(mint=mint))
        if not isinstance(report, dict) or report.get("mint") != mint:
            raise DueDiligenceError("RugCheck report missing or mint mismatch")
        total_holders = _number(report.get("totalHolders"))
        if total_holders is None or total_holders < 1000:
            raise DueDiligenceError("Holder count missing or below 1,000")
        normalized = _number(report.get("score_normalised"))
        if normalized is None or normalized > MAX_RUGCHECK_SCORE:
            raise DueDiligenceError("RugCheck risk score missing or above limit")
        token_info = report.get("token")
        if not isinstance(token_info, dict):
            raise DueDiligenceError("RugCheck mint authority data missing")
        if token_info.get("mintAuthority") is not None or token_info.get("freezeAuthority") is not None:
            raise DueDiligenceError("Mint or freeze authority remains enabled")
        insider_count = _number(report.get("graphInsidersDetected"))
        if insider_count is None:
            raise DueDiligenceError("RugCheck insider-network data missing")
        if insider_count > 0:
            raise DueDiligenceError("RugCheck detected insider network")
        top10 = _top10_share(report)
        if top10 is None or top10 > MAX_TOP10_SHARE_PCT:
            raise DueDiligenceError("Top-holder concentration missing or above 45%")
        markets = report.get("markets")
        lp_values = [_number(((market.get("lp") or {}).get("lpLockedPct")))
                     for market in markets if isinstance(market, dict)
                     and isinstance(market.get("lp"), dict)] if isinstance(markets, list) else []
        lp_values = [value for value in lp_values if value is not None]
        lp_locked = max(lp_values) if lp_values else None
        if lp_locked is None or lp_locked < MIN_LP_LOCKED_PCT:
            raise DueDiligenceError("LP lock data missing or below 50%")
        risks = report.get("risks")
        if not isinstance(risks, list):
            raise DueDiligenceError("RugCheck risk list missing")
        if any(isinstance(r, dict) and str(r.get("level", "")).lower() in {"danger", "critical"}
               for r in risks):
            raise DueDiligenceError("RugCheck reports a critical risk")

        # Simple transparent score; hard gates above must all pass.
        score = min(100.0, 30 + min(liquidity / 1_000_000, 5) * 5
                    + min(volume / 1_000_000, 5) * 4
                    + min(max(change5m, 0), 3) * 4
                    + min(max(change1h, 0), 10) * 1.5
                    + min(max(buys / max(sells, 1), 1), 2) * 5
                    - normalized * 0.5 - max(top10 - 25, 0) * 0.3)
        result = {
            "approved": True, "score": round(score, 2), "age_days": round(age_days, 1),
            "liquidity_usd": liquidity, "volume_24h_usd": volume,
            "buys_1h": int(buys), "sells_1h": int(sells),
            "price_change_5m_pct": change5m, "price_change_1h_pct": change1h,
            "rugcheck_score": normalized, "total_holders": int(total_holders),
            "top10_share_pct": round(top10, 2),
            "lp_locked_pct": lp_locked, "pair_address": pair.get("pairAddress"),
        }
    except (requests.RequestException, ValueError, TypeError, KeyError, DueDiligenceError) as exc:
        result = {"approved": False, "reason": str(exc)[:180]}
    _CACHE[mint] = (time.time(), result)
    return dict(result)
