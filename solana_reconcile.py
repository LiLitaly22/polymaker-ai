"""Read-only Solana reconciliation for the recorded Pump.fun position.

This module never signs, submits, retries, or mutates trading state. It reports
only evidence needed to distinguish a recorded position from a confirmed exit.
"""
from __future__ import annotations

import json
import os
import re
from pathlib import Path
from datetime import datetime, timezone

import requests

ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
PUMP_FUN_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"


class ReconciliationError(RuntimeError):
    """Raised when safe, read-only reconciliation cannot be completed."""


def _rpc(session, endpoint: str, method: str, params: list):
    try:
        response = session.post(
            endpoint,
            json={"jsonrpc": "2.0", "id": 1, "method": method, "params": params},
            timeout=20,
        )
        response.raise_for_status()
        payload = response.json()
    except Exception as exc:
        # Do not echo exception text: request exceptions can contain the RPC URL.
        raise ReconciliationError("Solana RPC request failed: " + method) from exc
    if not isinstance(payload, dict) or payload.get("error"):
        raise ReconciliationError("Solana RPC returned an error: " + method)
    return payload.get("result")


def _read_json(path: str) -> dict:
    try:
        value = json.loads(Path(path).read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {}
    except Exception as exc:
        raise ReconciliationError("A reconciliation state file is unreadable") from exc
    if not isinstance(value, dict):
        raise ReconciliationError("A reconciliation state file is invalid")
    return value


def _amount_for_owner_mint(rows, owner: str, mint: str) -> int:
    total = 0
    for row in rows or []:
        if row.get("owner") != owner or row.get("mint") != mint:
            continue
        amount = (row.get("uiTokenAmount") or {}).get("amount", "0")
        try:
            total += int(amount)
        except (TypeError, ValueError) as exc:
            raise ReconciliationError("Token balance data was malformed") from exc
    return total


def _confirmed_status(session, endpoint: str, signature: str) -> bool:
    result = _rpc(
        session, endpoint, "getSignatureStatuses",
        [[signature], {"searchTransactionHistory": True}],
    ) or {}
    values = result.get("value") or []
    status = values[0] if values else None
    return bool(
        status
        and status.get("err") is None
        and status.get("confirmationStatus") in ("confirmed", "finalized")
    )


# Discriminators from Pump.fun's published bonding-curve IDL. Invoking the
# program alone is not evidence of a sale: buys and admin calls use it too.
PUMP_FUN_SELL_DISCRIMINATORS = {
    bytes([51, 230, 133, 164, 1, 127, 131, 173]),  # sell
    bytes([93, 246, 130, 60, 231, 233, 64, 178]),  # sell_v2
    bytes([28, 146, 222, 119, 38, 196, 105, 213]),  # sell_v3
}
BASE58_ALPHABET = "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz"

def _base58_decode(value: str):
    if not isinstance(value, str) or not value:
        return None
    number = 0
    try:
        for character in value:
            number = number * 58 + BASE58_ALPHABET.index(character)
    except ValueError:
        return None
    decoded = number.to_bytes((number.bit_length() + 7) // 8, "big") if number else b""
    leading_zeroes = len(value) - len(value.lstrip("1"))
    return (bytes([0]) * leading_zeroes) + decoded

def _is_pumpfun_sell_instruction(instruction: dict, program_id: str,
                                mint: str, keys: list) -> bool:
    if instruction.get("programId") != program_id:
        return False
    # Require this exact position mint to be one of the instruction accounts;
    # a different Pump.fun sell elsewhere in the same transaction is not enough.
    accounts = instruction.get("accounts") or []
    account_keys = set()
    for account in accounts:
        if isinstance(account, int) and 0 <= account < len(keys):
            item = keys[account]
            account_keys.add(item.get("pubkey") if isinstance(item, dict) else item)
        elif isinstance(account, str):
            account_keys.add(account)
    if mint not in account_keys:
        return False
    parsed = instruction.get("parsed")
    if isinstance(parsed, dict):
        parsed_type = parsed.get("type")
        if isinstance(parsed_type, str):
            return parsed_type.lower() in ("sell", "sell_v2", "sell_v3")
    data = _base58_decode(instruction.get("data"))
    return bool(data and data[:8] in PUMP_FUN_SELL_DISCRIMINATORS)


def _has_program_instruction(tx: dict, program_id: str, mint: str) -> bool:
    message = ((tx.get("transaction") or {}).get("message") or {})
    keys = message.get("accountKeys") or []

    def key_at(index):
        if not isinstance(index, int) or index < 0 or index >= len(keys):
            return None
        item = keys[index]
        return item.get("pubkey") if isinstance(item, dict) else item

    instructions = list(message.get("instructions") or [])
    for group in (tx.get("meta") or {}).get("innerInstructions") or []:
        instructions.extend(group.get("instructions") or [])
    for instruction in instructions:
        program = instruction.get("programId") or key_at(instruction.get("programIdIndex"))
        if program == program_id and _is_pumpfun_sell_instruction(
            dict(instruction, programId=program), program_id, mint, keys
        ):
            return True
    return False
def _transaction_balance_delta(session, endpoint: str, signature: str,
                               owner: str, mint: str, program_id: str):
    tx = _rpc(
        session, endpoint, "getTransaction",
        [signature, {"encoding": "jsonParsed",
                     "maxSupportedTransactionVersion": 0,
                     "commitment": "confirmed"}],
    )
    if tx is None:
        return None
    meta = tx.get("meta") or {}
    if meta.get("err") is not None:
        return {"successful": False, "pre": 0, "post": 0, "fee_lamports": None}
    pre = _amount_for_owner_mint(meta.get("preTokenBalances"), owner, mint)
    post = _amount_for_owner_mint(meta.get("postTokenBalances"), owner, mint)
    return {
        "successful": True,
        "pre": pre,
        "post": post,
        "fee_lamports": meta.get("fee"),
        "pumpfun_instruction": _has_program_instruction(tx, program_id, mint),
    }


def reconcile_position(*, session=None, env=None) -> dict:
    """Inspect the recorded position and chain; never write or clear state."""
    session = requests if session is None else session
    env = os.environ if env is None else env
    endpoint = str(env.get("SOLANA_RPC_URL", "")).strip()
    owner = str(env.get("PUMP_FUN_WALLET_ADDRESS", "")).strip()
    state_path = str(env.get(
        "PUMP_FUN_LIVE_STRATEGY_STATE_PATH",
        "/data/pumpfun_live_strategy_state.json",
    ))
    execution_path = str(env.get(
        "PUMP_FUN_LIVE_STATE_PATH", "/data/pumpfun_live_state.json"
    ))
    if not endpoint.startswith("https://"):
        raise ReconciliationError("A read-only HTTPS Solana RPC endpoint is required")
    if not ADDRESS_RE.fullmatch(owner):
        raise ReconciliationError("A valid public Pump.fun wallet address is required")
    program_id = str(env.get("PUMP_FUN_PROGRAM_ID", PUMP_FUN_PROGRAM_ID)).strip()
    if not ADDRESS_RE.fullmatch(program_id):
        raise ReconciliationError("PUMP_FUN_PROGRAM_ID must identify the Pump.fun program")

    strategy = _read_json(state_path)
    execution = _read_json(execution_path)
    position = strategy.get("position")
    if position is None:
        return {
            "position_recorded_open": False,
            "strategy_pending": strategy.get("pending") is not None,
            "execution_pending_count": len(execution.get("pending") or {}),
            "on_chain_reconciliation_complete": False,
            "confirmed_exit": False,
            "position_state_cleared": True,
            "state_mutated": False,
            "reason": "No recorded strategy position was present",
        }
    if not isinstance(position, dict):
        raise ReconciliationError("Recorded position data is invalid")
    mint = position.get("mint")
    if not isinstance(mint, str) or not ADDRESS_RE.fullmatch(mint):
        raise ReconciliationError("Recorded position mint is missing or invalid")

    accounts = _rpc(
        session, endpoint, "getTokenAccountsByOwner",
        [owner, {"mint": mint},
         {"encoding": "jsonParsed", "commitment": "confirmed"}],
    ) or {}
    account_rows = accounts.get("value") or []
    current_raw = 0
    for account in account_rows:
        parsed = (((account.get("account") or {}).get("data") or {})
                  .get("parsed") or {}).get("info") or {}
        amount = (parsed.get("tokenAmount") or {}).get("amount", "0")
        try:
            current_raw += int(amount)
        except (TypeError, ValueError) as exc:
            raise ReconciliationError("Current token balance was malformed") from exc

    signature_result = _rpc(
        session, endpoint, "getSignaturesForAddress",
        [owner, {"limit": 100, "commitment": "confirmed"}],
    ) or []
    signatures = []
    for item in signature_result:
        sig = item.get("signature")
        if isinstance(sig, str) and sig:
            signatures.append((sig, item.get("blockTime")))
    exact_signatures = [
        position.get("buy_signature"),
        (strategy.get("last_exit") or {}).get("signature"),
    ]
    for item in (execution.get("pending") or {}).values():
        if isinstance(item, dict):
            exact_signatures.append(item.get("signature"))
    known = {sig for sig, _ in signatures}
    for sig in exact_signatures:
        if isinstance(sig, str) and sig and sig not in known:
            signatures.append((sig, None))
            known.add(sig)

    entry_time = position.get("entry_time")
    entry_epoch = None
    if isinstance(entry_time, str):
        try:
            entry_epoch = datetime.fromisoformat(
                entry_time.replace("Z", "+00:00")
            ).timestamp()
        except ValueError:
            entry_epoch = None

    # Without a parseable entry timestamp and a confirmed recorded buy, a
    # historical sell could belong to an earlier unrelated position.
    history_incomplete = len(signature_result) >= 100 or entry_epoch is None
    examined = 0
    confirmed_sell_count = 0
    confirmed_full_exit_sell_count = 0
    confirmed_token_decrease_count = 0
    confirmed_buy = False
    sell_fee_lamports = []
    missing_transactions = 0
    for signature, block_time in signatures:
        if entry_epoch is not None and block_time is not None:
            if block_time < entry_epoch - 60:
                continue
        tx = _transaction_balance_delta(
            session, endpoint, signature, owner, mint, program_id
        )
        if tx is None:
            missing_transactions += 1
            continue
        examined += 1
        if not tx["successful"]:
            continue
        is_confirmed = _confirmed_status(session, endpoint, signature)
        if not is_confirmed:
            continue
        if signature == position.get("buy_signature") and tx["post"] > tx["pre"]:
            confirmed_buy = True
        if tx["pre"] > tx["post"]:
            confirmed_token_decrease_count += 1
            if tx["pumpfun_instruction"]:
                confirmed_sell_count += 1
                if tx["post"] == 0:
                    confirmed_full_exit_sell_count += 1
                if tx["fee_lamports"] is not None:
                    sell_fee_lamports.append(int(tx["fee_lamports"]))

    confirmed_exit = (
        current_raw == 0
        and confirmed_buy
        and confirmed_full_exit_sell_count > 0
        and not history_incomplete
        and missing_transactions == 0
    )
    return {
        "position_recorded_open": True,
        "current_token_amount_raw": str(current_raw),
        "current_token_balance_nonzero": current_raw > 0,
        "confirmed_buy_found": confirmed_buy,
        "successful_confirmed_sell_transactions": confirmed_sell_count,
        "confirmed_full_exit_sell_transactions": confirmed_full_exit_sell_count,
        "confirmed_token_decrease_transactions": confirmed_token_decrease_count,
        "sell_transaction_fees_lamports": sell_fee_lamports,
        "transactions_examined": examined,
        "transactions_unavailable": missing_transactions,
        "signature_history_window_incomplete": history_incomplete,
        "strategy_pending": strategy.get("pending") is not None,
        "execution_pending_count": len(execution.get("pending") or {}),
        "on_chain_reconciliation_complete": (
            not history_incomplete and missing_transactions == 0
        ),
        "confirmed_exit": confirmed_exit,
        "position_state_cleared": False,
        "state_mutated": False,
    }


def main() -> int:
    try:
        result = reconcile_position()
    except ReconciliationError as exc:
        print(json.dumps({"reconciled": False, "error": str(exc)}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
