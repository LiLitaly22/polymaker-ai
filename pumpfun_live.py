"""Fail-closed PumpPortal Local Trading API execution adapter.

The adapter signs transactions locally with Solders and submits them through the
operator's Solana RPC. It is inert unless explicitly enabled in Railway.
"""
from __future__ import annotations

import base64
import json
import os
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

PORTAL_URL = "https://pumpportal.fun/api/trade-local"
PRICE_URL = "https://api.coingecko.com/api/v3/simple/price?ids=solana&vs_currencies=usd"
STATE_PATH = os.environ.get("PUMP_FUN_LIVE_STATE_PATH", "/data/pumpfun_live_state.json")
LOCK = threading.RLock()


class LiveTradingError(RuntimeError):
    pass


def _enabled() -> bool:
    return os.environ.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() == "true"


def _rpc(method: str, params: list):
    endpoint = os.environ.get("SOLANA_RPC_URL", "").strip()
    if not endpoint.startswith("https://"):
        raise LiveTradingError("A private HTTPS SOLANA_RPC_URL is required")
    response = requests.post(
        endpoint,
        json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
        timeout=15,
    )
    response.raise_for_status()
    payload = response.json()
    if payload.get("error"):
        raise LiveTradingError("Solana RPC rejected the request")
    return payload.get("result")


def _load_keypair() -> Keypair:
    secret = os.environ.get("PUMP_FUN_WALLET_PRIVATE_KEY", "").strip()
    address = os.environ.get("PUMP_FUN_WALLET_ADDRESS", "").strip()
    if not secret or not address:
        raise LiveTradingError("Dedicated Pump.fun wallet credentials are not configured")
    try:
        keypair = Keypair.from_base58_string(secret)
    except Exception as exc:
        raise LiveTradingError("Pump.fun wallet private key is malformed") from exc
    if str(keypair.pubkey()) != address:
        raise LiveTradingError("Pump.fun wallet address does not match its private key")
    return keypair


def _load_state() -> dict:
    path = Path(STATE_PATH)
    if not path.exists():
        return {"day": datetime.now(timezone.utc).date().isoformat(),
                "spent_sol": 0.0, "pending": {}, "completed": []}
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise LiveTradingError("Live-trade state is invalid; execution halted")
    data.setdefault("day", datetime.now(timezone.utc).date().isoformat())
    data.setdefault("spent_sol", 0.0)
    data.setdefault("pending", {})
    data.setdefault("completed", [])
    if not isinstance(data["pending"], dict) or not isinstance(data["completed"], list):
        raise LiveTradingError("Live-trade state collections are invalid; execution halted")
    if data["pending"]:
        raise LiveTradingError("An earlier transaction is unresolved; reconcile it before trading")
    return data


