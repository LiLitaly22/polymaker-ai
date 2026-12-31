"""Fail-closed Solana live execution for Jupiter routes and native Raydium LaunchLab.

Native LaunchLab orders require both RAYDIUM_LIVE_TRADING_ENABLED=true and
RAYDIUM_LAUNCHLAB_LIVE_ENABLED=true. Ambiguous submissions retain a pending lock.
"""

from __future__ import annotations

import base64
import json
import math
import os
import subprocess
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
from solders.keypair import Keypair
from solders.transaction import VersionedTransaction

ORDER_URL = "https://api.jup.ag/swap/v2/order"
EXECUTE_URL = "https://api.jup.ag/swap/v2/execute"
SOL_MINT = "So11111111111111111111111111111111111111112"
# cbBTC is the permanent fallback; additional Jupiter mints require a fresh verified allowlist.
ESTABLISHED_MINTS = frozenset({
    "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
})
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
LAMPORTS = 1_000_000_000
USDC_UNITS = 1_000_000
MAX_TRADE_USD = 3.00
MAX_DAILY_SPEND_SOL = 0.10
SOL_FEE_RESERVE = 0.02
STATE_PATH = os.environ.get("RAYDIUM_LIVE_STATE_PATH", "/data/raydium_jupiter_live_state.json")
LOCK = threading.RLock()


class LiveExecutionError(RuntimeError):
    pass


class LivePreSubmitError(LiveExecutionError):
    """Known failure before the SDK began broadcasting a transaction."""
    pass


def _enabled():
    return os.environ.get("RAYDIUM_LIVE_TRADING_ENABLED", "").strip().lower() == "true"

DYNAMIC_ALLOWLIST_PATH = os.environ.get(
    "POLYMAKER_ESTABLISHED_LIVE_ALLOWLIST_PATH",
    "/data/established_coin_live_allowlist.json",
)
DYNAMIC_ALLOWLIST_MAX_AGE_SECONDS = 300


def _dynamic_established_record(mint, now=None):
    """Read a short-lived, metrics-verified mint allowlist written by the scanner."""
    try:
        payload = json.loads(Path(DYNAMIC_ALLOWLIST_PATH).read_text(encoding="utf-8"))
        observed = float(payload.get("observed_at", 0))
        current = time.time() if now is None else float(now)
        if observed <= 0 or current < observed - 5 or current - observed > DYNAMIC_ALLOWLIST_MAX_AGE_SECONDS:
            return None
        for item in payload.get("candidates", []):
            if item.get("mint") != mint:
                continue
            metrics = [float(item.get(key, 0)) for key in
                       ("pool_age_days", "market_cap_usd", "liquidity_usd", "volume_1h_usd")]
            if (all(math.isfinite(value) for value in metrics)
                    and metrics[0] >= 30 and metrics[1] >= 500_000
                    and metrics[2] >= 100_000 and metrics[3] >= 25_000
                    and isinstance(item.get("pair_address"), str)
                    and 32 <= len(item["pair_address"]) <= 64):
                return item
    except (OSError, ValueError, TypeError, AttributeError):
        return None
    return None


def _is_jupiter_mint(mint):
    return mint in ESTABLISHED_MINTS or _dynamic_established_record(mint) is not None


def _is_tradable_mint(mint):
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44:
        return False
    alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
    if any(ch not in alphabet for ch in mint):
        return False
    if _is_jupiter_mint(mint):
        return True
    return os.environ.get("RAYDIUM_LAUNCHLAB_LIVE_ENABLED", "").strip().lower() == "true"


def _wallet_keypair():
    secret = (os.environ.get("RAYDIUM_WALLET_PRIVATE_KEY")
              or os.environ.get("PUMP_FUN_WALLET_PRIVATE_KEY", "")).strip()
    address = (os.environ.get("RAYDIUM_WALLET_ADDRESS")
               or os.environ.get("PUMP_FUN_WALLET_ADDRESS", "")).strip()
    if not secret or not address:
        raise LiveExecutionError("Dedicated Solana wallet credentials are not configured")
    try:
        signer = Keypair.from_base58_string(secret)
    except Exception as exc:
        raise LiveExecutionError("Dedicated Solana wallet key is malformed") from exc
    if str(signer.pubkey()) != address:
        raise LiveExecutionError("Dedicated Solana wallet key does not match its public address")
    return signer


def _rpc(method, params):
    endpoint = os.environ.get("SOLANA_RPC_URL", "").strip()
    if not endpoint.startswith("https://"):
        raise LiveExecutionError("A private HTTPS SOLANA_RPC_URL is required")
    response = requests.post(endpoint, json={
        "jsonrpc": "2.0", "id": 1, "method": method, "params": params
    }, timeout=15)
    response.raise_for_status()
    payload = response.json()
    if payload.get("error") or "result" not in payload:
        raise LiveExecutionError("Solana RPC request failed")
    return payload["result"]


def _headers():
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    if not key:
        raise LiveExecutionError("JUPITER_API_KEY is required for live execution")
    return {"Accept": "application/json", "Content-Type": "application/json",
            "x-api-key": key}


