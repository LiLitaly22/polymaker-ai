"""Authenticated Telegram command control for manual-only PolyMaker trading."""
from __future__ import annotations

import os
import re
import threading
import time
import uuid
from pathlib import Path

import requests

import raydium_live as live_adapter

_API = "https://api.telegram.org/bot{token}/{method}"
_MINT_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
_STOP = threading.Event()
_SELECTED_MINT_PATH = Path(os.environ.get("PACMAN_SELECTED_MINT_PATH", "/data/pacman_selected_mint.txt"))


def _selected_mint():
    try:
        mint = _SELECTED_MINT_PATH.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return None
    if not _MINT_RE.fullmatch(mint):
        raise RuntimeError("Saved PAC-MAN mint is invalid; select it again with /mint <address>")
    return mint


def _save_selected_mint(mint):
    if not isinstance(mint, str) or not _MINT_RE.fullmatch(mint):
        raise ValueError("Invalid Solana mint address")
    # Do not switch the selected coin while a position or unresolved transaction exists.
    state = live_adapter._state(allow_pending=True)
    if state.get("pending") is not None:
        raise RuntimeError("An unresolved transaction exists; reconcile it before changing mint")
    if state.get("position") is not None:
        raise RuntimeError("A position is still open; SELL it and verify closure before changing mint")
    _SELECTED_MINT_PATH.parent.mkdir(parents=True, exist_ok=True)
    temp_path = _SELECTED_MINT_PATH.with_name(_SELECTED_MINT_PATH.name + ".tmp")
    temp_path.write_text(mint, encoding="utf-8")
    temp_path.replace(_SELECTED_MINT_PATH)


def _settings():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    if not token or not chat_id or not chat_id.lstrip("-").isdigit():
        raise RuntimeError("Telegram token or allowed chat ID is not configured")
    return token, chat_id


def _call(token, method, payload=None, timeout=15):
    response = requests.post(_API.format(token=token, method=method),
                             json=payload or {}, timeout=timeout)
    response.raise_for_status()
    data = response.json()
    if not data.get("ok"):
        raise RuntimeError("Telegram API request failed")
    return data.get("result")


def _reply(token, chat_id, message):
    _call(token, "sendMessage", {"chat_id": chat_id, "text": message})


def handle_message(token, allowed_chat_id, message):
    chat = message.get("chat") or {}
    chat_id = str(chat.get("id", ""))
    if chat_id != allowed_chat_id:
        if chat_id:
            _reply(token, chat_id, "Unauthorized. This bot is private.")
        return
    text = str(message.get("text", "")).strip()
    if text in ("/start", "/help"):
        _reply(token, chat_id,
               "PolyMaker manual control is online.\n"
               "Set coin with /mint <address>, then send BUY.\n               Send SELL to close the tracked position.\n"
               "Only your authorized chat can issue commands.\n"
               "Trade cap: $3 per buy; daily cap: 0.10 SOL; fee reserve: 0.02 SOL.\n"
               "No automatic trades.")
        return
    if text.lower() == "/wallet-check":
        try:
            signer = live_adapter._wallet_keypair()
            signer_address = str(signer.pubkey())
            configured_address = (os.environ.get("RAYDIUM_WALLET_ADDRESS")
                                  or os.environ.get("PUMP_FUN_WALLET_ADDRESS", "")).strip()
            matches = signer_address == configured_address
            _reply(token, chat_id,
                   "Wallet identity check (no trade submitted)\\n"
                   f"Signer public address: {signer_address}\\n"
                   f"Configured address matches signer: {matches}")
        except Exception as exc:
            _reply(token, chat_id,
                   f"Wallet identity check failed: {str(exc)[:180]}")
        return
    if text.lower().startswith("/mint"):
        parts = text.split()
        if len(parts) != 2 or not _MINT_RE.fullmatch(parts[1]):
            _reply(token, chat_id, "Use /mint <valid Solana mint address>.")
            return
        try:
            _save_selected_mint(parts[1])
            _reply(token, chat_id, f"PAC-MAN selected mint saved: {parts[1]}\\nSend BUY when ready. No trade was submitted.")
        except Exception as exc:
            _reply(token, chat_id, f"Mint change blocked: {str(exc)[:220]}")
        return
    if text.lower() == "/status":
        ready = live_adapter.readiness()
        state = live_adapter._state(allow_pending=True)
        position = state.get("position")
        selected = _selected_mint()
        selected_line = f"Selected mint: {selected}" if selected else "Selected mint: none (send /mint <address>)"
        position_line = "Open position: none"
        if isinstance(position, dict) and position.get("mint"):
            mint = position["mint"]
            try:
                signer = live_adapter._wallet_keypair()
                actual_raw = live_adapter._token_balance_raw(str(signer.pubkey()), mint)
                if actual_raw <= 0 and state.get("pending") is None:
                    # Clear only after the configured wallet confirms zero token balance.
                    state["position"] = None
                    live_adapter._save(state)
                    position_line = "Saved position: stale entry cleared; wallet token balance is zero"
                elif actual_raw > 0:
                    position_line = (f"Wallet token balance: {actual_raw} raw units\\n"
                                     f"Tracked mint: {mint}\\n"
                                     "Entry transaction: not verified by /status")
                else:
                    position_line = (f"Tracked mint: {mint}\\n"
                                     "Wallet token balance: zero; pending transaction prevents cleanup")
            except Exception as exc:
                position_line = (f"Tracked mint: {mint}\\n"
                                 f"Wallet balance check unavailable ({type(exc).__name__}); no state changed")
        _reply(token, chat_id,
               "Manual-only status\\n"
               f"Live ready: {bool(ready.get('ready'))}\\n"
               f"Pending transaction: {state.get('pending') is not None}\\n"
               f"{selected_line}\\n"
               f"{position_line}\\n"
               "No trade is submitted by /status.")
        return
    parts = text.split()
    if not parts or parts[0].upper() not in {"BUY", "SELL"}:
        _reply(token, chat_id, "Use /mint <address>, then BUY; use SELL to close the tracked position.")
        return
    action = parts[0].lower()
    if len(parts) == 1 and action == "buy":
        try:
            mint = _selected_mint()
        except Exception as exc:
            _reply(token, chat_id, f"BUY blocked: {str(exc)[:220]}")
            return
        if not mint:
            _reply(token, chat_id, "BUY blocked: no mint selected. Send /mint <address> first.")
            return
    elif len(parts) == 1 and action == "sell":
        try:
            position = live_adapter.get_position()
            mint = position.get("mint") if isinstance(position, dict) else None
            if not isinstance(mint, str) or not _MINT_RE.fullmatch(mint):
                _reply(token, chat_id, "SELL blocked: PAC-MAN has no valid tracked open position. Send SELL <mint> only if that exact token is in the configured wallet.")
                return
        except Exception as exc:
            _reply(token, chat_id, f"SELL blocked: could not read tracked position ({type(exc).__name__}).")
            return
    elif len(parts) == 2 and _MINT_RE.fullmatch(parts[1]):
        mint = parts[1]
    else:
        _reply(token, chat_id, "Use /mint <address>, BUY, or SELL. Explicit BUY <mint>/SELL <mint> remain supported.")
        return
    request_id = f"telegram-{action}-{uuid.uuid4().hex}"
    try:
        if action == "buy":
            result = live_adapter.buy(mint, request_id, manual=True)
        else:
            result = live_adapter.sell(mint, request_id, manual=True)
        _reply(token, chat_id,
               f"{action.upper()} {result.get('status', 'submitted')}\n"
               f"Mint: {mint}\nSignature: {result.get('signature', 'unavailable')}")
    except Exception as exc:
        _reply(token, chat_id, f"{action.upper()} blocked/failed for {mint}: {str(exc)[:220]}")


