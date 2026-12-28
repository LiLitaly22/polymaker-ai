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


def _safe_error_text(error: Exception) -> str:
    """Log useful execution errors without exposing wallet/API/RPC credentials."""
    message = str(error)[:500]
    for name in ("PUMP_FUN_WALLET_PRIVATE_KEY", "PUMPPORTAL_API_KEY", "SOLANA_RPC_URL"):
        secret = os.environ.get(name, "").strip()
        if secret:
            message = message.replace(secret, "[REDACTED]")
    return message.replace("\\n", " ")[:300]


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


MAX_TRADE_USD = 2.0



def _token_amount_raw(address: str, mint: str) -> int:
    """Read the confirmed token balance for this wallet and mint."""
    result = _rpc("getTokenAccountsByOwner", [
        address, {"mint": mint},
        {"encoding": "jsonParsed", "commitment": "confirmed"},
    ]) or {}
    total = 0
    for row in result.get("value") or []:
        info = (((row.get("account") or {}).get("data") or {}).get("parsed") or {}).get("info") or {}
        amount = (info.get("tokenAmount") or {}).get("amount", "0")
        total += int(amount)
    return total


def _preflight_mint(mint: str) -> None:
    """Reject missing, uninitialized, freeze-authority, or unsupported mints."""
    result = _rpc("getAccountInfo", [
        mint, {"encoding": "jsonParsed", "commitment": "confirmed"},
    ]) or {}
    value = result.get("value")
    if not isinstance(value, dict):
        raise LiveTradingError("Mint account does not exist; buy blocked")
    owner = value.get("owner")
    if owner != "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA":
        raise LiveTradingError("Unsupported token program; buy blocked")
    parsed = (((value.get("data") or {}).get("parsed") or {}).get("info") or {})
    if parsed.get("isInitialized") is not True:
        raise LiveTradingError("Mint is not initialized; buy blocked")
    if parsed.get("freezeAuthority") is not None:
        raise LiveTradingError("Mint has a freeze authority; buy blocked")
    if not isinstance(parsed.get("decimals"), int):
        raise LiveTradingError("Mint metadata is incomplete; buy blocked")


def _build_and_simulate_full_sell(address: str, mint: str) -> None:
    """Build a full-balance sell and simulate it locally through the configured RPC."""
    if _token_amount_raw(address, mint) <= 0:
        raise LiveTradingError("No confirmed token balance exists to sell")
    response = requests.post(
        PORTAL_URL,
        params={"api-key": os.environ.get("PUMPPORTAL_API_KEY", "").strip()},
        json={
            "publicKey": address, "action": "sell", "mint": mint,
            "amount": "100%", "denominatedInSol": "false",
            "slippage": 10, "priorityFee": 0.00005, "pool": "auto",
        },
        timeout=15,
    )
    response.raise_for_status()
    unsigned = VersionedTransaction.from_bytes(response.content)
    signed = VersionedTransaction(unsigned.message, [_load_keypair()])
    encoded = base64.b64encode(bytes(signed)).decode("ascii")
    simulation = _rpc("simulateTransaction", [
        encoded,
        {"encoding": "base64", "sigVerify": False,
         "replaceRecentBlockhash": True, "commitment": "confirmed"},
    ]) or {}
    value = simulation.get("value") or {}
    if value.get("err") is not None or value.get("unitsConsumed") is None:
        raise LiveTradingError("Full-position sell simulation failed; position is exit-blocked")