def _save_state(state: dict) -> None:
    path = Path(STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def _sol_usd() -> float:
    response = requests.get(PRICE_URL, timeout=8)
    response.raise_for_status()
    price = float(response.json()["solana"]["usd"])
    if not (price > 0 and price < 100000):
        raise LiveTradingError("SOL/USD price feed returned an invalid value")
    return price


def _wallet_balance_sol(address: str) -> float:
    result = _rpc("getBalance", [address, {"commitment": "confirmed"}])
    lamports = int(result["value"])
    return lamports / 1_000_000_000


def _confirm(signature: str) -> dict:
    for _ in range(20):
        result = _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
        value = (result or {}).get("value", [None])[0]
        if value and value.get("err") is not None:
            raise LiveTradingError("Submitted transaction failed on-chain")
        if value and value.get("confirmationStatus") in ("confirmed", "finalized"):
            return value
        time.sleep(1)
    raise LiveTradingError("Transaction was submitted but confirmation is unresolved; manual reconciliation required")


def execute_trade(*, action: str, mint: str, amount, denominated_in_sol: bool,
                  idempotency_key: str, max_trade_usd: float = 5.0) -> dict:
    """Submit exactly one locally signed trade after strict preflight checks.

    Caller must persist its own strategy decision and must not retry an unresolved
    result. Sells should use amount="100%" and denominated_in_sol=False.
    """
    if not _enabled():
        raise LiveTradingError("Live trading is disabled; no transaction was submitted")
    if action not in ("buy", "sell"):
        raise LiveTradingError("Only buy and sell actions are supported")
    if not isinstance(mint, str) or len(mint) < 32 or len(mint) > 44:
        raise LiveTradingError("Token mint is malformed")
    if not isinstance(idempotency_key, str) or not idempotency_key.strip():
        raise LiveTradingError("A unique idempotency key is required")
    if max_trade_usd != 5.0:
        raise LiveTradingError("Initial live trade cap is fixed at $5 USD")
    if action == "buy":
        try:
            sol_amount = float(amount)
        except (TypeError, ValueError) as exc:
            raise LiveTradingError("Buy amount must be a SOL number") from exc
        if not denominated_in_sol or not (0 < sol_amount <= 0.05):
            raise LiveTradingError("Buy must be SOL-denominated and no greater than 0.05 SOL")
    else:
        if amount != "100%" or denominated_in_sol:
            raise LiveTradingError("Initial sell mode only permits selling 100% of token holdings")

    with LOCK:
        keypair = _load_keypair()
        address = str(keypair.pubkey())
        state = _load_state()
        today = datetime.now(timezone.utc).date().isoformat()
        if state["day"] != today:
            state["day"] = today
            state["spent_sol"] = 0.0
        if idempotency_key in state["completed"]:
            raise LiveTradingError("Duplicate trade request blocked")
        if action == "buy":
            sol_usd = _sol_usd()
            if float(amount) * sol_usd > 5.0:
                raise LiveTradingError("Buy exceeds the $5 USD per-trade cap at the current SOL price")
            balance = _wallet_balance_sol(address)
            reserve = 0.02
            if balance < float(amount) + reserve:
                raise LiveTradingError("Wallet balance is too low after preserving the 0.02 SOL fee reserve")
            if state["spent_sol"] + float(amount) > 0.10:
                raise LiveTradingError("Daily live-buy limit reached (0.10 SOL)")
        else:
            sol_usd = None

        # Persist a pending marker before requesting/signing. If the process dies
        # mid-flight, the adapter halts instead of blindly duplicating a trade.
        state["pending"] = {idempotency_key: {
            "action": action, "mint": mint,
            "created_at": datetime.now(timezone.utc).isoformat(),
        }}
        _save_state(state)

        body = {
            "publicKey": address,
            "action": action,
            "mint": mint,
            "amount": amount,
            "denominatedInSol": "true" if denominated_in_sol else "false",
            "slippage": 10,
            "priorityFee": 0.00005,
            "pool": "auto",
        }
        try:
            response = requests.post(PORTAL_URL, json=body, timeout=15)
            response.raise_for_status()
            unsigned = VersionedTransaction.from_bytes(response.content)
            unsigned.sign([keypair])
            encoded = base64.b64encode(bytes(unsigned)).decode("ascii")
            result = _rpc("sendTransaction", [
                encoded,
                {"encoding": "base64", "skipPreflight": False,
                 "preflightCommitment": "confirmed", "maxRetries": 3},
            ])
            if not isinstance(result, str) or len(result) < 40:
                raise LiveTradingError("RPC did not return a transaction signature")
            _confirm(result)
        except Exception as exc:
            # Keep pending marker: outcome may be ambiguous after submission.
            if isinstance(exc, LiveTradingError):
                raise
            raise LiveTradingError(
                "Trade outcome is not confirmed. Execution is locked for manual reconciliation."
            ) from exc

        state["pending"] = {}
        state["completed"].append(idempotency_key)
        state["completed"] = state["completed"][-5000:]
        if action == "buy":
            state["spent_sol"] = round(float(state["spent_sol"]) + float(amount), 9)
        _save_state(state)
        return {"status": "confirmed", "signature": result,
                "explorer_url": "https://solscan.io/tx/" + result}
