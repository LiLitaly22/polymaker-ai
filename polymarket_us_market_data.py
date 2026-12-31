"""Read-only live Polymarket US public market-data client.

This module uses the documented public gateway. It never authenticates,
creates RFQs, accepts quotes, or submits/cancels orders.
"""
from __future__ import annotations

from typing import Any
from urllib.parse import quote

import requests

PUBLIC_GATEWAY = "https://gateway.polymarket.us"


class PublicMarketDataError(RuntimeError):
    """Raised when public market data is unavailable or malformed."""


class PolymarketUSMarketData:
    def __init__(self, session=None, timeout: float = 10.0):
        self.session = session or requests.Session()
        self.timeout = timeout

    def _get(self, path: str, params: dict | None = None) -> dict:
        if not path.startswith("/v1/") or "?" in path or "#" in path:
            raise PublicMarketDataError("Only fixed public market-data paths are allowed")
        try:
            response = self.session.get(
                PUBLIC_GATEWAY + path, params=params, timeout=self.timeout,
                headers={"Accept": "application/json"},
            )
        except requests.RequestException as exc:
            raise PublicMarketDataError("Polymarket US public market-data request failed") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise PublicMarketDataError(
                f"Polymarket US public gateway returned non-JSON HTTP {response.status_code}"
            ) from exc
        if not response.ok:
            raise PublicMarketDataError(
                f"Polymarket US public gateway HTTP {response.status_code}"
            )
        if not isinstance(body, dict):
            raise PublicMarketDataError("Unexpected public market-data response shape")
        return body

    def list_markets(self, **filters) -> dict:
        """List markets from the public gateway; caller controls pagination/filters."""
        allowed = {
            "limit", "offset", "orderBy", "orderDirection", "id", "slug",
            "active", "closed", "archived", "categories", "volumeNumMin", "volumeNumMax",
            "startDateMin", "startDateMax", "endDateMin", "endDateMax",
            "relatedTags",
        }
        if set(filters) - allowed:
            raise PublicMarketDataError("Unsupported public market-list filter")
        return self._get("/v1/markets", params=filters or None)

    def get_bbo(self, market_slug: str) -> dict:
        """Get current best bid/offer and market stats for one market."""
        if not isinstance(market_slug, str) or not market_slug.strip() or len(market_slug) > 256:
            raise PublicMarketDataError("A valid market slug is required")
        return self._get(f"/v1/markets/{quote(market_slug.strip(), safe='')}/bbo")

    def get_order_book(self, market_slug: str) -> dict:
        """Get current order book and stats for one market."""
        if not isinstance(market_slug, str) or not market_slug.strip() or len(market_slug) > 256:
            raise PublicMarketDataError("A valid market slug is required")
        return self._get(f"/v1/markets/{quote(market_slug.strip(), safe='')}/book")
