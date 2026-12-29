"""Raydium LaunchLab discovery with Jupiter and native curve quote/execution paths.

The native live path is separately gated by RAYDIUM_LAUNCHLAB_LIVE_ENABLED and
uses the fail-closed transaction adapter in raydium_live.py.
"""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import requests

LAUNCHLAB_LIST_URL = "https://launch-mint-v1.raydium.io/get/list"
LAUNCHLAB_MINT_URL = "https://launch-mint-v1.raydium.io/get/by/mints"
LAUNCHLAB_TRADE_URL = "https://launch-history-v1.raydium.io/trade"
JUPITER_ORDER_URL = "https://api.jup.ag/swap/v2/order"
SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000
DEFAULT_BUY_SOL = 0.001
DEFAULT_INTERVAL = 15
MAX_PRICE_IMPACT_PCT = 5.0
MAX_ROUNDTRIP_LOSS_PCT = 15.0
MAX_LAUNCH_AGE_SECONDS = 600
MAX_LAUNCHES_PER_CYCLE = 100
TAKE_PROFIT_MULTIPLE = 1.01
_SESSION = requests.Session()
_JUPITER_RATE_LOCK = threading.Lock()
_LAST_JUPITER_REQUEST = 0.0
_STOP = threading.Event()
_STARTED = False


class LaunchLabError(RuntimeError):
    pass


def _jupiter_headers():
    headers = {"Accept": "application/json"}
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    if key:
        headers["x-api-key"] = key
    return headers


def _rows(payload, label):
    if not isinstance(payload, dict) or payload.get("success") is False:
        raise LaunchLabError(label + " API returned an unsuccessful response")
    data = payload.get("data", payload)
    if not isinstance(data, dict) or not isinstance(data.get("rows"), list):
        raise LaunchLabError(label + " response did not contain data.rows")
    return data["rows"]


def fetch_latest_launches(limit=MAX_LAUNCHES_PER_CYCLE):
    """Fetch newest default LaunchLab mints from Raydium's documented list API."""
    size = max(1, min(int(limit), 100))
    response = _SESSION.get(
        LAUNCHLAB_LIST_URL,
        params={
            "platformId": "PlatformWhiteList",
            "sort": "new",
            "size": size,
            "mintType": "default",
            "includeNsfw": "false",
        },
        timeout=15,
    )
    response.raise_for_status()
    rows = _rows(response.json(), "LaunchLab")
    valid = []
    for row in rows[:size]:
        if not isinstance(row, dict):
            continue
        mint = row.get("mint")
        if isinstance(mint, str) and 32 <= len(mint) <= 44:
            valid.append(row)
    return valid


def get_launch_metadata(mint):
    response = _SESSION.get(
        LAUNCHLAB_MINT_URL, params={"ids": mint}, timeout=12
    )
    response.raise_for_status()
    rows = _rows(response.json(), "LaunchLab mint")
    if not rows or not isinstance(rows[0], dict):
        raise LaunchLabError("LaunchLab did not return mint metadata")
    return rows[0]


def fetch_trade_history(pool_id, limit=50):
    """Read indexed LaunchLab trades; this endpoint is read-only."""
    response = _SESSION.get(
        LAUNCHLAB_TRADE_URL,
        params={"poolId": pool_id, "limit": max(1, min(int(limit), 100))},
        timeout=12,
    )
    response.raise_for_status()
    return _rows(response.json(), "LaunchLab trade history")


def jupiter_quote(input_mint, output_mint, amount):
    """Request a quote only. Omitting taker means no transaction is built."""
    params = {
        "inputMint": input_mint,
        "outputMint": output_mint,
        "amount": str(int(amount)),
        "slippageBps": "500",
    }
    global _LAST_JUPITER_REQUEST
    # Keep public quote traffic conservative and serialized.
    with _JUPITER_RATE_LOCK:
        delay = 2.05 - (time.monotonic() - _LAST_JUPITER_REQUEST)
        if delay > 0:
            time.sleep(delay)
        response = _SESSION.get(
            JUPITER_ORDER_URL, params=params, headers=_jupiter_headers(), timeout=12
        )
        _LAST_JUPITER_REQUEST = time.monotonic()
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict):
        raise LaunchLabError("Jupiter returned a non-object quote")
    if payload.get("errorCode") or payload.get("errorMessage"):
        raise LaunchLabError("Jupiter could not quote this token route")
    return payload