def poll_forever():
    token, allowed_chat_id = _settings()
    # Long polling and webhooks cannot run simultaneously. Do not silently replace
    # a webhook that may belong to another integration.
    info = _call(token, "getWebhookInfo")
    if (info or {}).get("url"):
        raise RuntimeError("Telegram webhook is already set; remove or migrate it before polling")
    offset_path = Path(os.environ.get("TELEGRAM_UPDATE_OFFSET_PATH", "/data/telegram_update_offset.txt"))
    try:
        offset = int(offset_path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        offset = None
    _reply(token, allowed_chat_id, "PolyMaker Telegram connected. Send /help for commands.")
    while not _STOP.is_set():
        try:
            payload = {"timeout": 30, "allowed_updates": ["message"]}
            if offset is not None:
                payload["offset"] = offset
            updates = _call(token, "getUpdates", payload, timeout=40) or []
            for update in updates:
                offset = int(update["update_id"]) + 1
                offset_path.parent.mkdir(parents=True, exist_ok=True)
                temp_path = offset_path.with_suffix(".tmp")
                temp_path.write_text(str(offset), encoding="utf-8")
                temp_path.replace(offset_path)
                message = update.get("message")
                if isinstance(message, dict):
                    try:
                        handle_message(token, allowed_chat_id, message)
                    except Exception as exc:
                        print("TELEGRAM COMMAND FAILED:", type(exc).__name__, flush=True)
        except Exception as exc:
            response = getattr(exc, "response", None)
            status_code = getattr(response, "status_code", None)
            # Telegram error bodies contain diagnostic text but never log the bot token or request URL.
            detail = ""
            if response is not None:
                try:
                    detail = str(response.text or "")[:240].replace("\\n", " ")
                except Exception:
                    detail = ""
            print("TELEGRAM POLLING ERROR:", type(exc).__name__,
                  "http_status=", status_code, "detail=", detail, flush=True)
            time.sleep(5)


def start():
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        print("TELEGRAM CONTROL DISABLED: token missing", flush=True)
        return None
    thread = threading.Thread(target=poll_forever, name="telegram-manual-control", daemon=True)
    thread.start()
    print("TELEGRAM MANUAL CONTROL STARTED:", bool(thread.is_alive()), flush=True)
    return thread
