"""Established-coin-only Jupiter strategy.

Only the explicitly listed, long-established Solana tokens are candidates.
SOL is the quote/fee asset, not a SOL-to-SOL swap candidate. No launch feed,
creator tracking, or automatic token discovery is used by this strategy.
"""
from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import requests

import raydium_live as live_adapter
from raydium_live import (
    readiness as live_readiness,
    buy as live_buy,
    sell as live_sell,
    get_position as get_live_position,
    LiveExecutionError,
)

JUPITER_ORDER_URL = "https://api.jup.ag/swap/v2/order"
SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_UNITS = 1_000_000
PAPER_BUY_USD = 0.50
TAKE_PROFIT_MULTIPLE = 1.30
STOP_LOSS_MULTIPLE = 0.85
MOMENTUM_SAMPLES_REQUIRED = 2
MOMENTUM_SAMPLE_SPACING_SECONDS = 5
MAX_PRICE_IMPACT_PCT = 5.0
MAX_ROUNDTRIP_LOSS_PCT = 15.0
SCAN_INTERVAL_SECONDS = 5
LOSS_STREAK_LIMIT = 3
LOSS_COOLDOWN_SECONDS = 60 * 60

# Bitcoin only. SOL is used only as the Solana network's quote/fee asset.
# Coinbase confirms this cbBTC mint is its official Solana wrapped-BTC asset.
ESTABLISHED_COINS = (
    {"symbol": "cbBTC", "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij"},
)

_SESSION = requests.Session()
_LOCK = threading.RLock()
_LAST_REQUEST = 0.0
_STOP = threading.Event()
_STARTED = False


class EstablishedStrategyError(RuntimeError):
    pass


def _headers():
    headers = {"Accept": "application/json"}
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    if key:
        headers["x-api-key"] = key
    return headers


def _quote(input_mint: str, output_mint: str, amount: int):
    global _LAST_REQUEST
    # Serialize quote requests to stay conservative with Jupiter rate limits.
    with _LOCK:
        delay = 2.05 - (time.monotonic() - _LAST_REQUEST)
        if delay > 0:
            time.sleep(delay)
        response = _SESSION.get(
            JUPITER_ORDER_URL,
            params={"inputMint": input_mint, "outputMint": output_mint,
                    "amount": str(int(amount)), "slippageBps": "500"},
            headers=_headers(), timeout=15,
        )
        _LAST_REQUEST = time.monotonic()
    response.raise_for_status()
    payload = response.json()
    if (not isinstance(payload, dict) or payload.get("errorCode")
            or payload.get("errorMessage")):
        raise EstablishedStrategyError("Jupiter quote unavailable")
    return payload


def _impact_pct(quote):
    if quote.get("priceImpact") is not None:
        return abs(float(quote["priceImpact"]))
    return abs(float(quote.get("priceImpactPct", "0"))) * 100.0


def _state_path():
    return Path(os.environ.get(
        "ESTABLISHED_COIN_STATE_PATH", "/data/established_coin_state.json"
    ))


def _load_state():
    path = _state_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"position": None, "cursor": 0, "history": [], "momentum": {}, "cooldown_until": 0}
    except (OSError, ValueError) as exc:
        raise EstablishedStrategyError("Established-coin state unreadable; halted") from exc
    if not isinstance(state, dict):
        raise EstablishedStrategyError("Established-coin state invalid; halted")
    state.setdefault("position", None)
    state.setdefault("cursor", 0)
    state.setdefault("history", [])
    state.setdefault("momentum", {})
    state.setdefault("cooldown_until", 0)
    if not isinstance(state["history"], list) or not isinstance(state["cursor"], int):
        raise EstablishedStrategyError("Established-coin state structure invalid; halted")
    if state["position"] is not None and not isinstance(state["position"], dict):
        raise EstablishedStrategyError("Established-coin position invalid; halted")
    return state


