"""Polymarket US REST adapter.

This is separate from the international CLOB adapter and the Solana worker.
All live order submission is fail-closed and requires three independent US
specific gates. Credentials are read only from environment variables.
"""
from __future__ import annotations

import base64
import json
import math
import os
import time
from typing import Any, Mapping
from urllib.parse import quote

import requests

API_BASE = "https://api.polymarket.us"
BALANCES_PATH = "/v1/account/balances"
ORDERS_PATH = "/v1/orders"
CLOSE_POSITION_PATH = "/v1/order/close-position"
DEFAULT_MAX_ORDER_USD = 3.00


class PolymarketUSError(RuntimeError):
    """Raised when a Polymarket US request cannot safely proceed."""


def _positive_number(value: Any, label: str) -> float:
    if isinstance(value, bool) or value is None:
        raise PolymarketUSError(f"{label} must be a positive finite number")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise PolymarketUSError(f"{label} must be a positive finite number") from exc
    if not math.isfinite(number) or number <= 0:
        raise PolymarketUSError(f"{label} must be a positive finite number")
    return number


def live_trading_is_armed(env: Mapping[str, str] | None = None) -> bool:
    env = os.environ if env is None else env
    return (
        env.get("POLYMARKET_US_LIVE_TRADING_ENABLED") == "true"
        and env.get("POLYMARKET_US_LIVE_KILL_SWITCH", "true") == "false"
        and env.get("POLYMARKET_US_EXECUTION_ARMED") == "true"
    )


def validate_cash_order(amount_usd: Any, max_order_usd: Any = DEFAULT_MAX_ORDER_USD) -> float:
    amount = _positive_number(amount_usd, "Order amount")
    configured_cap = _positive_number(max_order_usd, "Configured order cap")
    # Code-enforced ceiling cannot be raised through Railway variables.
    cap = min(configured_cap, DEFAULT_MAX_ORDER_USD)
    if amount > cap + 1e-9:
        raise PolymarketUSError("Order exceeds the hard $3.00 per-order cap")
    return round(amount, 2)


def _decode_secret(secret: str) -> bytes:
    try:
        raw = base64.b64decode(secret, validate=True)
    except Exception as exc:
        raise PolymarketUSError("Polymarket US secret key must be valid base64") from exc
    if len(raw) not in (32, 64):
        raise PolymarketUSError("Polymarket US Ed25519 secret must decode to 32 or 64 bytes")
    return raw[:32]