def _impact_percent(quote):
    if quote.get("priceImpact") is not None:
        return abs(float(quote["priceImpact"]))
    # The legacy field is a fractional ratio (0.01 = 1%).
    return abs(float(quote.get("priceImpactPct", "0"))) * 100.0


def screen_sellability(mint, buy_sol=DEFAULT_BUY_SOL, pool_id=None, allow_stale=True):
    """Require buy and sell quotes; use Raydium curve math when Jupiter has no route."""
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44:
        return {"sellable": False, "reason": "invalid_mint"}
    if isinstance(buy_sol, bool) or not isinstance(buy_sol, (int, float)) or buy_sol <= 0:
        return {"sellable": False, "reason": "invalid_buy_size"}
    buy_amount = int(round(float(buy_sol) * LAMPORTS_PER_SOL))
    fallback_reason = "quote_unavailable"
    try:
        buy = jupiter_quote(SOL_MINT, mint, buy_amount)
        token_amount = int(buy.get("outAmount", "0"))
        if token_amount <= 0 or not buy.get("routePlan"):
            fallback_reason = "no_buy_route"
            raise LaunchLabError("Jupiter buy route unavailable")
        sell = jupiter_quote(mint, SOL_MINT, token_amount)
        sol_out = int(sell.get("outAmount", "0"))
        if sol_out <= 0 or not sell.get("routePlan"):
            fallback_reason = "no_sell_route"
            raise LaunchLabError("Jupiter sell route unavailable")
        impact = _impact_percent(sell)
        if impact > MAX_PRICE_IMPACT_PCT:
            return {"sellable": False, "reason": "sell_price_impact_too_high"}
        roundtrip_loss = max(0.0, (1.0 - sol_out / buy_amount) * 100.0)
        if roundtrip_loss > MAX_ROUNDTRIP_LOSS_PCT:
            return {"sellable": False, "reason": "roundtrip_loss_too_high"}
        return {
            "sellable": True,
            "reason": "two_way_quote_available",
            "buy_amount_lamports": buy_amount,
            "expected_token_amount": token_amount,
            "expected_sell_lamports": sol_out,
            "sell_price_impact_pct": impact,
            "roundtrip_loss_pct": roundtrip_loss,
            "buy_router": buy.get("router"),
            "sell_router": sell.get("router"),
            "execution_route": "jupiter",
        }
    except (requests.RequestException, ValueError, TypeError, KeyError, LaunchLabError):
        if not pool_id:
            return {"sellable": False, "reason": fallback_reason}
        try:
            from raydium_launchlab import quote_roundtrip
            curve = quote_roundtrip(mint, pool_id, buy_amount, allow_stale=allow_stale)
            token_amount = int(curve["buyOutRaw"])
            sell_lamports = int(curve["sellOutLamports"])
            roundtrip_loss = max(0.0, (1.0 - sell_lamports / buy_amount) * 100.0)
            if token_amount <= 0 or sell_lamports <= 0:
                return {"sellable": False, "reason": "no_launchlab_curve_route"}
            if roundtrip_loss > MAX_ROUNDTRIP_LOSS_PCT:
                return {"sellable": False, "reason": "roundtrip_loss_too_high"}
            return {
                "sellable": True,
                "reason": "launchlab_curve_quote_available",
                "buy_amount_lamports": buy_amount,
                "expected_token_amount": token_amount,
                "expected_sell_lamports": sell_lamports,
                "roundtrip_loss_pct": roundtrip_loss,
                "execution_route": "raydium_launchlab_quote_only",
                "quote_mint": curve.get("quoteMint"),
                "quote_symbol": curve.get("quoteSymbol"),
            }
        except Exception as error:
            safe_reason = " ".join(str(error).split())
            safe_reason = "".join(ch for ch in safe_reason if ch.isprintable())[:120]
            print("RAYDIUM LAUNCHLAB CURVE QUOTE UNAVAILABLE:",
                  "error=", type(error).__name__,
                  "reason=", safe_reason, flush=True)
            return {"sellable": False, "reason": "quote_unavailable"}