def execute_trade(*, action: str, mint: str, amount, denominated_in_sol: bool,
                  idempotency_key: str, max_trade_usd: float = MAX_TRADE_USD) -> dict:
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
    if max_trade_usd != MAX_TRADE_USD:
        raise LiveTradingError("Initial live trade cap is fixed at $2 USD")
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
            _preflight_mint(mint)
            sol_usd = _sol_usd()
            if float(amount) * sol_usd > MAX_TRADE_USD:
                raise LiveTradingError("Buy exceeds the $2 USD per-trade cap at the current SOL price")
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
            response = requests.post(
                PORTAL_URL,
                params={"api-key": os.environ.get("PUMPPORTAL_API_KEY", "").strip()},
                json=body,
                timeout=15,
            )
            response.raise_for_status()
            unsigned = VersionedTransaction.from_bytes(response.content)
            # solders VersionedTransaction is immutable; construct the signed
            # transaction from the parsed message and signer keypair.
            signed = VersionedTransaction(unsigned.message, [keypair])
            encoded = base64.b64encode(bytes(signed)).decode("ascii")
            result = _rpc("sendTransaction", [
                encoded,
                {"encoding": "base64", "skipPreflight": False,
                 "preflightCommitment": "confirmed", "maxRetries": 3},
            ])
            if not isinstance(result, str) or len(result) < 40:
                raise LiveTradingError("RPC did not return a transaction signature")
            # Persist the signature immediately so a restart/timeout can reconcile
            # this exact transaction instead of guessing whether it was submitted.
            state["pending"][idempotency_key]["signature"] = result
            _save_state(state)
            _confirm(result)
            if action == "buy":
                _build_and_simulate_full_sell(address, mint)
            else:
                if _token_amount_raw(address, mint) > 0:
                    raise LiveTradingError("Sell confirmed but token balance remains; position stays unresolved")
        except Exception as exc:
            # Keep pending marker: outcome may be ambiguous after submission.
            # Emit the sanitized root cause so API/auth/RPC failures can be fixed
            # without ever logging the private key, API key, or RPC URL.
            print(
                "PUMP.FUN TRADE SUBMISSION ERROR:",
                type(exc).__name__,
                _safe_error_text(exc),
                flush=True,
            )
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


STRATEGY_STATE_PATH = os.environ.get(
    "PUMP_FUN_LIVE_STRATEGY_STATE_PATH", "/data/pumpfun_live_strategy_state.json"
)



def _execution_has_pending_marker() -> bool:
    try:
        raw = json.loads(Path(STATE_PATH).read_text(encoding="utf-8"))
        return bool(raw.get("pending"))
    except FileNotFoundError:
        return False
    except Exception:
        # Corrupt or unreadable execution state is never treated as safe to retry.
        return True


def _load_strategy_state() -> dict:
    path = Path(STRATEGY_STATE_PATH)
    if not path.exists():
        return {"seen_mints": [], "position": None, "pending": None}
    state = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(state, dict):
        raise LiveTradingError("Live strategy state is invalid; execution halted")
    state.setdefault("seen_mints", [])
    state.setdefault("position", None)
    state.setdefault("pending", None)
    if not isinstance(state["seen_mints"], list):
        raise LiveTradingError("Live strategy mint history is invalid")
    if state["pending"] is not None:
        raise LiveTradingError(
            "A strategy action is unresolved; reconcile it before resuming live trades"
        )
    return state


def _save_strategy_state(state: dict) -> None:
    path = Path(STRATEGY_STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, indent=2, sort_keys=True), encoding="utf-8")
    os.replace(temporary, path)


