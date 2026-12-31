"""Authenticated manual Pump.fun mint command execution.

The only accepted commands are BUY $5 USD and SELL 100% for a supplied mint.
Each request must carry a fresh UUID so retries cannot duplicate execution.
"""
from __future__ import annotations

import re
import uuid

import pumpfun_live

_B58 = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")


def validate_command(payload):
    if not isinstance(payload, dict):
        raise pumpfun_live.LiveTradingError("Request body must be a JSON object")
    action = payload.get("action")
    mint = payload.get("mint")
    request_id = payload.get("request_id")
    if action not in ("buy", "sell"):
        raise pumpfun_live.LiveTradingError("Action must be buy or sell")
    if not isinstance(mint, str) or not _B58.fullmatch(mint):
        raise pumpfun_live.LiveTradingError("Mint address is invalid")
    try:
        parsed = str(uuid.UUID(str(request_id)))
    except (ValueError, TypeError, AttributeError) as exc:
        raise pumpfun_live.LiveTradingError("request_id must be a unique UUID") from exc
    if parsed != str(request_id).lower():
        raise pumpfun_live.LiveTradingError("request_id must use canonical UUID format")
    return action, mint, parsed


def execute_manual_command(payload):
    action, mint, request_id = validate_command(payload)
    readiness = pumpfun_live.live_readiness()
    if not readiness.get("enabled") or not readiness.get("ready"):
        raise pumpfun_live.LiveTradingError(
            readiness.get("reason", "Pump.fun live preflight is not ready")
        )
    if action == "buy":
        sol_amount = 5.0 / pumpfun_live._sol_usd()
        if sol_amount > 0.05:
            raise pumpfun_live.LiveTradingError(
                "A $5 buy exceeds the existing 0.05 SOL per-trade safety cap"
            )
        return pumpfun_live.execute_trade(
            action="buy", mint=mint, amount=sol_amount,
            denominated_in_sol=True, idempotency_key="manual:" + request_id,
            max_trade_usd=5.0,
        )
    return pumpfun_live.execute_trade(
        action="sell", mint=mint, amount="100%",
        denominated_in_sol=False, idempotency_key="manual:" + request_id,
    )


def transaction_submission_status(error):
    """Classify whether a failed command reached Solana; never guess on ambiguity."""
    message = str(error).lower()
    if "submitted transaction failed on-chain" in message:
        return True
    if "unresolved" in message or "reconciliation" in message:
        return "unknown"
    return False
