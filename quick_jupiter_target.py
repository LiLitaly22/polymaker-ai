""""Read-only Jupiter token intake and fee-aware round-trip quote preflight."""
from __future__ import annotations

import math
import os
import re
from typing import Any

import requests

TOKEN_SEARCH_URL = "https://api.jup.ag/tokens/v2/search"
ORDER_URL = "https://api.jup.ag/swap/v2/order"
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
LAMPORTS_PER_SOL = 1_000_000_000
USDC_UNITS = 1_000_000
BASE58_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


class QuickTargetError(RuntimeError):
    pass


def _headers() -> dict[str, str]:
    headers = {"Accept": "application/json"}
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    if key:
        headers["x-api-key"] = key
    return headers


def _number(value: Any, field: str) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        raise QuickTargetError(f"Jupiter quote is missing valid {field}")
    if not math.isfinite(number) or number < 0:
        raise QuickTargetError(f"Jupiter quote contains invalid {field}")
    return number


def validate_mint(mint: str) -> str:
    if not isinstance(mint, str) or not BASE58_RE.fullmatch(mint.strip()):
        raise QuickTargetError("Token mint is not a valid Solana address")
    return mint.strip()


def lookup_token(mint: str, session=requests) -> dict[str, Any]:
    mint = validate_mint(mint)
    response = session.get(
        TOKEN_SEARCH_URL, params={"query": mint}, headers=_headers(), timeout=12
    )
    response.raise_for_status()
    rows = response.json()
    if not isinstance(rows, list):
        raise QuickTargetError("Jupiter token lookup returned an invalid response")
    exact = [row for row in rows if isinstance(row, dict) and row.get("id") == mint]
    if len(exact) != 1:
        raise QuickTargetError("Exact mint was not uniquely resolved by Jupiter")
    token = exact[0]
    audit = token.get("audit") or {}
    return {
        "mint": mint,
        "name": token.get("name"),
        "symbol": token.get("symbol"),
        "verified": bool(token.get("isVerified")),
        "organic_score": token.get("organicScore"),
        "usd_price": token.get("usdPrice"),
        "liquidity_usd": token.get("liquidity"),
        "market_cap_usd": token.get("mcap"),
        "holder_count": token.get("holderCount"),
        "mint_authority_disabled": audit.get("mintAuthorityDisabled"),
        "freeze_authority_disabled": audit.get("freezeAuthorityDisabled"),
        "top_holders_pct": audit.get("topHoldersPercentage"),
        "sus_flag": audit.get("isSus"),
        "audit_source": "Jupiter token metadata; on-chain authority verification still required",
    }


def _order(input_mint: str, output_mint: str, amount: int, session=requests):
    if amount <= 0:
        raise QuickTargetError("Quote amount must be positive")
    # Omitting slippageBps preserves Jupiter's automatic RTSE on /order.
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(int(amount)),
    }
    response = session.get(ORDER_URL, params=params, headers=_headers(), timeout=15)
    response.raise_for_status()
    payload = response.json()
    if (not isinstance(payload, dict) or payload.get("errorCode")
            or payload.get("errorMessage")):
        raise QuickTargetError("Jupiter did not return a valid swap quote")
    try:
        out_amount = int(payload.get("outAmount", "0"))
    except (TypeError, ValueError):
        raise QuickTargetError("Jupiter quote has an invalid output amount")
    if out_amount <= 0:
        raise QuickTargetError("Jupiter quote has no output amount")
    if not isinstance(payload.get("routePlan"), list) or not payload["routePlan"]:
        raise QuickTargetError("Jupiter quote has no executable route")
    return payload


def _lamport_costs(order: dict[str, Any]) -> int:
    # Require explicit estimates rather than silently assuming zero network cost.
    signature = _number(order.get("signatureFeeLamports"), "signature fee estimate")
    priority = _number(order.get("prioritizationFeeLamports"), "priority fee estimate")
    return math.ceil(signature + priority)


def _impact_pct(order: dict[str, Any]) -> float:
    # Jupiter's priceImpact is expressed in percentage points.
    value = order.get("priceImpact")
    if value is None:
        raise QuickTargetError("Jupiter quote is missing valid price impact")
    return _number(abs(_number(value, "price impact")), "price impact")


def round_trip_quote(mint: str, trade_usd: float = 3.0, session=requests):
    """Quote SOL -> token -> SOL; no wallet, signing, or transaction submission."""
    mint = validate_mint(mint)
    try:
        trade_usd = float(trade_usd)
    except (TypeError, ValueError):
        raise QuickTargetError("ZEC trade size must be a valid number")
    if not math.isfinite(trade_usd) or not (0.5 <= trade_usd <= 3.0):
        raise QuickTargetError("ZEC preflight supports $0.50-$3.00 only")

    sol_usd = _order(SOL_MINT, USDC_MINT, LAMPORTS_PER_SOL, session)
    sol_price = int(sol_usd["outAmount"]) / USDC_UNITS
    if not math.isfinite(sol_price) or sol_price <= 0:
        raise QuickTargetError("SOL/USD quote unavailable")

    buy_lamports = int((trade_usd / sol_price) * LAMPORTS_PER_SOL)
    buy = _order(SOL_MINT, mint, buy_lamports, session)
    token_out = int(buy["outAmount"])
    sell = _order(mint, SOL_MINT, token_out, session)
    sell_lamports = int(sell["outAmount"])

    estimated_return_usd = sell_lamports / LAMPORTS_PER_SOL * sol_price
    network_fee_lamports = _lamport_costs(buy) + _lamport_costs(sell)
    network_fee_usd = network_fee_lamports / LAMPORTS_PER_SOL * sol_price
    gross_round_trip_pnl_usd = estimated_return_usd - trade_usd
    net_round_trip_pnl_usd = gross_round_trip_pnl_usd - network_fee_usd
    net_pct = net_round_trip_pnl_usd / trade_usd * 100.0

    return {
        "mint": mint,
        "trade_usd": round(trade_usd, 4),
        "estimated_return_usd_before_network_fees": round(estimated_return_usd, 8),
        "gross_round_trip_pnl_usd_after_route_costs": round(gross_round_trip_pnl_usd, 8),
        "estimated_network_and_priority_fee_lamports": network_fee_lamports,
        "estimated_network_and_priority_fee_usd": round(network_fee_usd, 8),
        "estimated_net_round_trip_pnl_usd": round(net_round_trip_pnl_usd, 8),
        "estimated_net_round_trip_pnl_pct": round(net_pct, 6),
        "buy_price_impact_pct": _impact_pct(buy),
        "sell_price_impact_pct": _impact_pct(sell),
        "buy_fee_bps": buy.get("feeBps"),
        "sell_fee_bps": sell.get("feeBps"),
        "buy_route_available": True,
        "sell_route_available": True,
        "slippage_mode": "Jupiter RTSE automatic (/order; no fixed slippage override)",
        "executable": False,
        "note": "Read-only estimate. Actual landing fees, failed transactions, price movement, and execution output can differ; wallet signing/submission is not implemented.",
    }


def prepare_target(mint: str, trade_usd: float = 3.0, session=requests):
    """Return exact-mint metadata and quote; never places an order."""
    token = lookup_token(mint, session)
    quote = round_trip_quote(mint, trade_usd, session)
    return {
        "token": token,
        "quote": quote,
        "live_trading_enabled": False,
        "on_chain_authority_verified": False,
    }