def reconcile_legacy_pending() -> str:
    """Clear only the legacy pending-buy marker proven absent from chain and holdings."""
    if not _enabled():
        return "disabled"
    with LOCK:
        try:
            strategy = json.loads(Path(STRATEGY_STATE_PATH).read_text(encoding="utf-8"))
            execution = json.loads(Path(STATE_PATH).read_text(encoding="utf-8"))
        except FileNotFoundError:
            return "no_pending_state"
        except Exception:
            return "blocked_unreadable_state"
        pending = strategy.get("pending")
        execution_pending = execution.get("pending")
        if not isinstance(pending, dict) or pending.get("action") != "buy":
            return "no_legacy_buy"
        mint = pending.get("mint")
        created_at = pending.get("created_at") or execution_pending.get("buy:" + str(mint), {}).get("created_at")
        if not isinstance(mint, str) or not isinstance(created_at, str):
            return "blocked_missing_metadata"
        key = "buy:" + mint
        if not isinstance(execution_pending, dict) or key not in execution_pending:
            return "blocked_state_mismatch"
        try:
            created_epoch = datetime.fromisoformat(created_at.replace("Z", "+00:00")).timestamp()
            address = str(_load_keypair().pubkey())
            signatures = _rpc("getSignaturesForAddress", [address, {"limit": 100, "commitment": "confirmed"}]) or []
            if len(signatures) >= 100:
                return "blocked_history_window_incomplete"
            matching = []
            for item in signatures:
                block_time = item.get("blockTime")
                if block_time is None or block_time < created_epoch - 60:
                    continue
                tx = _rpc("getTransaction", [item["signature"], {
                    "encoding": "jsonParsed", "maxSupportedTransactionVersion": 0
                }])
                if tx is None:
                    return "blocked_transaction_unavailable"
                meta = tx.get("meta") or {}
                token_rows = (meta.get("preTokenBalances") or []) + (meta.get("postTokenBalances") or [])
                account_keys = tx.get("transaction", {}).get("message", {}).get("accountKeys", [])
                key_text = json.dumps(account_keys, separators=(",", ":"))
                if any(row.get("mint") == mint for row in token_rows) or mint in key_text:
                    if meta.get("err") is None:
                        matching.append(item["signature"])
            holdings = _rpc("getTokenAccountsByOwner", [
                address, {"mint": mint},
                {"encoding": "jsonParsed", "commitment": "confirmed"}
            ]) or {}
            accounts = holdings.get("value") or []
            nonzero = any(
                int((((account.get("account") or {}).get("data") or {}).get("parsed") or {})
                    .get("info", {}).get("tokenAmount", {}).get("amount", "0")) > 0
                for account in accounts
            )
            if matching or nonzero:
                print("PUMP.FUN LEGACY RECONCILIATION BLOCKED: chain activity or token holdings found",
                      flush=True)
                return "blocked_chain_activity_found"
            execution["pending"].pop(key, None)
            if execution["pending"]:
                return "blocked_other_execution_pending"
            strategy["pending"] = None
            _save_state(execution)
            _save_strategy_state(strategy)
            print("PUMP.FUN LEGACY RECONCILIATION: pending buy proven absent; cleared stale markers",
                  flush=True)
            return "cleared_stale_pending"
        except Exception as error:
            print("PUMP.FUN LEGACY RECONCILIATION BLOCKED:", type(error).__name__,
                  _safe_error_text(error), flush=True)
            return "blocked_reconciliation_error"


def get_live_position():
    if not _enabled():
        return None
    with LOCK:
        try:
            return _load_strategy_state().get("position")
        except Exception:
            return None