def _state(allow_pending=False):
    path = Path(STATE_PATH)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {"day": datetime.now(timezone.utc).date().isoformat(),
                "spent_sol": 0.0, "pending": None, "position": None, "completed": []}
    except Exception as exc:
        raise LiveExecutionError("Live execution state is unreadable; trading halted") from exc
    if not isinstance(data, dict):
        raise LiveExecutionError("Live execution state is invalid; trading halted")
    data.setdefault("day", datetime.now(timezone.utc).date().isoformat())
    data.setdefault("spent_sol", 0.0)
    data.setdefault("pending", None)
    data.setdefault("position", None)
    data.setdefault("completed", [])
    if data["pending"] is not None and not allow_pending:
        raise LiveExecutionError("A previous transaction is unresolved; reconcile before trading")
    if not isinstance(data["completed"], list):
        raise LiveExecutionError("Live execution history is invalid")
    return data


def _save(data):
    path = Path(STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, sort_keys=True, separators=(",", ":")), encoding="utf-8")
    os.replace(tmp, path)


def _quote(input_mint, output_mint, amount, taker=None):
    params = {"inputMint": input_mint, "outputMint": output_mint,
              "amount": str(int(amount)), "slippageBps": "700"}
    if taker:
        params["taker"] = taker
    response = requests.get(ORDER_URL, params=params, headers=_headers(), timeout=15)
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("errorCode") or payload.get("errorMessage"):
        raise LiveExecutionError("Jupiter did not return a usable swap order")
    return payload


def _sol_usd():
    quote = _quote(SOL_MINT, USDC_MINT, LAMPORTS)
    out = int(quote.get("outAmount", "0"))
    if out <= 0 or not quote.get("routePlan"):
        raise LiveExecutionError("SOL/USD quote unavailable; live buy blocked")
    return out / USDC_UNITS


def _wallet_sol(address):
    result = _rpc("getBalance", [address, {"commitment": "confirmed"}])
    return int(result["value"]) / LAMPORTS


def _token_balance_raw(address, mint):
    result = _rpc("getTokenAccountsByOwner", [
        address, {"mint": mint}, {"encoding": "jsonParsed", "commitment": "confirmed"}
    ])
    total = 0
    for account in result.get("value", []):
        info = (((account.get("account") or {}).get("data") or {})
                .get("parsed") or {}).get("info") or {}
        amount = (info.get("tokenAmount") or {}).get("amount", "0")
        total += int(amount)
    return total



def _transaction_accounting(signature, wallet_address, mint, side):
    """Read confirmed transaction metadata; wallet SOL delta is net of all on-chain fees."""
    if side not in {"buy", "sell"}:
        raise LiveExecutionError("Unsupported accounting side")
    tx = _rpc("getTransaction", [
        signature,
        {"encoding": "json", "commitment": "confirmed",
         "maxSupportedTransactionVersion": 0},
    ])
    if not isinstance(tx, dict) or not isinstance(tx.get("meta"), dict):
        raise LiveExecutionError("Confirmed transaction metadata unavailable; reconciliation required")
    meta = tx["meta"]
    if meta.get("err") is not None:
        raise LiveExecutionError("Transaction metadata reports an on-chain failure")
    message = ((tx.get("transaction") or {}).get("message") or {})
    keys = message.get("accountKeys") or []
    key_strings = [
        item.get("pubkey") if isinstance(item, dict) else item for item in keys
    ]
    try:
        wallet_index = key_strings.index(wallet_address)
        pre = int(meta["preBalances"][wallet_index])
        post = int(meta["postBalances"][wallet_index])
        fee = int(meta["fee"])
    except (ValueError, TypeError, KeyError, IndexError) as exc:
        raise LiveExecutionError("Wallet balance or fee metadata is incomplete") from exc

    def token_total(rows):
        total = 0
        for row in rows or []:
            if row.get("owner") == wallet_address and row.get("mint") == mint:
                amount = ((row.get("uiTokenAmount") or {}).get("amount"))
                if amount is None:
                    raise LiveExecutionError("Token balance metadata is incomplete")
                total += int(amount)
        return total

    token_delta = token_total(meta.get("postTokenBalances")) - token_total(meta.get("preTokenBalances"))
    sol_delta = post - pre
    if side == "buy" and token_delta <= 0:
        raise LiveExecutionError("Buy transaction token delta is not positive")
    if side == "sell" and token_delta >= 0:
        raise LiveExecutionError("Sell transaction token delta is not negative")
    return {
        "signature": signature,
        "side": side,
        "wallet_sol_delta_lamports": sol_delta,
        "network_fee_lamports": fee,
        "token_delta_raw": str(token_delta),
        "slot": tx.get("slot"),
        "block_time": tx.get("blockTime"),
        # Wallet SOL delta is the authoritative net cashflow: it already includes
        # the network fee and any account-rent movement. Never subtract fee twice.
        "net_cashflow_lamports": sol_delta,
        "rent_separation": "not_available_from_wallet_delta",
        "accounting_status": "confirmed",
    }