def _save_state(state):
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _screen_coin(coin):
    # Screen at the same USD notional as the live adapter's $1 trade cap.
    # The old fixed 0.001 SOL screen could be far smaller than the actual order
    # and fail to find a route even when the intended $1 order was routable.
    sol_usd_quote = _quote(SOL_MINT, USDC_MINT, LAMPORTS_PER_SOL)
    sol_usd_units = int(sol_usd_quote.get("outAmount", "0"))
    if sol_usd_units <= 0 or not sol_usd_quote.get("routePlan"):
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=sol_usd_route_unavailable", flush=True)
        return None
    sol_price_usd = sol_usd_units / USDC_UNITS
    amount = int((PAPER_BUY_USD / sol_price_usd) * LAMPORTS_PER_SOL)
    if amount <= 0:
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=invalid_usd_sized_amount", flush=True)
        return None
    buy_quote = _quote(SOL_MINT, coin["mint"], amount)
    token_out = int(buy_quote.get("outAmount", "0"))
    if token_out <= 0 or not buy_quote.get("routePlan"):
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=buy_route_unavailable", "amount_lamports=", amount, flush=True)
        return None
    sell_quote = _quote(coin["mint"], SOL_MINT, token_out)
    sol_out = int(sell_quote.get("outAmount", "0"))
    if sol_out <= 0 or not sell_quote.get("routePlan"):
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=sell_route_unavailable", flush=True)
        return None
    impact_pct = _impact_pct(sell_quote)
    if impact_pct > MAX_PRICE_IMPACT_PCT:
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=price_impact", "impact_pct=", round(impact_pct, 3), flush=True)
        return None
    loss_pct = max(0.0, (1.0 - sol_out / amount) * 100.0)
    if loss_pct > MAX_ROUNDTRIP_LOSS_PCT:
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=roundtrip_loss", "loss_pct=", round(loss_pct, 3), flush=True)
        return None
    # USD/token avoids false momentum signals caused by SOL/USD moving.
    price_proxy = ((amount / LAMPORTS_PER_SOL) * sol_price_usd) / token_out
    return {"token_amount_raw": token_out, "entry_lamports": amount,
            "roundtrip_loss_pct": loss_pct, "price_proxy": price_proxy}



def _momentum_confirmed(state, mint, price_proxy):
    now = int(time.time())
    samples = state.setdefault("momentum", {}).setdefault(mint, [])
    if samples and now - int(samples[-1]["at"]) < MOMENTUM_SAMPLE_SPACING_SECONDS:
        return False
    samples.append({"at": now, "price": float(price_proxy)})
    samples[:] = samples[-MOMENTUM_SAMPLES_REQUIRED:]
    # Retain the BTC momentum samples between scans.
    _save_state(state)
    if len(samples) < MOMENTUM_SAMPLES_REQUIRED:
        return False
    # price_proxy is USD per token, so it falls as the token price rises.
    # Confirm upward momentum using a lower proxy.
    return all(float(samples[i]["price"]) < float(samples[i - 1]["price"])
               for i in range(1, len(samples)))

def _clear_verified_stale_paper_position(state, position):
    """Clear only a paper record proven unrelated to any live wallet holding."""
    if position.get("live") is not False:
        return False
    mint = position.get("mint")
    if mint not in {coin["mint"] for coin in ESTABLISHED_COINS}:
        return False
    try:
        execution = live_adapter._state(allow_pending=True)
        if execution.get("pending") is not None or execution.get("position") is not None:
            return False
        signer = live_adapter._wallet_keypair()
        address = str(signer.pubkey())
        if live_adapter._token_balance_raw(address, mint) != 0:
            return False
        # Re-read both state files immediately before clearing the stale paper record.
        latest = _load_state()
        latest_position = latest.get("position")
        execution = live_adapter._state(allow_pending=True)
        if (not isinstance(latest_position, dict)
                or latest_position.get("live") is not False
                or latest_position.get("mint") != mint
                or execution.get("pending") is not None
                or execution.get("position") is not None
                or live_adapter._token_balance_raw(address, mint) != 0):
            return False
        latest["position"] = None
        _save_state(latest)
        print("ESTABLISHED COIN STALE PAPER POSITION CLEARED SAFELY:",
              position.get("symbol"), "live_position=false pending=false wallet_tokens=0",
              flush=True)
        state.clear()
        state.update(latest)
        return True
    except Exception as exc:
        print("ESTABLISHED COIN STALE PAPER RECONCILIATION DEFERRED:",
              type(exc).__name__, flush=True)
        return False