def _state_path():
    return Path(os.environ.get(
        "RAYDIUM_PAPER_STATE_PATH", "/data/raydium_jupiter_paper_state.json"
    ))


def _load_state():
    path = _state_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"seen_mints": [], "position": None, "history": []}
    except (OSError, ValueError):
        raise LaunchLabError("Paper state is unreadable; strategy halted")
    if not isinstance(state, dict):
        raise LaunchLabError("Paper state is invalid; strategy halted")
    state.setdefault("seen_mints", [])
    state.setdefault("position", None)
    state.setdefault("history", [])
    if not isinstance(state["seen_mints"], list) or not isinstance(state["history"], list):
        raise LaunchLabError("Paper state structure is invalid; strategy halted")
    if state["position"] is not None and not isinstance(state["position"], dict):
        raise LaunchLabError("Paper position is invalid; strategy halted")
    return state


def _save_state(state):
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _timestamp_seconds(value):
    try:
        stamp = int(value)
    except (TypeError, ValueError):
        return 0
    return stamp // 1000 if stamp > 10_000_000_000 else stamp


def _is_creator_sell(trades, creator, opened_at):
    for trade in trades:
        if not isinstance(trade, dict):
            continue
        if str(trade.get("side", "")).lower() != "sell":
            continue
        if trade.get("owner") != creator:
            continue
        if _timestamp_seconds(trade.get("blockTime")) > opened_at:
            return True
    return False


def _paper_exit(state, position, sell_lamports, reason):
    entry_lamports = int(position["entry_lamports"])
    pnl = int(sell_lamports) - entry_lamports
    state["history"].append({
        "mint": position["mint"],
        "symbol": position.get("symbol", ""),
        "entry_lamports": entry_lamports,
        "exit_lamports": int(sell_lamports),
        "pnl_lamports": pnl,
        "exit_reason": reason,
        "closed_at": int(time.time()),
        "mode": "live" if position.get("live") else "paper",
    })
    state["history"] = state["history"][-500:]
    state["position"] = None
    _save_state(state)
    print("RAYDIUM PAPER EXIT:", "symbol=", position.get("symbol", ""),
          "reason=", reason, "pnl_lamports=", pnl, flush=True)