def handle_live_event(event: dict) -> str:
    """Apply the existing one-position launch/creator-exit/50%-target strategy live.

    Live mode remains opt-in. Pending actions halt on restart instead of being
    replayed automatically, because an interrupted RPC response can be ambiguous.
    """
    if not _enabled():
        return "disabled"
    if not live_readiness()["ready"]:
        return "blocked"
    if not isinstance(event, dict):
        return "ignored"
    mint = event.get("mint")
    tx_type = event.get("txType")
    if not isinstance(mint, str) or not (32 <= len(mint) <= 44):
        return "ignored"

    with LOCK:
        try:
            state = _load_strategy_state()
        except LiveTradingError as error:
            print("PUMP.FUN LIVE STRATEGY BLOCKED:", _safe_error_text(error), flush=True)
            return "blocked"
        position = state.get("position")
        creator = event.get("traderPublicKey")

        if tx_type == "create":
            if mint in state["seen_mints"]:
                return "duplicate"
            if position is not None:
                return "slot_busy"
            market_cap = float(event.get("marketCapSol") or 0)
            virtual_sol = float(event.get("vSolInBondingCurve") or 0)
            max_market_cap = float(os.environ.get("PUMP_FUN_MAX_MARKET_CAP_SOL", "100"))
            min_virtual_sol = float(os.environ.get("PUMP_FUN_MIN_VIRTUAL_SOL", "5"))
            if (not creator or market_cap <= 0 or market_cap > max_market_cap
                    or virtual_sol < min_virtual_sol):
                state["seen_mints"].append(mint)
                state["seen_mints"] = state["seen_mints"][-20000:]
                _save_strategy_state(state)
                return "rejected"
            trade_sol = float(os.environ.get("PUMP_FUN_LIVE_TRADE_SOL", "0.01"))
            state["pending"] = {"action": "buy", "mint": mint}
            _save_strategy_state(state)
            try:
                result = execute_trade(
                    action="buy", mint=mint, amount=trade_sol, denominated_in_sol=True,
                    idempotency_key="buy:" + mint,
                )
            except Exception as error:
                print("PUMP.FUN LIVE BUY FAILED:", type(error).__name__, _safe_error_text(error), flush=True)
                if not _execution_has_pending_marker():
                    state["pending"] = None
                    _save_strategy_state(state)
                    return "blocked"
                raise
            state["seen_mints"].append(mint)
            state["seen_mints"] = state["seen_mints"][-20000:]
            state["position"] = {
                "mint": mint,
                "creator_wallet": creator,
                "entry_market_cap_sol": market_cap,
                "entry_time": datetime.now(timezone.utc).isoformat(),
                "buy_signature": result["signature"],
            }
            state["pending"] = None
            _save_strategy_state(state)
            return "live_bought"

        if not position or position.get("mint") != mint:
            return "ignored"
        market_cap = float(event.get("marketCapSol") or 0)
        creator_sold = tx_type == "sell" and creator == position.get("creator_wallet")
        take_profit = (
            market_cap > 0
            and market_cap >= float(position["entry_market_cap_sol"]) * float(os.environ.get("PUMP_FUN_TAKE_PROFIT_MULTIPLE", "1.5"))
        )
        if not creator_sold and not take_profit:
            return "hold"
        reason = "creator_wallet_sell" if creator_sold else "take_profit_50_percent"
        state["pending"] = {"action": "sell", "mint": mint, "reason": reason}
        _save_strategy_state(state)
        try:
            result = execute_trade(
                action="sell", mint=mint, amount="100%", denominated_in_sol=False,
                idempotency_key="sell:" + mint,
            )
        except Exception as error:
            print("PUMP.FUN LIVE SELL FAILED:", type(error).__name__, _safe_error_text(error), flush=True)
            if not _execution_has_pending_marker():
                state["pending"] = None
                _save_strategy_state(state)
                return "blocked"
            raise
        state["last_exit"] = {
            "mint": mint, "reason": reason, "signature": result["signature"],
            "exit_time": datetime.now(timezone.utc).isoformat(),
        }
        state["position"] = None
        state["pending"] = None
        _save_strategy_state(state)
        return "live_sold"


def live_readiness() -> dict:
    """Expose non-secret readiness only; never return a key, address, or RPC URL."""
    enabled = _enabled()
    if not enabled:
        return {"enabled": False, "ready": False, "mode": "paper"}
    try:
        _load_keypair()
        if not os.environ.get("SOLANA_RPC_URL", "").strip().startswith("https://"):
            raise LiveTradingError("Private HTTPS RPC is not configured")
        if not os.environ.get("PUMPPORTAL_API_KEY", "").strip():
            raise LiveTradingError("PumpPortal event API key is not configured")
        trade_sol = float(os.environ.get("PUMP_FUN_LIVE_TRADE_SOL", "0.01"))
        if not (0 < trade_sol <= 0.05):
            raise LiveTradingError("Configured live buy amount is outside the safe range")
        if trade_sol * _sol_usd() > MAX_TRADE_USD:
            raise LiveTradingError("Configured buy exceeds the $2 USD per-trade cap")
        return {"enabled": True, "ready": True, "mode": "live"}
    except Exception:
        return {"enabled": True, "ready": False, "mode": "blocked"}
