"""Read-only Polymarket US BTC market discovery and quote snapshots.

This deliberately does not create paper fills: the public BBO is a market-level
quote and is not enough to infer two executable Combo legs or RFQ pricing.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
import time

from polymarket_us_market_data import PolymarketUSMarketData


class MarketScanError(RuntimeError):
    """Raised when the public market response cannot be safely interpreted."""


MARKET_LIST_CACHE_TTL_SECONDS = 30
_MARKET_LIST_CACHE: dict[int, tuple[float, list[dict], int]] = {}
_SEARCH_CACHE: tuple[float, list[dict], dict] | None = None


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
    diagnostics: dict | None = None,
) -> list[dict]:
    """Find active, tradable binary BTC markets ending within the next window.

    Page through the public market list so a busy first page cannot hide BTC
    windows. Optional diagnostics explain exactly where candidates were filtered.
    """
    if isinstance(window_minutes, bool) or not isinstance(window_minutes, int) or window_minutes <= 0:
        raise ValueError("window_minutes must be a positive integer")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 500:
        raise ValueError("limit must be between 1 and 500")
    client = client or PolymarketUSMarketData()
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        raise ValueError("now must be timezone-aware")
    now = now.astimezone(timezone.utc)
    cutoff = now + timedelta(minutes=window_minutes)

    cached = _MARKET_LIST_CACHE.get(limit) if isinstance(client, PolymarketUSMarketData) else None
    if (cached is not None
            and time.monotonic() - cached[0] < MARKET_LIST_CACHE_TTL_SECONDS):
        markets = list(cached[1])
        pages_fetched = cached[2]
    else:
        markets = []
        seen_market_ids = set()
        pages_fetched = 0
        for page in range(10):
            filters = {
                "limit": limit, "active": True, "closed": False, "archived": False,
            }
            if page:
                filters["offset"] = page * limit
            response = client.list_markets(**filters)
            rows = response.get("markets")
            if not isinstance(rows, list):
                raise MarketScanError("Market list response is missing a markets array")
            pages_fetched += 1
            new_rows = []
            for row in rows:
                if not isinstance(row, dict):
                    continue
                identity = str(row.get("id") or row.get("slug") or "")
                if identity and identity in seen_market_ids:
                    continue
                if identity:
                    seen_market_ids.add(identity)
                new_rows.append(row)
            markets.extend(new_rows)
            if len(rows) < limit or not new_rows:
                break
        if isinstance(client, PolymarketUSMarketData):
            _MARKET_LIST_CACHE[limit] = (time.monotonic(), list(markets), pages_fetched)

    search_diagnostics = {
        "search_events_returned": 0,
        "search_markets_returned": 0,
        "search_sample_event_keys": [],
        "search_error": None,
    }
    search_markets = []
    search_method = getattr(client, "search", None)
    if callable(search_method):
        global _SEARCH_CACHE
        cached_search = _SEARCH_CACHE if isinstance(client, PolymarketUSMarketData) else None
        if (cached_search is not None
                and time.monotonic() - cached_search[0] < MARKET_LIST_CACHE_TTL_SECONDS):
            search_markets = list(cached_search[1])
            search_diagnostics.update(cached_search[2])
        else:
            try:
                search_response = search_method("Bitcoin", limit=100)
                events = search_response.get("events") if isinstance(search_response, dict) else None
                if not isinstance(events, list):
                    events = []
                search_diagnostics["search_events_returned"] = len(events)
                if events and isinstance(events[0], dict):
                    search_diagnostics["search_sample_event_keys"] = sorted(events[0].keys())
                direct = search_response.get("markets") if isinstance(search_response, dict) else None
                if isinstance(direct, list):
                    search_markets.extend(item for item in direct if isinstance(item, dict))
                for event in events:
                    if not isinstance(event, dict):
                        continue
                    nested = event.get("markets")
                    if isinstance(nested, list):
                        search_markets.extend(item for item in nested if isinstance(item, dict))
                    single = event.get("market")
                    if isinstance(single, dict):
                        search_markets.append(single)
                    if isinstance(event.get("marketSides"), list):
                        search_markets.append(event)
                search_diagnostics["search_markets_returned"] = len(search_markets)
            except Exception as error:
                search_diagnostics["search_error"] = type(error).__name__
            if isinstance(client, PolymarketUSMarketData):
                _SEARCH_CACHE = (
                    time.monotonic(), list(search_markets), dict(search_diagnostics)
                )
    if search_markets:
        known = {
            str(item.get("id") or item.get("slug") or "")
            for item in markets if isinstance(item, dict)
        }
        for item in search_markets:
            identity = str(item.get("id") or item.get("slug") or "")
            if not identity or identity not in known:
                markets.append(item)
                if identity:
                    known.add(identity)

    found = []
    btc_asset_count = 0
    btc_window_count = 0
    btc_candidate_samples = []
    next_btc_updown = None
    for market in markets:
        if not isinstance(market, dict):
            continue
        terms = market.get("assetPriceTerms")
        asset = terms.get("asset") if isinstance(terms, dict) else None
        symbol = asset.get("symbol") if isinstance(asset, dict) else None
        question_text = str(market.get("question") or market.get("title") or "")
        identity_text = str(market.get("slug") or "")
        is_btc = (
            str(symbol or "").lower() in ("btc", "bitcoin")
            or "bitcoin" in question_text.lower()
            or "bitcoin" in identity_text.lower()
            or "btc" in identity_text.lower()
        )
        if not is_btc:
            continue
        btc_asset_count += 1
        if len(btc_candidate_samples) < 3:
            btc_candidate_samples.append(market)
        end_value = (
            terms.get("windowEnd") if isinstance(terms, dict) else None
        ) or market.get("endDate")
        end_time = _parse_time(end_value)
        market_type = terms.get("marketType") if isinstance(terms, dict) else None
        if (end_time is not None and end_time > now
                and market_type == "ASSET_PRICE_MARKET_TYPE_UP_DOWN"):
            if next_btc_updown is None or end_time < next_btc_updown[0]:
                next_btc_updown = (end_time, market)
        if end_time is None or not now < end_time <= cutoff:
            continue
        btc_window_count += 1
        slug = market.get("slug")
        sides = market.get("marketSides")
        if not isinstance(slug, str) or not slug.strip() or not isinstance(sides, list) or len(sides) != 2:
            continue
        if any(not isinstance(side, dict) or side.get("tradable") is not True
               or not isinstance(side.get("long"), bool)
               for side in sides):
            continue
        if {side["long"] for side in sides} != {True, False}:
            continue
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
    if diagnostics is not None:
        diagnostics.update({
            "pages_fetched": pages_fetched,
            "markets_returned": len(markets),
            "btc_asset_markets": btc_asset_count,
            "btc_markets_in_window": btc_window_count,
            "tradable_binary_btc_markets": len(found),
            "sample_market_keys": sorted(markets[0].keys()) if markets else [],
            "sample_question": str(markets[0].get("question") or markets[0].get("title") or "")[:120] if markets else "",
            "sample_asset_price_terms": (
                markets[0].get("assetPriceTerms")
                if isinstance(markets[0].get("assetPriceTerms"), dict) else None
            ) if markets else None,
            **search_diagnostics,
            "btc_candidate_samples": [
                {
                    "question": str(item.get("question") or item.get("title") or "")[:120],
                    "slug": str(item.get("slug") or "")[:120],
                    "asset_price_terms": item.get("assetPriceTerms"),
                    "end_date": item.get("endDate"),
                }
                for item in btc_candidate_samples
            ],
            "next_btc_updown_window": (
                {
                    "slug": next_btc_updown[1].get("slug"),
                    "question": next_btc_updown[1].get("question") or next_btc_updown[1].get("title"),
                    "window_end": next_btc_updown[0].isoformat(),
                    "minutes_until_end": round(
                        (next_btc_updown[0] - now).total_seconds() / 60, 2
                    ),
                }
                if next_btc_updown is not None else None
            ),
        })
    return found


def fetch_btc_market_snapshots(
    client: PolymarketUSMarketData | None = None,
    now: datetime | None = None,
    window_minutes: int = 20,
    limit: int = 500,
    diagnostics: dict | None = None,
) -> list[dict]:
    """Attach verified BBO fields to each qualifying BTC market, read-only."""
    client = client or PolymarketUSMarketData()
    markets = discover_btc_markets(
        client, now, window_minutes, limit, diagnostics=diagnostics
    )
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