class PolymarketUSClient:
    def __init__(self, env: Mapping[str, str] | None = None, session=None,
                 timeout: float = 15.0, clock=None):
        self.env = os.environ if env is None else env
        self.session = session or requests.Session()
        self.timeout = timeout
        self.clock = clock or time.time
        self.base_url = str(self.env.get("POLYMARKET_US_API_BASE", API_BASE)).rstrip("/")
        if self.base_url != API_BASE:
            raise PolymarketUSError("Only the official Polymarket US API host is permitted")
        self.key_id = str(self.env.get("POLYMARKET_US_API_KEY_ID", "")).strip()
        secret = str(self.env.get("POLYMARKET_US_SECRET_KEY", "")).strip()
        if not self.key_id or not secret:
            raise PolymarketUSError(
                "Polymarket US API credentials are missing; configure them in Railway Variables"
            )
        try:
            from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
        except ImportError as exc:
            raise PolymarketUSError("cryptography dependency is required for Polymarket US auth") from exc
        self._signing_key = Ed25519PrivateKey.from_private_bytes(_decode_secret(secret))

    def _headers(self, method: str, path: str) -> dict[str, str]:
        timestamp = str(int(self.clock() * 1000))
        message = f"{timestamp}{method.upper()}{path}".encode("utf-8")
        signature = base64.b64encode(self._signing_key.sign(message)).decode("ascii")
        return {
            "X-PM-Access-Key": self.key_id,
            "X-PM-Timestamp": timestamp,
            "X-PM-Signature": signature,
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

    def _request(self, method: str, path: str, payload: dict | None = None,
                 params: dict | None = None) -> dict:
        allowed_path = path.startswith("/v1/") or (
            method.upper() == "GET" and path.startswith("/v2/")
        )
        if not allowed_path or "?" in path or "#" in path:
            raise PolymarketUSError("Only fixed Polymarket US v1 paths and read-only v2 lookups are allowed")
        try:
            response = self.session.request(
                method.upper(), self.base_url + path,
                headers=self._headers(method, path), json=payload, params=params,
                timeout=self.timeout,
            )
        except requests.RequestException as exc:
            raise PolymarketUSError("Polymarket US request failed; reconcile before retrying") from exc
        try:
            body = response.json()
        except ValueError as exc:
            raise PolymarketUSError(f"Polymarket US returned non-JSON HTTP {response.status_code}") from exc
        if not response.ok:
            # Avoid echoing request headers or credentials in errors.
            message = body.get("message") if isinstance(body, dict) else None
            raise PolymarketUSError(f"Polymarket US HTTP {response.status_code}: {message or 'request rejected'}")
        if not isinstance(body, dict):
            raise PolymarketUSError("Polymarket US returned an unexpected response shape")
        return body

    def get_account_balances(self) -> dict:
        """Read-only account balance request."""
        return self._request("GET", BALANCES_PATH)

    def get_portfolio_positions(self) -> dict:
        """Read every authenticated position page; fail closed on incomplete data.

        Polymarket US returns positions keyed by market slug and uses nextCursor/eof
        pagination. A partial first page must never be mistaken for the full account.
        Query parameters are sent separately while the signature remains over the
        documented path, matching the official SDK request implementation.
        """
        path = "/v1/portfolio/positions"
        merged = {}
        cursor = None
        seen_cursors = set()
        for _ in range(100):
            params = {"limit": 100}
            if cursor is not None:
                params["cursor"] = cursor
            page = self._request("GET", path, params=params)
            positions = page.get("positions")
            if not isinstance(positions, dict):
                raise PolymarketUSError("Polymarket US positions response has an invalid shape")
            for slug, position in positions.items():
                if (not isinstance(slug, str) or not slug
                        or not isinstance(position, dict) or slug in merged):
                    raise PolymarketUSError("Polymarket US positions page contains invalid or duplicate rows")
                merged[slug] = position
            if page.get("eof") is True:
                return {**page, "positions": merged, "eof": True}
            next_cursor = page.get("nextCursor")
            if (not isinstance(next_cursor, str) or not next_cursor
                    or next_cursor in seen_cursors):
                raise PolymarketUSError("Polymarket US positions pagination is incomplete or repeated")
            seen_cursors.add(next_cursor)
            cursor = next_cursor
        raise PolymarketUSError("Polymarket US positions exceeded the safe pagination limit")

    def get_order(self, order_id: str) -> dict:
        """Read-only order lookup; use the exchange ID returned by create_market_buy."""
        if not isinstance(order_id, str) or not order_id.strip() or len(order_id) > 256:
            raise PolymarketUSError("A valid exchange order ID is required")
        # The documented v2 read endpoint returns the current order snapshot,
        # including state, cumQuantity and leavesQuantity for fill reconciliation.
        return self._request("GET", f"/v2/order/{quote(order_id, safe='')}")

    def close_position(self, market_slug: str, position_confirmed: bool,
                       env: Mapping[str, str] | None = None,
                       slippage_bips: int | None = None) -> dict:
        """Close the entire position for a market using the official US endpoint.

        position_confirmed must come from a fresh account-position reconciliation.
        The response is not treated as a fill; reconcile executions before updating P&L.
        """
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked; no paper trades are performed")
        if position_confirmed is not True:
            raise PolymarketUSError("A freshly reconciled open position is required before closing")
        if not isinstance(market_slug, str) or not market_slug.strip() or len(market_slug) > 256:
            raise PolymarketUSError("A valid Polymarket US market slug is required")
        if slippage_bips is not None and (
            isinstance(slippage_bips, bool) or not isinstance(slippage_bips, int)
            or not 1 <= slippage_bips <= 1000
        ):
            raise PolymarketUSError("Slippage must be an integer from 1 to 1000 basis points")
        payload = {
            "marketSlug": market_slug.strip(),
            "synchronousExecution": True,
            "maxBlockTime": str(int(env.get("POLYMARKET_US_MAX_BLOCK_TIME", "5"))),
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }
        if slippage_bips is not None:
            payload["slippageTolerance"] = {"bips": slippage_bips}
        result = self._request("POST", CLOSE_POSITION_PATH, payload)
        order_id = result.get("id")
        if not isinstance(order_id, str) or not order_id.strip():
            raise PolymarketUSError("Close response lacked an exchange ID; reconcile account positions manually")
        return {
            "order_id": order_id,
            "status": "close_submitted_execution_reconciliation_required",
            "market_slug": market_slug.strip(),
            "mode": "live",
            "response": result,
        }

    def create_market_buy(self, market_slug: str, amount_usd: Any, signal_id: str,
                          ledger, env: Mapping[str, str] | None = None,
                          daily_loss_cap_usd: Any = 3.0,
                          slippage_bips: int | None = None,
                          direction: str = "long") -> dict:
        """Submit a capped market BUY after durable reservation.

        The ledger must provide reserve() and mark_submitted(). An ambiguous
        network outcome intentionally leaves the reservation in place for
        reconciliation; callers must not blindly retry the signal.
        """
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked; no paper trades are performed")
        if not isinstance(market_slug, str) or not market_slug.strip() or len(market_slug) > 256:
            raise PolymarketUSError("A valid Polymarket US market slug is required")
        if direction not in ("long", "short"):
            raise PolymarketUSError("Order direction must be long or short")
        amount = validate_cash_order(amount_usd, env.get("POLYMARKET_US_MAX_ORDER_USD", "3"))
        daily_cap = _positive_number(daily_loss_cap_usd, "Daily loss cap")
        if slippage_bips is not None and (
            isinstance(slippage_bips, bool) or not isinstance(slippage_bips, int)
            or not 1 <= slippage_bips <= 1000
        ):
            raise PolymarketUSError("Slippage must be an integer from 1 to 1000 basis points")

        # Reserve before network submission. Do not release on ambiguous failure.
        ledger.reserve(signal_id, amount, daily_cap)
        payload = {
            "marketSlug": market_slug.strip(),
            "type": "ORDER_TYPE_MARKET",
            "cashOrderQty": {"value": f"{amount:.2f}", "currency": "USD"},
            "intent": (
                "ORDER_INTENT_BUY_LONG" if direction == "long"
                else "ORDER_INTENT_BUY_SHORT"
            ),
            "tif": "TIME_IN_FORCE_IMMEDIATE_OR_CANCEL",
            "synchronousExecution": True,
            "maxBlockTime": str(int(env.get("POLYMARKET_US_MAX_BLOCK_TIME", "5"))),
            "manualOrderIndicator": "MANUAL_ORDER_INDICATOR_AUTOMATIC",
        }
        if slippage_bips is not None:
            payload["slippageTolerance"] = {"bips": slippage_bips}
        result = self._request("POST", ORDERS_PATH, payload)
        order_id = result.get("id")
        if not isinstance(order_id, str) or not order_id.strip():
            raise PolymarketUSError(
                "Order response did not include an exchange ID; reservation retained for manual reconciliation"
            )
        ledger.mark_submitted(signal_id, order_id)
        return {
            "order_id": order_id,
            "status": "submitted_or_execution_report_pending",
            "amount_usd": amount,
            "market_slug": market_slug.strip(),
            "mode": "live",
            "response": result,
        }