def scan_once():
    from raydium_live import (buy as live_buy, sell as live_sell, readiness as live_readiness,
                              get_position as get_live_position,
                              launchlab_live_enabled)

    live_status = live_readiness()
    if live_status.get("enabled") and not live_status.get("ready"):
        print("RAYDIUM LIVE MODE BLOCKED:", live_status.get("reason", "preflight_failed"), flush=True)
        return {"position_open": bool(_load_state().get("position")), "live_blocked": True}
    state = _load_state()
    position = state.get("position")
    if live_status.get("enabled"):
        live_position = get_live_position()
        if live_position and (not position or position.get("mint") != live_position.get("mint")):
            print("RAYDIUM LIVE/PAPER STATE MISMATCH: new trades halted for reconciliation", flush=True)
            return {"position_open": True, "live_blocked": True, "reason": "state_mismatch"}
    if position:
        stage = "raydium_trade_history"
        try:
            trades = fetch_trade_history(position["pool_id"])
            creator_sold = _is_creator_sell(
                trades, position["creator"], int(position["opened_at"])
            )
            stage = "jupiter_sell_quote"
            sell_lamports = 0
            try:
                sell = jupiter_quote(
                    position["mint"], SOL_MINT, int(position["token_amount_raw"])
                )
                if sell.get("routePlan"):
                    sell_lamports = int(sell.get("outAmount", "0"))
            except (requests.RequestException, LaunchLabError, ValueError, TypeError):
                sell_lamports = 0
            native_curve_used = False
            if sell_lamports <= 0 and (
                    not position.get("live")
                    or position.get("live_venue") == "raydium_launchlab"
                    or os.environ.get("RAYDIUM_LAUNCHLAB_LIVE_ENABLED", "").strip().lower() == "true"):
                stage = "raydium_launchlab_curve_sell_quote"
                from raydium_launchlab import quote_roundtrip
                try:
                    curve = quote_roundtrip(
                        position["mint"], position["pool_id"],
                        int(position["entry_lamports"]),
                        int(position["token_amount_raw"]),
                        allow_stale=not position.get("live"),
                    )
                    sell_lamports = int(curve["sellOutLamports"])
                    native_curve_used = True
                except Exception as curve_error:
                    safe_reason = " ".join(str(curve_error).split())
                    safe_reason = "".join(ch for ch in safe_reason if ch.isprintable())[:120]
                    print("RAYDIUM LAUNCHLAB POSITION QUOTE FAILED CLOSED:",
                          "error=", type(curve_error).__name__,
                          "reason=", safe_reason, flush=True)
                    return {"position_open": True, "exit": False,
                            "reason": "launchlab_sell_quote_unavailable"}
            if sell_lamports <= 0:
                print("RAYDIUM POSITION HELD: no verified sell quote; position preserved", flush=True)
                return {"position_open": True, "exit": False, "reason": "no_sell_route"}
            exit_reason = None
            if creator_sold:
                exit_reason = "creator_sell"
            elif sell_lamports >= int(position["entry_lamports"] * TAKE_PROFIT_MULTIPLE):
                exit_reason = "take_profit_1_percent"
            if exit_reason:
                if position.get("live"):
                    if native_curve_used:
                        result = live_sell(
                            position["mint"], "sell:" + position["mint"],
                            pool_id=position["pool_id"],
                        )
                    else:
                        result = live_sell(position["mint"], "sell:" + position["mint"])
                    print("RAYDIUM LIVE SELL CONFIRMED:", "reason=", exit_reason,
                          "signature=", result["signature"], flush=True)
                _paper_exit(state, position, sell_lamports, exit_reason)
                return {"position_open": False, "exit": True, "reason": exit_reason}
            print("RAYDIUM PAPER POSITION OPEN:",
                  "symbol=", position.get("symbol", ""),
                  "sell_value_lamports=", sell_lamports,
                  "take_profit_lamports=", int(position["entry_lamports"] * TAKE_PROFIT_MULTIPLE),
                  flush=True)
            return {"position_open": True, "exit": False, "reason": "holding"}
        except (KeyError, TypeError, ValueError, requests.RequestException, LaunchLabError) as error:
            response = getattr(error, "response", None)
            status_code = getattr(response, "status_code", None)
            retry_after = response.headers.get("Retry-After") if response is not None else None
            # Log only allowlisted, bounded provider error fields; never dump raw bodies,
            # request URLs, headers, wallet data, or API credentials.
            provider_error = ""
            if response is not None:
                try:
                    body = response.json()
                    if isinstance(body, dict):
                        parts = []
                        for field in ("errorCode", "errorMessage", "error", "message"):
                            value = body.get(field)
                            if value is not None and isinstance(value, (str, int, float)):
                                safe = " ".join(str(value).split())
                                safe = "".join(ch for ch in safe if ch.isprintable())[:180]
                                if safe:
                                    parts.append(field + "=" + safe)
                        provider_error = " ".join(parts)[:360]
                except (ValueError, TypeError):
                    provider_error = "provider_body_unavailable"
            print(
                "RAYDIUM PAPER POSITION CHECK FAILED CLOSED:",
                "stage=", stage,
                "error=", type(error).__name__,
                "http_status=", status_code,
                "retry_after=", retry_after,
                "provider_error=", provider_error,
                "mint=", str(position.get("mint", ""))[:44] if isinstance(position, dict) else "",
                "amount_raw=", str(position.get("token_amount_raw", ""))[:32] if isinstance(position, dict) else "",
                "position_live=", bool(position.get("live")) if isinstance(position, dict) else False,
                flush=True,
            )
            return {"position_open": True, "exit": False, "reason": "position_check_unavailable"}

    launches = fetch_latest_launches()
    now = int(time.time())
    seen = set(str(mint) for mint in state["seen_mints"])
    for row in launches:
        mint = row["mint"]
        if mint in seen:
            continue
        created_at = _timestamp_seconds(row.get("createAt"))
        if not created_at or now - created_at > MAX_LAUNCH_AGE_SECONDS or created_at > now + 60:
            state["seen_mints"].append(mint)
            continue
        try:
            metadata = row
            if not row.get("creator") or not row.get("poolId"):
                metadata = get_launch_metadata(mint)
            creator = metadata.get("creator")
            pool_id = metadata.get("poolId")
            if not creator or not pool_id:
                state["seen_mints"].append(mint)
                continue
            buy_sol = float(os.environ.get("RAYDIUM_PAPER_BUY_SOL", str(DEFAULT_BUY_SOL)))
            result = screen_sellability(mint, buy_sol, pool_id, allow_stale=not launchlab_live_enabled())
            state["seen_mints"].append(mint)
            state["seen_mints"] = state["seen_mints"][-1000:]
            if not result["sellable"]:
                _save_state(state)
                print("RAYDIUM PAPER ENTRY SKIPPED:",
                      "symbol=", str(metadata.get("symbol") or "")[:24],
                      "reason=", result["reason"], flush=True)
                continue
            live_result = None
            if live_status.get("enabled"):
                if result.get("execution_route") == "raydium_launchlab_quote_only":
                    if not launchlab_live_enabled():
                        print("RAYDIUM LIVE ENTRY BLOCKED: native LaunchLab confirmation gate is not satisfied; no transaction sent", flush=True)
                        return {"position_open": False, "entry": False, "live_blocked": True,
                                "reason": "launchlab_live_executor_disabled"}
                    if result.get("quote_mint") != SOL_MINT:
                        print("RAYDIUM LIVE ENTRY BLOCKED: live LaunchLab only supports SOL-quoted pools; no transaction sent",
                              "quote_mint=", result.get("quote_mint"), flush=True)
                        return {"position_open": False, "entry": False, "live_blocked": True,
                                "reason": "launchlab_live_quote_mint_unsupported"}
                    live_result = live_buy(mint, "buy:" + mint, pool_id=pool_id)
                else:
                    live_result = live_buy(mint, "buy:" + mint)
            entry_lamports = (int(round(float(live_result["entry_sol"]) * LAMPORTS_PER_SOL))
                              if live_result else result["buy_amount_lamports"])
            token_amount_raw = (int(live_result["token_amount_raw"])
                                if live_result else result["expected_token_amount"])
            position = {
                "mint": mint,
                "pool_id": pool_id,
                "creator": creator,
                "symbol": str(metadata.get("symbol") or "")[:24],
                "token_amount_raw": token_amount_raw,
                "entry_lamports": entry_lamports,
                "opened_at": now,
                "live": bool(live_result),
                "live_token_amount_raw": live_result.get("token_amount_raw") if live_result else None,
                "live_entry_signature": live_result.get("signature") if live_result else None,
                "live_venue": live_result.get("venue") if live_result else None,
            }
            state["position"] = position
            _save_state(state)
            if live_result:
                print("RAYDIUM LIVE BUY CONFIRMED:", "symbol=", position["symbol"],
                      "signature=", live_result["signature"], flush=True)
            print("RAYDIUM PAPER ENTRY OPEN:",
                  "symbol=", position["symbol"],
                  "buy_lamports=", position["entry_lamports"],
                  "sell_route=available",
                  "exit_rule=creator_sell_or_1_percent_profit",
                  flush=True)
            return {"position_open": True, "entry": True, "mint": mint}
        except (KeyError, TypeError, ValueError, requests.RequestException, LaunchLabError) as error:
            print("RAYDIUM PAPER ENTRY FAILED CLOSED:", type(error).__name__, flush=True)
            return {"position_open": False, "entry": False, "reason": "entry_check_unavailable"}
    _save_state(state)
    print("RAYDIUM/JUPITER PAPER SCAN:", "launches=", len(launches),
          "position_open=false", "live_execution=" + ("enabled" if live_status.get("enabled") else "disabled"), flush=True)
    return {"position_open": False, "entry": False}


def _run():
    interval = int(os.environ.get("RAYDIUM_SCAN_INTERVAL_SECONDS", DEFAULT_INTERVAL))
    interval = max(10, min(interval, 300))
    while not _STOP.is_set():
        started = time.monotonic()
        try:
            scan_once()
        except Exception as error:
            print("RAYDIUM/JUPITER SCAN ERROR:", type(error).__name__, flush=True)
        _STOP.wait(max(1, interval - (time.monotonic() - started)))


def start_monitor():
    global _STARTED
    if _STARTED:
        return None
    _STARTED = True
    thread = threading.Thread(target=_run, name="raydium-jupiter-monitor", daemon=True)
    thread.start()
    return thread


def stop_monitor():
    _STOP.set()