def record_confirmed_transaction(state, signature, wallet_address, mint, side):
    """Append idempotently and update the matching open position's cashflow ledger."""
    ledger = state.setdefault("transaction_ledger", [])
    existing = next((row for row in ledger if row.get("signature") == signature), None)
    # Old ledger rows did not retain mint/wallet identity. Re-verify those rows
    # against Solana before using them to repair a position.
    if (existing is None or existing.get("mint") != mint
            or existing.get("wallet_address") != wallet_address
            or existing.get("side") != side
            or existing.get("accounting_status") != "confirmed"):
        record = _transaction_accounting(signature, wallet_address, mint, side)
        record["mint"] = mint
        record["wallet_address"] = wallet_address
        if existing is None:
            ledger.append(record)
        else:
            ledger[ledger.index(existing)] = record
        state["transaction_ledger"] = ledger[-5000:]
    else:
        record = existing

    position = state.get("position")
    if side == "buy":
        # Never attach a transaction to a different buy or merely same-mint
        # position. The saved entry signature must match exactly.
        if (isinstance(position, dict) and position.get("mint") == mint
                and position.get("entry_signature") == signature):
            if int(record.get("token_delta_raw", "0")) <= 0:
                raise LiveExecutionError("Verified buy has no positive wallet token delta")
            position["entry_net_cashflow_lamports"] = int(record["net_cashflow_lamports"])
            position["entry_network_fee_lamports"] = int(record["network_fee_lamports"])
            position["accounting_status"] = "confirmed"
    elif isinstance(position, dict) and position.get("mint") == mint:
        entry = position.get("entry_net_cashflow_lamports")
        if entry is None:
            position["accounting_status"] = "incomplete_entry_metadata"
        else:
            net_profit = int(entry) + int(record["net_cashflow_lamports"])
            position["exit_net_cashflow_lamports"] = record["net_cashflow_lamports"]
            position["exit_network_fee_lamports"] = record["network_fee_lamports"]
            position["net_profit_lamports"] = net_profit
            position["accounting_status"] = "confirmed"
            realized = state.setdefault("realized_trades", [])
            realized.append({
                "mint": mint,
                "buy_signature": position.get("entry_signature"),
                "sell_signature": signature,
                "buy_net_cashflow_lamports": int(entry),
                "sell_net_cashflow_lamports": int(record["net_cashflow_lamports"]),
                "buy_network_fee_lamports": int(position.get("entry_network_fee_lamports", 0)),
                "sell_network_fee_lamports": int(record["network_fee_lamports"]),
                "net_profit_lamports": net_profit,
                "accounting_status": "confirmed",
            })
            state["realized_trades"] = realized[-5000:]
    return record


def reconcile_entry_accounting(state=None):
    """Backfill missing entry fees only from the exact saved, confirmed buy signature."""
    state = _state(allow_pending=True) if state is None else state
    if state.get("pending") is not None:
        return False
    position = state.get("position")
    if not isinstance(position, dict):
        return False
    mint = position.get("mint")
    signature = position.get("entry_signature")
    if mint not in ESTABLISHED_MINTS or not isinstance(signature, str) or not signature:
        return False
    if (position.get("accounting_status") == "confirmed"
            and position.get("entry_net_cashflow_lamports") is not None):
        return True
    try:
        wallet_address = str(_wallet_keypair().pubkey())
        record_confirmed_transaction(state, signature, wallet_address, mint, "buy")
        repaired = (position.get("accounting_status") == "confirmed"
                    and position.get("entry_net_cashflow_lamports") is not None)
        if repaired:
            _save(state)
            print("LIVE ENTRY ACCOUNTING RECONCILED FROM CONFIRMED SIGNATURE:",
                  "mint=", mint, "signature=", signature,
                  "network_fee_lamports=", position["entry_network_fee_lamports"],
                  flush=True)
        return repaired
    except LiveExecutionError as exc:
        print("LIVE ENTRY ACCOUNTING RECONCILIATION DEFERRED:",
              type(exc).__name__, flush=True)
        return False

def _execute_order(order, signer, idempotency_key, action, mint, amount_raw):
    transaction_b64 = order.get("transaction")
    request_id = order.get("requestId")
    if not transaction_b64 or not request_id:
        raise LiveExecutionError("Jupiter did not build an executable transaction")
    unsigned = VersionedTransaction.from_bytes(base64.b64decode(transaction_b64))
    signed = VersionedTransaction(unsigned.message, [signer])
    signed_b64 = base64.b64encode(bytes(signed)).decode("ascii")
    state = _state()
    state["pending"] = {
        "id": idempotency_key, "action": action, "mint": mint,
        "amount_raw": str(amount_raw), "started_at": datetime.now(timezone.utc).isoformat(),
    }
    _save(state)
    try:
        response = requests.post(EXECUTE_URL, headers=_headers(), json={
            "signedTransaction": signed_b64, "requestId": request_id
        }, timeout=30)
        response.raise_for_status()
        result = response.json()
        if result.get("status") != "Success" or not result.get("signature"):
            raise LiveExecutionError("Jupiter execution was not confirmed successful")
        signature = result["signature"]
        state["pending"]["signature"] = signature
        _save(state)
        return result
    except Exception as exc:
        # Leave the pending marker intact: a timeout can occur after submission.
        if isinstance(exc, LiveExecutionError):
            raise
        raise LiveExecutionError(
            "Jupiter execution outcome is ambiguous; trading locked for reconciliation"
        ) from exc


