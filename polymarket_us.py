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
        if not path.startswith("/v1/") or "?" in path or "#" in path:
            raise PolymarketUSError("Only fixed Polymarket US v1 API paths are allowed")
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

    def check_rfq_access(self) -> dict:
        """Read-only RFQ-beta access probe using the official SDK RFQ trades route.

        This confirms access to RFQ trade history only; it does not prove that
        requester-side Combo RFQ creation/acceptance endpoints are enabled.
        """
        try:
            result = self._request("GET", "/v1/rfqs/trades", params={"limit": 1})
            trades = result.get("trades")
            if not isinstance(trades, list):
                return {"status": "unknown_response", "access": False,
                        "detail": "RFQ endpoint returned an unexpected response shape"}
            return {"status": "accessible", "access": True,
                    "trade_history_probe_count": len(trades),
                    "requester_combo_workflow_verified": False}
        except PolymarketUSError as exc:
            message = str(exc)
            if "HTTP 403" in message:
                status = "not_authorized_or_beta_not_enabled"
            elif "HTTP 401" in message or "credentials are missing" in message:
                status = "authentication_failed"
            elif "HTTP 429" in message:
                status = "rate_limited"
            else:
                status = "unavailable"
            return {"status": status, "access": False,
                    "detail": message[:240],
                    "requester_combo_workflow_verified": False}

    def get_rfqs(self, **filters) -> dict:
        """Read visible RFQs. Filters are passed as documented query parameters."""
        allowed = {"limit", "cursor", "rfqId", "symbol", "status", "userFilter"}
        if set(filters) - allowed:
            raise PolymarketUSError("Unsupported RFQ query filter")
        limit = filters.get("limit", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise PolymarketUSError("RFQ query limit must be an integer from 1 to 100")
        return self._request("GET", "/v1/rfqs", params=filters or {"limit": 100})

    def get_rfqs_quotes(self, **filters) -> dict:
        """Read visible quotes. The API requires rfqId or a self-filter."""
        allowed = {"limit", "cursor", "quoteId", "rfqId", "status",
                   "userFilter", "rfqUserFilter"}
        if set(filters) - allowed:
            raise PolymarketUSError("Unsupported quote query filter")
        limit = filters.get("limit", 100)
        if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 100:
            raise PolymarketUSError("Quote query limit must be an integer from 1 to 100")
        if not filters.get("rfqId") and not (
            filters.get("userFilter") == "USER_FILTER_SELF"
            or filters.get("rfqUserFilter") == "USER_FILTER_SELF"
        ):
            raise PolymarketUSError("Quote query requires rfqId or a documented self filter")
        return self._request("GET", "/v1/rfqs/quotes", params=filters)

    def create_rfq(self, symbol: str, qty_decimal: str | None = None,
                   cash_order_qty: str | None = None, rest_remainder: bool = False,
                   env: Mapping[str, str] | None = None) -> dict:
        """Create a requester RFQ. This is gated because it starts a live workflow."""
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked")
        if not isinstance(symbol, str) or not symbol.strip() or len(symbol) > 256:
            raise PolymarketUSError("A valid exact combo symbol is required")
        if bool(qty_decimal) == bool(cash_order_qty):
            raise PolymarketUSError("Provide exactly one of qty_decimal or cash_order_qty")
        payload = {"symbol": symbol.strip(), "restRemainder": bool(rest_remainder)}
        if qty_decimal is not None:
            qty = _positive_number(qty_decimal, "RFQ quantity")
            payload["qtyDecimal"] = format(qty, ".8f").rstrip("0").rstrip(".")
        if cash_order_qty is not None:
            amount = validate_cash_order(cash_order_qty)
            payload["cashOrderQty"] = f"{amount:.2f}"
        result = self._request("POST", "/v1/rfqs", payload)
        rfq_id = result.get("rfqId")
        if not isinstance(rfq_id, str) or not rfq_id.strip():
            raise PolymarketUSError("RFQ response omitted rfqId; reconcile before retrying")
        return {"status": "rfq_created_reconcile_required", "rfq_id": rfq_id,
                "response": result}

    def accept_rfq_quote(self, rfq_id: str, quote_id: str, accepted_side: str,
                         rfq_snapshot: dict, quote_snapshot: dict,
                         env: Mapping[str, str] | None = None) -> dict:
        """Accept a freshly observed active quote after validating its RFQ and $3 cap.

        Acceptance starts the maker's last-look workflow and can lead to paired
        live orders after maker confirmation. The caller must pass fresh GET
        snapshots; no blind retries are allowed.
        """
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked")
        if not all(isinstance(x, str) and x.strip() and len(x) <= 256
                   for x in (rfq_id, quote_id)):
            raise PolymarketUSError("Valid RFQ and quote IDs are required")
        if accepted_side not in ("SIDE_BUY", "SIDE_SELL"):
            raise PolymarketUSError("accepted_side must be SIDE_BUY or SIDE_SELL")
        if not isinstance(rfq_snapshot, dict) or not isinstance(quote_snapshot, dict):
            raise PolymarketUSError("Fresh RFQ and quote snapshots are required")
        if rfq_snapshot.get("id") != rfq_id or quote_snapshot.get("rfqId") != rfq_id:
            raise PolymarketUSError("RFQ and quote snapshots do not match the requested RFQ")
        if quote_snapshot.get("id") != quote_id or quote_snapshot.get("status") != "QUOTE_STATUS_ACTIVE":
            raise PolymarketUSError("A freshly reconciled active quote is required")
        amount = rfq_snapshot.get("cashOrderQty")
        if amount is None:
            raise PolymarketUSError("RFQ cashOrderQty is missing; cannot enforce the $3 cap")
        validate_cash_order(amount)
        path = f"/v1/rfqs/{quote(rfq_id, safe='')}/quotes/{quote(quote_id, safe='')}/accept"
        result = self._request("PUT", path, {"acceptedSide": accepted_side})
        return {"status": "quote_accepted_last_look_reconciliation_required",
                "rfq_id": rfq_id, "quote_id": quote_id, "response": result}

    def get_rfq_user_id(self) -> str:
        """Return the authenticated participant's public RFQ user ID."""
        result = self._request("GET", "/v1/rfqs/user-id")
        user_id = result.get("rfqUserId")
        if not isinstance(user_id, str) or not user_id.strip():
            raise PolymarketUSError("RFQ user-ID response omitted rfqUserId")
        return user_id

    def confirm_accepted_rfq_quote(self, rfq_id: str, quote_id: str,
                                    accepted_quote_snapshot: dict,
                                    env: Mapping[str, str] | None = None) -> dict:
        """Confirm last-look only when this authenticated account created the quote.

        A requester accepts a maker's quote; the selected maker must then
        confirm it. The Retail API exposes the same confirmation route, but
        account ownership is checked against creatorRfqUserId before any write.
        A requester must wait for the maker and reconcile the resulting state.
        """
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked")
        if not all(isinstance(x, str) and x.strip() and len(x) <= 256
                   for x in (rfq_id, quote_id)):
            raise PolymarketUSError("Valid RFQ and quote IDs are required")
        if not isinstance(accepted_quote_snapshot, dict):
            raise PolymarketUSError("A fresh accepted quote snapshot is required")
        if (accepted_quote_snapshot.get("id") != quote_id
                or accepted_quote_snapshot.get("rfqId") != rfq_id
                or accepted_quote_snapshot.get("status") != "QUOTE_STATUS_ACCEPTED"):
            raise PolymarketUSError("A matching, freshly accepted quote is required")
        maker_user_id = accepted_quote_snapshot.get("creatorRfqUserId")
        if not isinstance(maker_user_id, str) or not maker_user_id.strip():
            raise PolymarketUSError("Accepted quote omitted maker identity; refusing confirmation")
        own_user_id = self.get_rfq_user_id()
        if own_user_id != maker_user_id:
            raise PolymarketUSError(
                "This account is the RFQ requester, not the selected quote's maker; "
                "wait for the maker to confirm and reconcile the quote"
            )
        path = f"/v1/rfqs/{quote(rfq_id, safe='')}/quotes/{quote(quote_id, safe='')}/confirm"
        result = self._request("PUT", path, {})
        return {"status": "maker_confirmation_submitted_reconciliation_required",
                "rfq_id": rfq_id, "quote_id": quote_id, "response": result}

    def reconcile_accepted_rfq_quote(self, rfq_id: str, quote_id: str) -> dict:
        """Read current quote state and paired order IDs after requester acceptance."""
        if not all(isinstance(x, str) and x.strip() and len(x) <= 256
                   for x in (rfq_id, quote_id)):
            raise PolymarketUSError("Valid RFQ and quote IDs are required")
        result = self.get_rfqs_quotes(rfqId=rfq_id, quoteId=quote_id)
        quotes = result.get("quotes")
        if not isinstance(quotes, list):
            raise PolymarketUSError("Quote reconciliation returned an unexpected response shape")
        matches = [item for item in quotes if isinstance(item, dict)
                   and item.get("id") == quote_id and item.get("rfqId") == rfq_id]
        if len(matches) != 1:
            raise PolymarketUSError("Could not uniquely reconcile the accepted RFQ quote")
        current = matches[0]
        status = current.get("status")
        if status == "QUOTE_STATUS_EXECUTED":
            requester_order_id = current.get("rfqCreatorOrderId")
            maker_order_id = current.get("creatorOrderId")
            if not all(isinstance(x, str) and x.strip()
                       for x in (requester_order_id, maker_order_id)):
                raise PolymarketUSError(
                    "Executed quote omitted one or both paired order IDs; manual reconciliation required"
                )
            return {"status": "paired_orders_submitted_reconciliation_required",
                    "rfq_id": rfq_id, "quote_id": quote_id,
                    "requester_order_id": requester_order_id,
                    "maker_order_id": maker_order_id,
                    "quote": current}
        if status == "QUOTE_STATUS_CONFIRMED":
            return {"status": "maker_confirmed_execution_pending",
                    "rfq_id": rfq_id, "quote_id": quote_id, "quote": current}
        if status == "QUOTE_STATUS_ACCEPTED":
            return {"status": "awaiting_maker_confirmation",
                    "rfq_id": rfq_id, "quote_id": quote_id, "quote": current}
        if status in ("QUOTE_STATUS_FAILED", "QUOTE_STATUS_EXPIRED",
                      "QUOTE_STATUS_CANCELED", "QUOTE_STATUS_REJECTED"):
            return {"status": "quote_not_executed", "rfq_id": rfq_id,
                    "quote_id": quote_id, "quote": current}
        return {"status": "quote_state_unrecognized_no_retry",
                "rfq_id": rfq_id, "quote_id": quote_id, "quote": current}

    def get_portfolio_positions(self) -> dict:
        """Read-only account positions request for reconciliation."""
        return self._request("GET", "/v1/portfolio/positions")

    def get_order(self, order_id: str) -> dict:
        """Read-only order lookup; use the exchange ID returned by create_market_buy."""
        if not isinstance(order_id, str) or not order_id.strip() or len(order_id) > 256:
            raise PolymarketUSError("A valid exchange order ID is required")
        return self._request("GET", f"/v1/orders/{quote(order_id, safe='')}")

    def close_position(self, market_slug: str, position_confirmed: bool,
                       env: Mapping[str, str] | None = None,
                       slippage_bips: int | None = None) -> dict:
        """Close the entire position for a market using the official US endpoint.

        position_confirmed must come from a fresh account-position reconciliation.
        The response is not treated as a fill; reconcile executions before updating P&L.
        """
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked; paper mode remains active")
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
                          slippage_bips: int | None = None) -> dict:
        """Submit a capped market BUY after durable reservation.

        The ledger must provide reserve() and mark_submitted(). An ambiguous
        network outcome intentionally leaves the reservation in place for
        reconciliation; callers must not blindly retry the signal.
        """
        env = self.env if env is None else env
        if not live_trading_is_armed(env):
            raise PolymarketUSError("Polymarket US live execution is locked; paper mode remains active")
        if not isinstance(market_slug, str) or not market_slug.strip() or len(market_slug) > 256:
            raise PolymarketUSError("A valid Polymarket US market slug is required")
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
            "intent": "ORDER_INTENT_BUY_LONG",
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
