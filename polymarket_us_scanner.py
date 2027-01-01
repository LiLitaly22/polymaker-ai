"""Read-only Polymarket US BTC market discovery and quote snapshots.

This deliberately does not create paper fills: the public BBO is a market-level
quote and is not enough to infer two executable Combo legs or RFQ pricing.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any

from polymarket_us_market_data import PolymarketUSMarketData


class MarketScanError(RuntimeError):
    """Raised when the public market response cannot be safely interpreted."""


def _parse_time(value: Any) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    return parsed.astimezone(timezone.utc)


def _price(value: Any) -> str | None:
    if not isinstance(value, dict) or value.get("currency") not in ("USD", "USDC"):
        return None
    raw = value.get("value")
    if isinstance(raw, bool) or raw is None:
        return None
    try:
        number = Decimal(str(raw))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not number.is_finite() or number < 0 or number > 1:
        return None
    return str(number)


def discover_btc_markets(
    client: PolymarketUSMarketData | None = None,
    now: datetime | None = None,
    window_minutes: int = 20,
    limit: int = 500,
    max_pages: int = 10,
) -> list[dict]:
    """Find active, tradable binary BTC markets ending within the next window.

    The Retail API supports offset pagination. Scan a bounded number of pages
    so markets earlier in the catalogue cannot hide BTC markets farther down.
    """
    if isinstance(window_minutes, bool) or not isinstance(window_minutes, int) or window_minutes <= 0:
        raise ValueError("window_minutes must be a positive integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    if isinstance(max_pages, bool) or not isinstance(max_pages, int) or not 1 <= max_pages <= 20:
        raise ValueError("max_pages must be between 1 and 20")
    client = client or PolymarketUSMarketData()
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    cutoff = now + timedelta(minutes=window_minutes)

    found = []
    seen_slugs = set()
    for page in range(max_pages):
        filters = {"limit": limit, "active": True, "closed": False, "archived": False}
        if page:
            filters["offset"] = page * limit
        response = client.list_markets(**filters)
        markets = response.get("markets")
        if not isinstance(markets, list):
            raise MarketScanError("Market list response is missing a markets array")

        for market in markets:
            if not isinstance(market, dict):
                continue
            terms = market.get("assetPriceTerms")
            asset = terms.get("asset") if isinstance(terms, dict) else None
            symbol = asset.get("symbol") if isinstance(asset, dict) else None
            if str(symbol or "").lower() not in ("btc", "bitcoin"):
                continue
            end_time = _parse_time(terms.get("windowEnd"))
            if end_time is None or not now < end_time <= cutoff:
                continue
            slug = market.get("slug")
            sides = market.get("marketSides")
            if not isinstance(slug, str) or not slug.strip() or not isinstance(sides, list) or len(sides) != 2:
                continue
            if slug in seen_slugs:
                continue
            if any(not isinstance(side, dict) or side.get("tradable") is not True
                   or not isinstance(side.get("long"), bool)
                   for side in sides):
                continue
            if {side["long"] for side in sides} != {True, False}:
                continue
            seen_slugs.add(slug)
            found.append({
                "id": str(market.get("id", "")),
                "slug": slug,
                "question": str(market.get("question") or market.get("title") or ""),
                "window_end": end_time.isoformat(),
                "asset": "BTC",
                "market_sides": [
                    {
                        "identifier": str(side.get("identifier") or ""),
                        "description": str(side.get("description") or ""),
                        "long": side["long"],
                    }
                    for side in sides
                ],
            })
        if len(markets) < limit:
            break
    return found


def fetch_btc_market_snapshots(
    client: PolymarketUSMarketData | None = None,
    now: datetime | None = None,
    window_minutes: int = 20,
    limit: int = 500,
    max_pages: int = 10,
) -> list[dict]:
    """Attach verified BBO fields to each qualifying BTC market, read-only."""
    client = client or PolymarketUSMarketData()
    markets = discover_btc_markets(client, now, window_minutes, limit, max_pages)
    snapshots = []
    for market in markets:
        response = client.get_bbo(market["slug"])
        data = response.get("marketData") if isinstance(response, dict) else None
        if not isinstance(data, dict) or data.get("marketSlug") != market["slug"]:
            continue
        if data.get("state") != "MARKET_STATE_OPEN":
            continue
        snapshots.append({
            **market,
            "state": data.get("state"),
            "best_bid_usd": _price(data.get("bestBid")),
            "best_ask_usd": _price(data.get("bestAsk")),
            "bid_depth": data.get("bidDepth") if isinstance(data.get("bidDepth"), (int, float)) and not isinstance(data.get("bidDepth"), bool) else None,
            "ask_depth": data.get("askDepth") if isinstance(data.get("askDepth"), (int, float)) and not isinstance(data.get("askDepth"), bool) else None,
            "long_quote_usd": _price(data.get("longQuote")),
            "short_quote_usd": _price(data.get("shortQuote")),
            "last_trade_usd": _price(data.get("lastTradePx")),
            "quote_timestamp": (
                data.get("lastPriceSample", {}).get("ts")
                if isinstance(data.get("lastPriceSample"), dict) else None
            ),
            "paper_trade_eligible": False,
            "eligibility_note": "Market-level BBO is observational; it is not a verified two-leg Combo ask/fill quote.",
        })
    return snapshots