def readiness():
    enabled = _enabled()
    result = {"enabled": enabled, "ready": False,
              "mode": "live" if enabled else "paper",
              "live_execution_enabled": enabled,
              "max_trade_usd": MAX_TRADE_USD,
              "daily_spend_cap_sol": MAX_DAILY_SPEND_SOL,
              "fee_reserve_sol": SOL_FEE_RESERVE}
    if not enabled:
        result["reason"] = "live_flag_disabled"
        return result
    try:
        signer = _wallet_keypair()
        if not os.environ.get("SOLANA_RPC_URL", "").strip().startswith("https://"):
            raise LiveExecutionError("HTTPS RPC is not configured")
        _headers()
        _state()
        result.update({"ready": True, "wallet_configured": True,
                       "rpc_configured": True, "jupiter_key_configured": True})
    except Exception as exc:
        result["reason"] = str(exc)[:180]
    return result



def launchlab_live_enabled():
    enabled = os.environ.get("RAYDIUM_LAUNCHLAB_LIVE_ENABLED", "").strip().lower() == "true"
    confirmation = os.environ.get("RAYDIUM_LAUNCHLAB_LIVE_CONFIRMATION", "").strip()
    return enabled and confirmation == "I_UNDERSTAND_REAL_MONEY"


def _run_launchlab_trade(action, mint, pool_id, amount, sol_price_usd=None):
    from pathlib import Path
    helper = Path(__file__).with_name("raydium_launchlab_trade.mjs")
    payload = {"action": action, "mint": mint, "poolId": pool_id}
    if action == "buy":
        payload["amountLamports"] = str(int(amount))
    else:
        payload["sellAmountRaw"] = str(int(amount))
    if sol_price_usd is not None:
        payload["solPriceUsd"] = str(float(sol_price_usd))
    try:
        completed = subprocess.run(
            [os.environ.get("NODE_BINARY", "node"), str(helper)],
            input=json.dumps(payload), capture_output=True, text=True,
            timeout=90, check=False, env=os.environ.copy(),
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise LiveExecutionError(
            "LaunchLab transaction outcome may be ambiguous; pending lock retained"
        ) from exc
    try:
        result = json.loads(completed.stdout)
    except (TypeError, ValueError) as exc:
        raise LiveExecutionError(
            "LaunchLab transaction response unreadable; pending lock retained"
        ) from exc
    if completed.returncode != 0 or not isinstance(result, dict) or result.get("ok") is not True:
        reason = result.get("error", "LaunchLab transaction failed") if isinstance(result, dict) else "LaunchLab transaction failed"
        if isinstance(result, dict) and result.get("submitted") is False:
            raise LivePreSubmitError(str(reason)[:200])
        raise LiveExecutionError(str(reason)[:200])
    if not result.get("signature"):
        raise LiveExecutionError("LaunchLab returned no transaction signature; pending lock retained")
    return result


def launchlab_buy(mint, pool_id, idempotency_key):
    if not _enabled() or not launchlab_live_enabled():
        raise LiveExecutionError("Native LaunchLab live execution is disabled")
    if not _is_tradable_mint(mint):
        raise LiveExecutionError("Token mint is not permitted for LaunchLab live execution")
    with LOCK:
        signer = _wallet_keypair()
        address = str(signer.pubkey())
        state = _state()
        if state.get("position") is not None:
            raise LiveExecutionError("A live position is already open")
        if idempotency_key in state["completed"]:
            raise LiveExecutionError("Duplicate LaunchLab live buy blocked")
        today = datetime.now(timezone.utc).date().isoformat()
        if state["day"] != today:
            state.update({"day": today, "spent_sol": 0.0})
        sol_price = _sol_usd()
        buy_lamports = int((MAX_TRADE_USD / sol_price) * LAMPORTS)
        buy_sol = buy_lamports / LAMPORTS
        if _wallet_sol(address) < buy_sol + SOL_FEE_RESERVE:
            raise LiveExecutionError("Wallet balance would breach the 0.02 SOL fee reserve")
        if float(state["spent_sol"]) + buy_sol > MAX_DAILY_SPEND_SOL:
            raise LiveExecutionError("Daily 0.10 SOL buy cap reached")
        from raydium_launchlab import quote_roundtrip
        balance_before = _token_balance_raw(address, mint)
        quote = quote_roundtrip(mint, pool_id, buy_lamports, sol_price_usd=sol_price)
        expected_sol = int(quote["sellOutLamports"])
        if expected_sol <= 0 or expected_sol < int(buy_lamports * 0.85):
            raise LiveExecutionError("LaunchLab round-trip loss exceeds 15%; buy blocked")
        state["pending"] = {
            "id": idempotency_key, "action": "launchlab_buy", "mint": mint,
            "pool_id": pool_id, "amount_raw": str(buy_lamports),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        _save(state)
        # Any exception after this point leaves the pending lock in place. Never retry
        # a transaction whose submission outcome is uncertain.
        try:
            result = _run_launchlab_trade("buy", mint, pool_id, buy_lamports, sol_price_usd=sol_price)
        except LivePreSubmitError:
            state = _state(allow_pending=True)
            state["pending"] = None
            _save(state)
            raise
        signature = result["signature"]
        balance_after = _token_balance_raw(address, mint)
        balance_raw = balance_after - balance_before
        if balance_raw <= 0:
            state = _state(allow_pending=True)
            state["pending"] = {
                "id": idempotency_key, "action": "launchlab_buy_balance_unverified",
                "mint": mint, "pool_id": pool_id, "signature": signature,
            }
            _save(state)
            raise LiveExecutionError("LaunchLab buy confirmed but token balance is unverified")
        state = _state(allow_pending=True)
        state["pending"]["signature"] = signature
        state["spent_sol"] = round(float(state["spent_sol"]) + buy_sol, 9)
        state["position"] = {
            "mint": mint, "pool_id": pool_id, "token_amount_raw": str(balance_raw),
            "entry_sol": buy_sol, "entry_signature": signature,
            "opened_at": datetime.now(timezone.utc).isoformat(),
            "venue": "raydium_launchlab", "accounting_status": "pending",
        }
        _save(state)
        record_confirmed_transaction(state, signature, address, mint, "buy")
        state["pending"] = None
        state["completed"].append(idempotency_key)
        state["completed"] = state["completed"][-1000:]
        _save(state)
        return {"status": "confirmed", "signature": signature,
                "token_amount_raw": str(balance_raw), "entry_sol": buy_sol,
                "venue": "raydium_launchlab"}


def launchlab_sell(mint, pool_id, idempotency_key):
    if not _enabled():
        raise LiveExecutionError("Raydium live trading is disabled")
    with LOCK:
        signer = _wallet_keypair()
        address = str(signer.pubkey())
        state = _state()
        position = state.get("position")
        if not position or position.get("mint") != mint:
            raise LiveExecutionError("No matching LaunchLab live position to sell")
        if position.get("pool_id") != pool_id:
            raise LiveExecutionError("LaunchLab pool id does not match the tracked position")
        if idempotency_key in state["completed"]:
            raise LiveExecutionError("Duplicate LaunchLab live sell blocked")
        wallet_balance = _token_balance_raw(address, mint)
        amount = int(position.get("token_amount_raw", "0"))
        if amount <= 0 or wallet_balance < amount:
            raise LiveExecutionError("Tracked LaunchLab token balance is missing or lower than expected")
        expected_remaining = wallet_balance - amount
        from raydium_launchlab import quote_roundtrip
        sol_price = _sol_usd()
        quote = quote_roundtrip(
            mint, pool_id, int(round(float(position["entry_sol"]) * LAMPORTS)),
            amount, sol_price_usd=sol_price,
        )
        if int(quote["sellOutLamports"]) <= 0:
            raise LiveExecutionError("LaunchLab full-position sell quote unavailable")
        state["pending"] = {
            "id": idempotency_key, "action": "launchlab_sell", "mint": mint,
            "pool_id": pool_id, "amount_raw": str(amount),
            "started_at": datetime.now(timezone.utc).isoformat(),
        }
        _save(state)
        try:
            result = _run_launchlab_trade("sell", mint, pool_id, amount, sol_price_usd=sol_price)
        except LivePreSubmitError:
            state = _state(allow_pending=True)
            state["pending"] = None
            _save(state)
            raise
        signature = result["signature"]
        remaining = _token_balance_raw(address, mint)
        if remaining != expected_remaining:
            state = _state(allow_pending=True)
            state["pending"] = {
                "id": idempotency_key, "action": "launchlab_sell_balance_nonzero",
                "mint": mint, "pool_id": pool_id, "signature": signature,
                "remaining_raw": str(remaining),
            }
            _save(state)
            raise LiveExecutionError("LaunchLab sell confirmed but tokens remain; trading halted")
        state = _state(allow_pending=True)
        state["pending"]["signature"] = signature
        _save(state)
        record_confirmed_transaction(state, signature, address, mint, "sell")
        state["pending"] = None
        state["position"] = None
        state["completed"].append(idempotency_key)
        state["completed"] = state["completed"][-1000:]
        state["last_exit_signature"] = signature
        _save(state)
        return {"status": "confirmed", "signature": signature}



def _pumpportal_manual_buy(mint, idempotency_key, signer, address, buy_sol, buy_lamports):
    """Build and send a manual Pump.fun/PumpSwap buy using PAC-MAN's own signer."""
    endpoint = "https://pumpportal.fun/api/trade-local"
    payload = {
        "publicKey": address,
        "action": "buy",
        "mint": mint,
        "amount": float(buy_sol),
        "denominatedInSol": "true",
        "slippage": 15,
        "priorityFee": 0.00001,
        "pool": "auto",
    }
    try:
        response = requests.post(endpoint, json=payload,
                                 headers={"Content-Type": "application/json"},
                                 timeout=25)
    except requests.RequestException as exc:
        raise LivePreSubmitError("PumpPortal buy build request failed; no transaction submitted") from exc
    if response.status_code != 200 or not response.content:
        detail = response.text[:160] if response.text else response.reason
        raise LivePreSubmitError(f"PumpPortal could not build buy transaction: {detail}")
    try:
        unsigned = VersionedTransaction.from_bytes(response.content)
        signed = VersionedTransaction(unsigned.message, [signer])
        signed_b64 = base64.b64encode(bytes(signed)).decode("ascii")
    except Exception as exc:
        raise LivePreSubmitError("PumpPortal returned an unsupported or invalid buy transaction") from exc

    state = _state()
    balance_before = _token_balance_raw(address, mint)
    state["pending"] = {
        "id": idempotency_key, "action": "pumpportal_manual_buy",
        "mint": mint, "amount_raw": str(buy_lamports),
        "wallet_address": address,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "venue": "pumpportal_auto",
    }
    _save(state)
    try:
        signature = _rpc("sendTransaction", [
            signed_b64,
            {"encoding": "base64", "skipPreflight": False,
             "preflightCommitment": "confirmed", "maxRetries": 3},
        ])
        if not isinstance(signature, str) or len(signature) < 32:
            raise LiveExecutionError("Solana RPC returned no valid transaction signature")
        state = _state(allow_pending=True)
        state["pending"]["signature"] = signature
        _save(state)
        deadline = time.time() + 35
        confirmed = False
        while time.time() < deadline:
            status_result = _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
            rows = status_result.get("value") or []
            status = rows[0] if rows else None
            if status and status.get("err") is not None:
                raise LiveExecutionError("PumpPortal buy transaction failed on-chain")
            if status and status.get("confirmationStatus") in ("confirmed", "finalized"):
                confirmed = True
                break
            time.sleep(1)
        if not confirmed:
            raise LiveExecutionError("PumpPortal buy submitted; confirmation pending and trading locked")
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("PumpPortal buy submission outcome is ambiguous; trading locked for reconciliation") from exc

    balance_after = _token_balance_raw(address, mint)
    acquired = balance_after - balance_before
    if acquired <= 0:
        state = _state(allow_pending=True)
        state["pending"] = {
            "id": idempotency_key, "action": "pumpportal_buy_balance_unverified",
            "mint": mint, "signature": signature,
            "balance_before_raw": str(balance_before),
            "balance_after_raw": str(balance_after),
            "venue": "pumpportal_auto",
        }
        _save(state)
        raise LiveExecutionError("PumpPortal buy confirmed but acquired token balance is unverified; trading halted")

    state = _state(allow_pending=True)
    state["spent_sol"] = round(float(state.get("spent_sol", 0.0)) + buy_sol, 9)
    state["position"] = {
        "mint": mint, "token_amount_raw": str(acquired),
        "entry_sol": buy_sol, "entry_signature": signature,
        "opened_at": datetime.now(timezone.utc).isoformat(),
        "route_type": "pumpportal",
        "accounting_status": "pending",
    }
    state["pending"]["signature"] = signature
    _save(state)
    record_confirmed_transaction(state, signature, address, mint, "buy")
    state["pending"] = None
    state.setdefault("completed", []).append(idempotency_key)
    state["completed"] = state["completed"][-1000:]
    _save(state)
    return {"status": "confirmed", "signature": signature,
            "token_amount_raw": str(acquired), "entry_sol": buy_sol,
            "venue": "pumpportal_auto"}

def buy(mint, idempotency_key, pool_id=None, manual=False):
    if not _enabled():
        raise LiveExecutionError("Raydium live trading is disabled")
    if manual:
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        if not isinstance(mint, str) or not 32 <= len(mint) <= 44 or any(ch not in alphabet for ch in mint):
            raise LiveExecutionError("Invalid Solana mint address")
    elif not _is_tradable_mint(mint):
        raise LiveExecutionError("Token mint is not permitted for this live strategy")
    if not manual and not _is_jupiter_mint(mint):
        if not pool_id:
            raise LiveExecutionError("LaunchLab pool id is required for native live execution")
        return launchlab_buy(mint, pool_id, idempotency_key)
    with LOCK:
        signer = _wallet_keypair()
        address = str(signer.pubkey())
        state = _state()
        if state.get("position") is not None:
            raise LiveExecutionError("A live position is already open")
        if idempotency_key in state["completed"]:
            raise LiveExecutionError("Duplicate live buy blocked")
        today = datetime.now(timezone.utc).date().isoformat()
        if state["day"] != today:
            state.update({"day": today, "spent_sol": 0.0})
        sol_price = _sol_usd()
        buy_lamports = int((MAX_TRADE_USD / sol_price) * LAMPORTS)
        buy_sol = buy_lamports / LAMPORTS
        balance = _wallet_sol(address)
        if balance < buy_sol + SOL_FEE_RESERVE:
            raise LiveExecutionError("Wallet balance would breach the 0.02 SOL fee reserve")
        if float(state["spent_sol"]) + buy_sol > MAX_DAILY_SPEND_SOL:
            raise LiveExecutionError("Daily 0.10 SOL buy cap reached")
        if manual:
            return _pumpportal_manual_buy(
                mint, idempotency_key, signer, address, buy_sol, buy_lamports
            )
        # Recheck the exact buy output can be routed back to SOL before signing.
        order = _quote(SOL_MINT, mint, buy_lamports, address)
        token_out = int(order.get("outAmount", "0"))
        if token_out <= 0 or not order.get("routePlan") or not order.get("transaction"):
            raise LiveExecutionError("No executable buy route; no transaction submitted")
        reverse = _quote(mint, SOL_MINT, token_out)
        sell_out = int(reverse.get("outAmount", "0"))
        if sell_out <= 0 or not reverse.get("routePlan"):
            raise LiveExecutionError("No sell route for expected tokens; buy blocked")
        if sell_out < int(buy_lamports * 0.85):
            raise LiveExecutionError("Quoted round-trip loss exceeds 15%; buy blocked")
        result = _execute_order(order, signer, idempotency_key, "buy", mint, token_out)
        # Verify token balance after confirmed execution before recording position.
        balance_raw = _token_balance_raw(address, mint)
        if balance_raw <= 0:
            state = _state()
            state["pending"] = {"id": idempotency_key, "action": "buy_balance_unverified",
                                "mint": mint, "signature": result["signature"]}
            _save(state)
            raise LiveExecutionError("Buy confirmed but token balance is unverified; trading halted")
        state = _state(allow_pending=True)
        state["spent_sol"] = round(float(state["spent_sol"]) + buy_sol, 9)
        state["position"] = {"mint": mint, "token_amount_raw": str(balance_raw),
                             "entry_sol": buy_sol, "entry_signature": result["signature"],
                             "opened_at": datetime.now(timezone.utc).isoformat(),
                             "route_type": "jupiter",
                             "accounting_status": "pending"}
        _save(state)
        record_confirmed_transaction(state, result["signature"], address, mint, "buy")
        state["pending"] = None
        state["completed"].append(idempotency_key)
        state["completed"] = state["completed"][-1000:]
        _save(state)
        return {"status": "confirmed", "signature": result["signature"],
                "token_amount_raw": str(balance_raw), "entry_sol": buy_sol}



def _pumpportal_manual_sell(mint, idempotency_key, signer, address, amount):
    """Build and send a full-balance Pump.fun/PumpSwap sell through PumpPortal Local API."""
    endpoint = "https://pumpportal.fun/api/trade-local"
    payload = {
        "publicKey": address,
        "action": "sell",
        "mint": mint,
        "amount": "100%",
        "denominatedInSol": "false",
        "slippage": 15,
        "priorityFee": 0.00001,
        "pool": "auto",
    }
    try:
        response = requests.post(endpoint, json=payload,
                                 headers={"Content-Type": "application/json"},
                                 timeout=25)
    except requests.RequestException as exc:
        raise LivePreSubmitError("PumpPortal transaction build request failed; no transaction submitted") from exc
    if response.status_code != 200 or not response.content:
        detail = response.text[:160] if response.text else response.reason
        raise LivePreSubmitError(f"PumpPortal could not build sell transaction: {detail}")
    try:
        unsigned = VersionedTransaction.from_bytes(response.content)
        signed = VersionedTransaction(unsigned.message, [signer])
        signed_b64 = base64.b64encode(bytes(signed)).decode("ascii")
    except Exception as exc:
        raise LivePreSubmitError("PumpPortal returned an unsupported or invalid transaction") from exc

    state = _state()
    state["pending"] = {
        "id": idempotency_key, "action": "pumpportal_manual_sell",
        "mint": mint, "amount_raw": str(amount),
        "wallet_address": address,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "venue": "pumpportal_auto",
    }
    _save(state)
    try:
        signature = _rpc("sendTransaction", [
            signed_b64,
            {"encoding": "base64", "skipPreflight": False,
             "preflightCommitment": "confirmed", "maxRetries": 3},
        ])
        if not isinstance(signature, str) or len(signature) < 32:
            raise LiveExecutionError("Solana RPC returned no valid transaction signature")
        state = _state(allow_pending=True)
        state["pending"]["signature"] = signature
        _save(state)
        deadline = time.time() + 35
        confirmed = False
        while time.time() < deadline:
            status_result = _rpc("getSignatureStatuses", [[signature], {"searchTransactionHistory": True}])
            rows = status_result.get("value") or []
            status = rows[0] if rows else None
            if status and status.get("err") is not None:
                raise LiveExecutionError("PumpPortal sell transaction failed on-chain")
            if status and status.get("confirmationStatus") in ("confirmed", "finalized"):
                confirmed = True
                break
            time.sleep(1)
        if not confirmed:
            raise LiveExecutionError("PumpPortal sell submitted; confirmation pending and trading locked")
    except LiveExecutionError:
        raise
    except Exception as exc:
        raise LiveExecutionError("PumpPortal sell submission outcome is ambiguous; trading locked for reconciliation") from exc

    remaining = _token_balance_raw(address, mint)
    if remaining != 0:
        state = _state(allow_pending=True)
        state["pending"] = {
            "id": idempotency_key, "action": "pumpportal_sell_balance_nonzero",
            "mint": mint, "signature": signature, "remaining_raw": str(remaining),
            "venue": "pumpportal_auto",
        }
        _save(state)
        raise LiveExecutionError("PumpPortal sell confirmed but tokens remain; trading halted")
    state = _state(allow_pending=True)
    record_confirmed_transaction(state, signature, address, mint, "sell")
    state["pending"] = None
    if isinstance(state.get("position"), dict) and state["position"].get("mint") == mint:
        state["position"] = None
    state.setdefault("completed", []).append(idempotency_key)
    state["completed"] = state["completed"][-1000:]
    state["last_exit_signature"] = signature
    _save(state)
    return {"status": "confirmed", "signature": signature,
            "token_amount_raw": str(amount), "venue": "pumpportal_auto"}



def sell(mint, idempotency_key, pool_id=None, manual=False):
    if not _enabled():
        raise LiveExecutionError("Raydium live trading is disabled")
    if manual:
        alphabet = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"
        if not isinstance(mint, str) or not 32 <= len(mint) <= 44 or any(ch not in alphabet for ch in mint):
            raise LiveExecutionError("Invalid Solana mint address")
        with LOCK:
            signer = _wallet_keypair()
            address = str(signer.pubkey())
            state = _state()
            position = state.get("position")
            # Manual SELL is scoped to the exact requested mint and wallet balance.
            # Preserve any separately tracked position; never overwrite it here.
            if idempotency_key in state["completed"]:
                raise LiveExecutionError("Duplicate live sell blocked")
            amount = _token_balance_raw(address, mint)
            if amount <= 0:
                raise LiveExecutionError("Configured wallet has zero token balance for this mint")
            return _pumpportal_manual_sell(mint, idempotency_key, signer, address, amount)
    tracked = _state(allow_pending=True).get("position")
    tracked_jupiter_position = (
        isinstance(tracked, dict) and tracked.get("mint") == mint
        and tracked.get("route_type") == "jupiter"
    )
    if not _is_jupiter_mint(mint) and not tracked_jupiter_position:
        if not pool_id:
            raise LiveExecutionError("LaunchLab pool id is required for native live execution")
        return launchlab_sell(mint, pool_id, idempotency_key)
    if not _is_tradable_mint(mint) and not tracked_jupiter_position:
        raise LiveExecutionError("Token mint is not permitted for this live strategy")
    with LOCK:
        signer = _wallet_keypair()
        address = str(signer.pubkey())
        state = _state()
        position = state.get("position")
        if not position or position.get("mint") != mint:
            raise LiveExecutionError("No matching live position to sell")
        if idempotency_key in state["completed"]:
            raise LiveExecutionError("Duplicate live sell blocked")
        amount = _token_balance_raw(address, mint)
        if amount <= 0:
            raise LiveExecutionError("Live token balance is zero; reconcile position before selling")
        order = _quote(mint, SOL_MINT, amount, address)
        if int(order.get("outAmount", "0")) <= 0 or not order.get("routePlan") or not order.get("transaction"):
            raise LiveExecutionError("No executable full-position sell route; position remains open")
        result = _execute_order(order, signer, idempotency_key, "sell", mint, amount)
        remaining = _token_balance_raw(address, mint)
        if remaining != 0:
            state = _state()
            state["pending"] = {"id": idempotency_key, "action": "sell_balance_nonzero",
                                "mint": mint, "signature": result["signature"],
                                "remaining_raw": str(remaining)}
            _save(state)
            raise LiveExecutionError("Sell confirmed but tokens remain; trading halted")
        state = _state(allow_pending=True)
        record_confirmed_transaction(state, result["signature"], address, mint, "sell")
        state["pending"] = None
        state["position"] = None
        state["completed"].append(idempotency_key)
        state["completed"] = state["completed"][-1000:]
        state["last_exit_signature"] = result["signature"]
        _save(state)
        return {"status": "confirmed", "signature": result["signature"]}


def get_position():
    if not _enabled():
        return None
    with LOCK:
        return _state().get("position")

LEGACY_JUP_MINT = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"


def close_legacy_jup_position(idempotency_key):
    """One-shot, exact-mint manual close for the previously tracked JUP position."""
    if not _enabled():
        raise LiveExecutionError("Raydium live trading is disabled")
    with LOCK:
        signer = _wallet_keypair()
        address = str(signer.pubkey())
        state = _state(allow_pending=True)
        if state.get("pending") is not None:
            raise LiveExecutionError("An unresolved transaction exists; JUP close not submitted")
        position = state.get("position")
        if not isinstance(position, dict) or position.get("mint") != LEGACY_JUP_MINT:
            if idempotency_key in state.get("completed", []) and position is None:
                return {"status": "already_closed"}
            raise LiveExecutionError("Tracked position is not the exact legacy JUP mint")
        if idempotency_key in state.get("completed", []):
            raise LiveExecutionError("JUP close idempotency key already used")
        amount = _token_balance_raw(address, LEGACY_JUP_MINT)
        if amount <= 0:
            state["position"] = None
            state.setdefault("completed", []).append(idempotency_key)
            state["completed"] = state["completed"][-1000:]
            _save(state)
            return {"status": "already_empty"}
        order = _quote(LEGACY_JUP_MINT, SOL_MINT, amount, address)
        if (int(order.get("outAmount", "0")) <= 0
                or not order.get("routePlan") or not order.get("transaction")):
            raise LiveExecutionError("No executable full-position JUP sell route; position remains open")
        result = _execute_order(
            order, signer, idempotency_key, "manual_close_jup", LEGACY_JUP_MINT, amount
        )
        remaining = _token_balance_raw(address, LEGACY_JUP_MINT)
        if remaining != 0:
            state = _state(allow_pending=True)
            if isinstance(state.get("pending"), dict):
                state["pending"]["remaining_raw"] = str(remaining)
                _save(state)
            raise LiveExecutionError("JUP sell confirmed but tokens remain; trading halted")
        state = _state(allow_pending=True)
        pending = state.get("pending")
        tracked = state.get("position")
        if (not isinstance(pending, dict)
                or pending.get("id") != idempotency_key
                or pending.get("signature") != result.get("signature")
                or not isinstance(tracked, dict)
                or tracked.get("mint") != LEGACY_JUP_MINT):
            raise LiveExecutionError("JUP close state changed after execution; reconciliation required")
        state["pending"] = None
        state["position"] = None
        state.setdefault("completed", []).append(idempotency_key)
        state["completed"] = state["completed"][-1000:]
        state["last_exit_signature"] = result["signature"]
        _save(state)
        return {"status": "confirmed", "signature": result["signature"]}