def scan_once():
    status = live_readiness()
    if status.get("enabled") and not status.get("ready"):
        print("ESTABLISHED COIN LIVE MODE BLOCKED:", status.get("reason", "preflight_failed"), flush=True)
        return {"position_open": False, "live_blocked": True}

    state = _load_state()
    position = state.get("position")
    if position and position.get("mint") not in {coin["mint"] for coin in ESTABLISHED_COINS}:
        print("NON-BITCOIN POSITION DETECTED; no trade submitted; manual reconciliation required",
              position.get("symbol"), flush=True)
        return {"position_open": True, "live_blocked": True, "reason": "non_bitcoin_position"}
    if status.get("enabled"):
        actual = get_live_position()
        if actual and (not position or actual.get("mint") != position.get("mint")):
            print("ESTABLISHED COIN LIVE/PAPER STATE MISMATCH; halted", flush=True)
            return {"position_open": True, "live_blocked": True, "reason": "state_mismatch"}
        if position and position.get("live") and not actual:
            print("ESTABLISHED COIN LIVE POSITION MISSING; halted for reconciliation", flush=True)
            return {"position_open": True, "live_blocked": True, "reason": "live_position_missing"}

    if position and status.get("enabled") and _clear_verified_stale_paper_position(state, position):
        position = None

    if position:
        try:
            quote = _quote(position["mint"], SOL_MINT, int(position["token_amount_raw"]))
            value = int(quote.get("outAmount", "0"))
            if value <= 0 or not quote.get("routePlan"):
                return {"position_open": True, "exit": False, "reason": "sell_quote_unavailable"}
            target = int(position["entry_lamports"] * TAKE_PROFIT_MULTIPLE)
            stop = int(position["entry_lamports"] * STOP_LOSS_MULTIPLE)
            exit_reason = ("take_profit_30_percent" if value >= target else
                           "stop_loss_15_percent" if value <= stop else None)
            if exit_reason:
                if position.get("live"):
                    result = live_sell(position["mint"], "established-sell:" + position["mint"] + ":" + str(position.get("opened_at", 0)))
                    print("ESTABLISHED COIN LIVE SELL CONFIRMED:", position["symbol"],
                          "signature=", result["signature"], flush=True)
                pnl = value - int(position["entry_lamports"])
                state["history"].append({
                    "symbol": position["symbol"], "mint": position["mint"],
                    "entry_lamports": int(position["entry_lamports"]),
                    "exit_lamports": value, "pnl_lamports": pnl,
                    "exit_reason": exit_reason,
                    "mode": "live" if position.get("live") else "paper",
                    "closed_at": int(time.time()),
                })
                state["history"] = state["history"][-500:]
                state["position"] = None
                recent_losses = 0
                for closed_trade in reversed(state["history"]):
                    if int(closed_trade.get("pnl_lamports", 0)) < 0:
                        recent_losses += 1
                    else:
                        break
                if recent_losses >= LOSS_STREAK_LIMIT:
                    state["cooldown_until"] = int(time.time()) + LOSS_COOLDOWN_SECONDS
                    print("ESTABLISHED COIN LOSS BRAKE:",
                          "consecutive_losses=", recent_losses,
                          "pause_seconds=", LOSS_COOLDOWN_SECONDS, flush=True)
                _save_state(state)
                return {"position_open": False, "exit": True,
                        "reason": exit_reason, "pnl_lamports": pnl}
            print("ESTABLISHED COIN POSITION:", position["symbol"],
                  "current_value_lamports=", value, "take_profit_lamports=", target, "stop_lamports=", stop, flush=True)
            return {"position_open": True, "exit": False, "reason": "holding"}
        except (KeyError, ValueError, TypeError, requests.RequestException, EstablishedStrategyError) as exc:
            print("ESTABLISHED COIN POSITION CHECK FAILED; held safely:", type(exc).__name__, flush=True)
            return {"position_open": True, "exit": False, "reason": "position_check_unavailable"}

    cooldown_until = int(state.get("cooldown_until", 0) or 0)
    now = int(time.time())
    if cooldown_until > now:
        return {"position_open": False, "entry": False,
                "reason": "loss_streak_cooldown",
                "cooldown_remaining_seconds": cooldown_until - now}
    if cooldown_until:
        state["cooldown_until"] = 0
        _save_state(state)

    # Strict BTC-only mode: no dynamic token discovery or non-BTC paper candidates.
    candidates = list(ESTABLISHED_COINS)
    start = state["cursor"] % len(candidates)
    ordered = candidates[start:] + candidates[:start]
    for offset, coin in enumerate(ordered):
        try:
            screened = _screen_coin(coin)
            if not screened:
                continue
            if not _momentum_confirmed(state, coin["mint"], screened["price_proxy"]):
                print("ESTABLISHED COIN WAITING FOR POSITIVE MOMENTUM:", coin["symbol"], flush=True)
                continue
            live_result = None
            if status.get("enabled"):
                if coin["mint"] not in {c["mint"] for c in ESTABLISHED_COINS}:
                    continue
                live_result = live_buy(coin["mint"], "established-buy:" + coin["mint"] + ":" + str(int(time.time())))
            entry_lamports = (
                int(round(float(live_result["entry_sol"]) * LAMPORTS_PER_SOL))
                if live_result else screened["entry_lamports"]
            )
            token_amount = (
                int(live_result["token_amount_raw"])
                if live_result else screened["token_amount_raw"]
            )
            state["position"] = {
                "symbol": coin["symbol"], "mint": coin["mint"],
                "token_amount_raw": token_amount,
                "entry_lamports": entry_lamports,
                "opened_at": int(time.time()), "live": bool(live_result),
                "entry_signature": live_result.get("signature") if live_result else None,
            }
            state["cursor"] = (start + offset + 1) % len(ESTABLISHED_COINS)
            _save_state(state)
            if live_result:
                print("ESTABLISHED COIN LIVE BUY CONFIRMED:", coin["symbol"],
                      "signature=", live_result["signature"], flush=True)
            else:
                print("ESTABLISHED COIN PAPER ENTRY:", coin["symbol"],
                      "exit_rule=30_percent_profit", flush=True)
            return {"position_open": True, "entry": True, "symbol": coin["symbol"]}
        except (KeyError, ValueError, TypeError, requests.RequestException, EstablishedStrategyError, LiveExecutionError) as exc:
            print("ESTABLISHED COIN CANDIDATE SKIPPED:", coin["symbol"],
                  "reason=", type(exc).__name__, str(exc)[:120], flush=True)
    state["cursor"] = (start + 1) % len(ESTABLISHED_COINS)
    _save_state(state)
    print("BITCOIN SCAN: no qualifying cbBTC route", flush=True)
    return {"position_open": False, "entry": False}


def _run():
    interval = max(5, min(int(os.environ.get(
        "ESTABLISHED_COIN_SCAN_INTERVAL_SECONDS", SCAN_INTERVAL_SECONDS
    )), 300))
    while not _STOP.is_set():
        started = time.monotonic()
        try:
            scan_once()
        except Exception as exc:
            print("ESTABLISHED COIN SCAN ERROR:", type(exc).__name__, str(exc)[:180], flush=True)
        _STOP.wait(max(1, interval - (time.monotonic() - started)))


def start_monitor():
    global _STARTED
    if _STARTED:
        return None
    status = live_readiness()
    print("ESTABLISHED COIN EXECUTION READINESS:",
          "mode=", status.get("mode"),
          "enabled=", bool(status.get("enabled")),
          "ready=", bool(status.get("ready")),
          "max_trade_usd=", status.get("max_trade_usd"),
          "daily_spend_cap_sol=", status.get("daily_spend_cap_sol"),
          "fee_reserve_sol=", status.get("fee_reserve_sol"),
          "reason=", status.get("reason", "none"), flush=True)
    _STARTED = True
    thread = threading.Thread(target=_run, name="established-coin-monitor", daemon=True)
    thread.start()
    return thread


def stop_monitor():
    _STOP.set()
