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


def _settings():
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat_id = os.environ.get("TELEGRAM_ALLOWED_CHAT_ID", "").strip()
    if not token or not chat_id or not chat_id.lstrip("-").isdigit():
        raise RuntimeError("Telegram token or allowed chat ID is not configured")
    return token, chat_id


def _call(token, method, payload=None, timeout=15):
    response = requests.post(_API.format(token=token, method=method),
                             json=payload or {}, timeout=timeout)
    try:
        data = response.json()
    except ValueError:
        data = {}
    if not response.ok or not data.get("ok"):
        # Keep the bot token and request URL out of logs; Telegram's description
        # and HTTP status are enough to distinguish 401, 409, 429 and API failures.
        description = str(data.get("description") or "Telegram API request failed")
        raise RuntimeError(
            f"Telegram {method} failed: HTTP {response.status_code}: {description[:180]}"
        )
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
               "Send BUY <mint> or SELL <mint>.\n"
               "Only your authorized chat can issue commands.\n"
               "Trade cap: $3 per buy; daily cap: 0.10 SOL; fee reserve: 0.02 SOL.\n"
               "No automatic trades.")
        return
    if text.lower() == "/status":
        ready = live_adapter.readiness()
        state = live_adapter._state(allow_pending=True)
        position = state.get("position")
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
               f"{position_line}\\n"
               "No trade is submitted by /status.")
        return
    parts = text.split()
    if not parts or parts[0].upper() not in {"BUY", "SELL"}:
        _reply(token, chat_id, "Send BUY <mint>, SELL <mint>, or SELL to close the currently tracked position.")
        return
    action = parts[0].lower()
    if len(parts) == 1 and action == "sell":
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
        _reply(token, chat_id, "Use BUY <mint> or SELL <mint>. Bare SELL closes the currently tracked position.")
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
            detail = str(exc)[:240]
            print("TELEGRAM POLLING ERROR:", detail or type(exc).__name__, flush=True)
            # Telegram returns 409 when another getUpdates consumer is active and
            # 429 when rate limited. Back off instead of hammering the API.
            delay = 30 if ("HTTP 409" in detail or "HTTP 429" in detail) else 10
            time.sleep(delay)


def start():
    if not os.environ.get("TELEGRAM_BOT_TOKEN", "").strip():
        print("TELEGRAM CONTROL DISABLED: token missing", flush=True)
        return None
    thread = threading.Thread(target=poll_forever, name="telegram-manual-control", daemon=True)
    thread.start()
    print("TELEGRAM MANUAL CONTROL STARTED:", bool(thread.is_alive()), flush=True)
    return thread
