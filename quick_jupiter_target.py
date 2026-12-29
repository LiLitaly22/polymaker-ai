"""Quick Jupiter token intake and round-trip quote preflight.

This module is deliberately read-only. It makes adding a mint fast without
expanding the established-coin allowlist or enabling live execution. A separate
reviewed strategy must consume an approved target before any trade can occur.
"""
from __future__ import annotations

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


def validate_mint(mint: str) -> str:
    if not isinstance(mint, str) or not BASE58_RE.fullmatch(mint.strip()):
        raise QuickTargetError("Token mint is not a valid Solana address")
    return mint.strip()


def lookup_token(mint: str, session=requests) -> dict[str, Any]:
    """Resolve the exact mint and return Jupiter metadata/audit/market fields."""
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
    }


def _order(input_mint: str, output_mint: str, amount: int, session=requests):
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(int(amount)),
        "slippageBps": "500",
    }
    response = session.get(
        ORDER_URL, params=params, headers=_headers(), timeout=15
    )
    response.raise_for_status()
    payload = response.json()
    if (not isinstance(payload, dict) or payload.get("errorCode")
            or payload.get("errorMessage")):
        raise QuickTargetError("Jupiter did not return a valid swap quote")
    if int(payload.get("outAmount", "0")) <= 0:
        raise QuickTargetError("Jupiter quote has no output amount")
    return payload


def round_trip_quote(mint: str, trade_usd: float = 3.0, session=requests):
    """Quote SOL -> token -> SOL; no wallet, signing, or transaction submission."""
    mint = validate_mint(mint)
    if not (0.5 <= float(trade_usd) <= 3.0):
        raise QuickTargetError("Quick-target preflight supports $0.50-$3.00 only")
    sol_usd = _order(SOL_MINT, USDC_MINT, LAMPORTS_PER_SOL, session)
    sol_price = int(sol_usd["outAmount"]) / USDC_UNITS
    if sol_price <= 0:
        raise QuickTargetError("SOL/USD quote unavailable")
    buy_lamports = int((float(trade_usd) / sol_price) * LAMPORTS_PER_SOL)
    if buy_lamports <= 0:
        raise QuickTargetError("Trade amount rounded to zero")
    buy = _order(SOL_MINT, mint, buy_lamports, session)
    token_out = int(buy["outAmount"])
    sell = _order(mint, SOL_MINT, token_out, session)
    sell_lamports = int(sell["outAmount"])
    estimated_return_usd = sell_lamports / LAMPORTS_PER_SOL * sol_price
    gross_pnl_usd = estimated_return_usd - float(trade_usd)
    return {
        "mint": mint,
        "trade_usd": round(float(trade_usd), 4),
        "estimated_return_usd": round(estimated_return_usd, 6),
        "estimated_round_trip_pnl_usd": round(gross_pnl_usd, 6),
        "estimated_round_trip_pnl_pct": round(gross_pnl_usd / trade_usd * 100, 4),
        "buy_price_impact": buy.get("priceImpact"),
        "sell_price_impact": sell.get("priceImpact"),
        "buy_fee_bps": buy.get("feeBps"),
        "sell_fee_bps": sell.get("feeBps"),
        "buy_route_available": bool(buy.get("routePlan")),
        "sell_route_available": bool(sell.get("routePlan")),
        "executable": False,
        "note": "Quote-only preflight. Network/priority fees and wallet execution are not included.",
    }


def prepare_target(mint: str, trade_usd: float = 3.0, session=requests):
    """Return token identity/audit plus round-trip estimate; never places an order."""
    token = lookup_token(mint, session)
    quote = round_trip_quote(mint, trade_usd, session)
    return {"token": token, "quote": quote, "live_trading_enabled": False}
