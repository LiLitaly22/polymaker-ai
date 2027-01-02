"""Pump.fun launch monitor with isolated paper and opt-in live strategies.

The default path remains paper-only. When the explicit live flag and wallet
preflight are valid, live events are passed to the fail-closed local executor.
"""
from __future__ import annotations

import asyncio
import json
import base64
import hashlib
import math
import os
import struct
import threading
import time
from datetime import datetime, timezone
import requests
from solders.pubkey import Pubkey

from pumpfun_live import get_live_position, handle_live_event
from urllib.parse import quote

STATE_PATH = os.environ.get("PUMP_FUN_STATE_PATH", "/data/pumpfun_paper_state.json")
STARTING_CASH_SOL = float(os.environ.get("PUMP_FUN_PAPER_STARTING_SOL", "1.0"))
TRADE_BUDGET_SOL = float(os.environ.get("PUMP_FUN_PAPER_TRADE_SOL", "0.01"))
MAX_MARKET_CAP_SOL = float(os.environ.get("PUMP_FUN_MAX_MARKET_CAP_SOL", "100"))
MIN_MARKET_CAP_SOL = float(os.environ.get("PUMP_FUN_MIN_MARKET_CAP_SOL", "15"))
MIN_VIRTUAL_SOL = float(os.environ.get("PUMP_FUN_MIN_VIRTUAL_SOL", "10"))
MAX_CREATOR_WALLETS = int(os.environ.get("PUMP_FUN_MAX_CREATOR_WALLETS", "500"))
MAX_OPEN_POSITIONS = int(os.environ.get("PUMP_FUN_PAPER_MAX_OPEN_POSITIONS", "3"))
MAX_HOLD_SECONDS = int(os.environ.get("PUMP_FUN_MAX_HOLD_SECONDS", "3600"))
MAX_UNPRICED_SECONDS = int(os.environ.get("PUMP_FUN_MAX_UNPRICED_SECONDS", "60"))
REQUIRE_PRICE_PREFLIGHT = os.environ.get(
    "PUMP_FUN_REQUIRE_PRICE_PREFLIGHT", "false"
).strip().lower() in ("1", "true", "yes", "on")
PRICE_PREFLIGHT_RETRIES = max(1, min(5, int(os.environ.get("PUMP_FUN_PRICE_PREFLIGHT_RETRIES", "3"))))
PRICE_PREFLIGHT_RETRY_DELAY_SECONDS = max(
    0.0, min(1.0, float(os.environ.get("PUMP_FUN_PRICE_PREFLIGHT_RETRY_DELAY_SECONDS", "0.25")))
)
STOP_LOSS_MULTIPLE = None  # no price-based stop; one-hour time exit is the downside boundary
MARKET_POLL_SECONDS = 15
DEX_TOKEN_PAIRS_URL = "https://api.dexscreener.com/token-pairs/v1/solana/{mint}"
PUMP_FUN_COIN_DATA_URL = "https://frontend-api-v3.pump.fun/coins-v2/{mint}"
PUMP_PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
BONDING_CURVE_DISCRIMINATOR = hashlib.sha256(b"account:BondingCurve").digest()[:8]
SOL_MINT = "So11111111111111111111111111111111111111112"
EXIT_SLIPPAGE = 0.01
TAKE_PROFIT_MULTIPLE = float(os.environ.get("PUMP_FUN_TAKE_PROFIT_MULTIPLE", "1.5"))
PAPER_BATCH_TRADE_LIMIT = int(os.environ.get("PUMP_FUN_PAPER_BATCH_TRADE_LIMIT", "5"))
TOKEN_SUPPLY = 1_000_000_000
_STATE_LOCK = threading.RLock()
_DEX_SESSION = requests.Session()
_PRICE_THREAD = None
_STARTED = False


def _number(value):
    if isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _new_state():
    return {
        "cash_sol": STARTING_CASH_SOL,
        "positions": {},
        "trades": [],
        "seen_mints": [],
        "creator_wallets": [],
        "batch_closed_trades": 0,
        "batch_paused": False,
    }


def load_state(path=None, migrate=True):
    path = path or STATE_PATH
    if not os.path.exists(path):
        return _new_state()
    with open(path, "r", encoding="utf-8") as handle:
        state = json.load(handle)
    if not isinstance(state, dict):
        raise ValueError("Pump.fun paper state must be an object")
    state.setdefault("cash_sol", STARTING_CASH_SOL)
    state.setdefault("positions", {})
    state.setdefault("trades", [])
    state.setdefault("seen_mints", [])
    state.setdefault("creator_wallets", [])
    state.setdefault("batch_closed_trades", 0)
    state.setdefault("batch_paused", False)
    cash = _number(state["cash_sol"])
    if cash is None or cash < 0:
        raise ValueError("Pump.fun paper cash must be finite and nonnegative")
    if not all(isinstance(state[k], expected) for k, expected in (
        ("positions", dict), ("trades", list), ("seen_mints", list),
        ("creator_wallets", list),
    )):
        raise ValueError("Pump.fun paper state has invalid collection types")
    state["cash_sol"] = cash

    # Recover only oversized legacy state. The current paper runner intentionally
    # supports a small bounded portfolio; ordinary concurrent positions are valid.
    if migrate and len(state["positions"]) > MAX_OPEN_POSITIONS:
        from shutil import copy2
        from time import time

        archive = f"{path}.legacy-{int(time())}.json"
        copy2(path, archive)
        print(
            "PUMP.FUN LEGACY PAPER STATE ARCHIVED:",
            archive,
            "stale_open_positions=", len(state["positions"]),
            flush=True,
        )
        state["positions"] = {}
        state["creator_wallets"] = []
        state["cash_sol"] = STARTING_CASH_SOL
        save_state(state, path)
        print(
            "PUMP.FUN PAPER ACCOUNT RECOVERED:",
            "cash_sol=", state["cash_sol"],
            "open_positions=0",
            "trade_history_preserved=", len(state["trades"]),
            flush=True,
        )
    return state


def save_state(state, path=None):
    path = path or STATE_PATH
    directory = os.path.dirname(os.path.abspath(path))
    os.makedirs(directory, exist_ok=True)
    temporary = path + ".tmp"
    with open(temporary, "w", encoding="utf-8") as handle:
        json.dump(state, handle, indent=2, sort_keys=True, allow_nan=False)
    os.replace(temporary, path)


def process_event(event, state):
    """Apply one PumpPortal create/trade event to the isolated SOL paper account."""
    if not isinstance(event, dict):
        return "ignored"
    tx_type = event.get("txType")
    mint = event.get("mint")
    creator = event.get("traderPublicKey")
    if not isinstance(mint, str) or not mint.strip():
        return "ignored"
    mint = mint.strip()

    if tx_type == "create":
        if state.get("batch_paused") or int(state.get("batch_closed_trades", 0)) >= PAPER_BATCH_TRADE_LIMIT:
            state["batch_paused"] = True
            return "batch_paused_waiting_for_approval"
        if mint in state["seen_mints"]:
            return "duplicate"
        state["seen_mints"].append(mint)
        if len(state["seen_mints"]) > 20000:
            state["seen_mints"] = state["seen_mints"][-20000:]
        # Keep a small, bounded paper portfolio so one unclosed launch cannot
        # starve every later candidate. Cash and per-trade budget remain enforced.
        if len(state["positions"]) >= MAX_OPEN_POSITIONS:
            return "slot_busy"
        if not isinstance(creator, str) or not creator.strip():
            return "rejected"
        market_cap = _number(event.get("marketCapSol"))
        virtual_sol = _number(event.get("vSolInBondingCurve"))
        cash = _number(state.get("cash_sol"))
        if (market_cap is None or virtual_sol is None or cash is None
                or market_cap < MIN_MARKET_CAP_SOL or market_cap > MAX_MARKET_CAP_SOL
                or virtual_sol < MIN_VIRTUAL_SOL):
            return "rejected"
        if creator not in state["creator_wallets"]:
            if len(state["creator_wallets"]) >= MAX_CREATOR_WALLETS:
                return "wallet_limit"
            state["creator_wallets"].append(creator)
        budget = min(TRADE_BUDGET_SOL, cash)
        if budget <= 0:
            return "no_cash"
        entry_price = market_cap / TOKEN_SUPPLY
        entry_price_source = "pumpportal_market_cap"
        if REQUIRE_PRICE_PREFLIGHT:
            verified_curve_price = None
            for attempt in range(PRICE_PREFLIGHT_RETRIES):
                verified_curve_price = solana_bonding_curve_price(mint)
                if verified_curve_price is not None:
                    break
                if attempt + 1 < PRICE_PREFLIGHT_RETRIES and PRICE_PREFLIGHT_RETRY_DELAY_SECONDS:
                    time.sleep(PRICE_PREFLIGHT_RETRY_DELAY_SECONDS)
            if verified_curve_price is None:
                return "rejected_no_verified_curve_price"
            entry_price = verified_curve_price
            entry_price_source = "helius_solana_rpc_curve"
        tokens = budget / entry_price
        if not math.isfinite(tokens) or tokens <= 0:
            return "rejected"
        position = {
            "mint": mint,
            "name": str(event.get("name") or "")[:100],
            "symbol": str(event.get("symbol") or "")[:30],
            "creator_wallet": creator,
            "initial_market_cap_sol": market_cap,
            "initial_virtual_sol_reserves": virtual_sol,
            "entry_price_sol": entry_price,
            "entry_price_source": entry_price_source,
            "tokens": tokens,
            "cost_sol": budget,
            "opened_at": datetime.now(timezone.utc).isoformat(),
            "status": "paper_open",
        }
        state["cash_sol"] = round(cash - budget, 12)
        state["positions"][mint] = position
        state["trades"].append(dict(position))
        return "paper_bought"

    if tx_type in ("buy", "sell"):
        position = state["positions"].get(mint)
        if not position:
            return "ignored"
        # Token trade events are not reliable portfolio marks. Never copy the
        # creator's sell or close on a down move; the independent price poller
        # applies the +50% target and one-hour time exit.
        return "hold"
    return "ignored"


def close_paper_position(state, mint, exit_price, exit_reason):
    position = state["positions"].get(mint)
    if not isinstance(position, dict):
        return "ignored"
    exit_price = _number(exit_price)
    if exit_price is None or exit_price <= 0:
        return "invalid_exit"
    proceeds = position["tokens"] * exit_price * (1 - EXIT_SLIPPAGE)
    pnl = proceeds - position["cost_sol"]
    if not all(math.isfinite(x) and x >= 0 for x in (proceeds, exit_price)):
        return "invalid_exit"
    sold = dict(position)
    sold.update({
        "status": "paper_sold",
        "sold_at": datetime.now(timezone.utc).isoformat(),
        "exit_price_sol": exit_price,
        "exit_proceeds_sol": proceeds,
        "realized_pnl_sol": pnl,
        "exit_reason": exit_reason,
    })
    state["cash_sol"] = round(state["cash_sol"] + proceeds, 12)
    state["trades"].append(sold)
    del state["positions"][mint]
    state["batch_closed_trades"] = int(state.get("batch_closed_trades", 0)) + 1
    if state["batch_closed_trades"] >= PAPER_BATCH_TRADE_LIMIT:
        state["batch_paused"] = True
        print("PUMP.FUN PAPER BATCH COMPLETE: five closed trades; waiting for operator review", flush=True)
    return "paper_sold"


def process_market_price(state, mint, price_native, now=None):
    """Close paper positions from public SOL-quoted DEX prices when a rule fires."""
    position = state.get("positions", {}).get(mint)
    price_native = _number(price_native)
    if not isinstance(position, dict) or price_native is None or price_native <= 0:
        return "ignored"
    entry = _number(position.get("entry_price_sol"))
    if entry is None or entry <= 0:
        return "invalid_position"
    position["last_price_sol"] = price_native
    if price_native >= entry * TAKE_PROFIT_MULTIPLE:
        reason = "take_profit_50_percent"
    else:
        opened = position.get("opened_at")
        try:
            opened_at = datetime.fromisoformat(opened)
            if opened_at.tzinfo is None:
                opened_at = opened_at.replace(tzinfo=timezone.utc)
            clock = now or datetime.now(timezone.utc)
            age = max(0.0, (clock - opened_at.astimezone(timezone.utc)).total_seconds())
        except (TypeError, ValueError, OverflowError):
            return "invalid_position_time"
        if age < MAX_HOLD_SECONDS:
            return "hold"
        reason = "time_exit_60m"
    return close_paper_position(state, mint, price_native, reason)


def solana_bonding_curve_price(mint, session=None):
    """Read and validate Pump.fun bonding-curve reserves directly through Solana RPC."""
    endpoint = os.environ.get("SOLANA_RPC_URL", "").strip()
    if not endpoint.startswith("https://"):
        return None
    session = session or _DEX_SESSION
    mint_key = Pubkey.from_string(mint)
    program_key = Pubkey.from_string(PUMP_PROGRAM_ID)
    curve_key, _ = Pubkey.find_program_address(
        [b"bonding-curve", bytes(mint_key)], program_key
    )
    response = session.post(
        endpoint,
        json={
            "jsonrpc": "2.0", "id": 1, "method": "getAccountInfo",
            "params": [
                str(curve_key),
                {"encoding": "base64", "commitment": "processed"},
            ],
        },
        timeout=8,
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("error"):
        return None
    value = ((payload.get("result") or {}).get("value"))
    if not isinstance(value, dict) or value.get("owner") != PUMP_PROGRAM_ID:
        return None
    encoded = value.get("data")
    if not isinstance(encoded, list) or len(encoded) < 1 or not isinstance(encoded[0], str):
        return None
    raw = base64.b64decode(encoded[0], validate=True)
    if len(raw) < 49 or raw[:8] != BONDING_CURVE_DISCRIMINATOR:
        return None
    virtual_tokens = struct.unpack_from("<Q", raw, 8)[0]
    virtual_sol = struct.unpack_from("<Q", raw, 16)[0]
    complete = raw[48]
    if complete != 0 or virtual_tokens <= 0 or virtual_sol <= 0:
        return None
    price_native = (virtual_sol / 1_000_000_000) / (virtual_tokens / 1_000_000)
    return price_native if math.isfinite(price_native) and price_native > 0 else None


def pumpfun_bonding_curve_price(mint, session=None):
    """Read a pre-graduation SOL curve price from Pump.fun's public coin endpoint."""
    session = session or _DEX_SESSION
    response = session.get(
        PUMP_FUN_COIN_DATA_URL.format(mint=mint), timeout=8,
        headers={"Accept": "application/json", "User-Agent": "PolyMakerPaper/1.0"},
    )
    response.raise_for_status()
    payload = response.json()
    if not isinstance(payload, dict) or payload.get("complete") is True:
        return None
    quote_mint = payload.get("quote_mint") or payload.get("quoteMint")
    if quote_mint and quote_mint != SOL_MINT:
        return None
    virtual_sol = _number(payload.get("virtual_sol_reserves"))
    virtual_tokens = _number(payload.get("virtual_token_reserves"))
    if virtual_sol is None or virtual_tokens is None or virtual_sol <= 0 or virtual_tokens <= 0:
        return None
    # Pump.fun curve reserves are lamports and raw six-decimal token units.
    price_native = (virtual_sol / 1_000_000_000) / (virtual_tokens / 1_000_000)
    return price_native if math.isfinite(price_native) and price_native > 0 else None


def dexscreener_sol_price(mint, session=None):
    """Read the deepest verified SOL-quoted pool after graduation."""
    session = session or _DEX_SESSION
    response = session.get(DEX_TOKEN_PAIRS_URL.format(mint=mint), timeout=8)
    response.raise_for_status()
    pairs = response.json()
    if not isinstance(pairs, list):
        raise ValueError("DEX token-pairs response is not a list")
    candidates = []
    for pair in pairs:
        if not isinstance(pair, dict) or pair.get("chainId") != "solana":
            continue
        base = pair.get("baseToken") or {}
        quote = pair.get("quoteToken") or {}
        if base.get("address") != mint or quote.get("address") != SOL_MINT:
            continue
        price = _number(pair.get("priceNative"))
        liquidity = _number((pair.get("liquidity") or {}).get("usd"))
        if price is not None and price > 0 and liquidity is not None:
            candidates.append((liquidity, price))
    if not candidates:
        return None
    return max(candidates, key=lambda item: item[0])[1]


def poll_open_positions_once(state=None, session=None, now=None):
    """Mark open positions using Pump.fun curve reserves, then graduated DEX pools."""
    own_state = state is None
    if own_state:
        with _STATE_LOCK:
            state = load_state()
    session = session or _DEX_SESSION
    results = {}
    for mint in list(state.get("positions", {})):
        try:
            price_native = None
            price_source = None
            try:
                price_native = solana_bonding_curve_price(mint, session=session)
                if price_native is not None:
                    price_source = "helius_solana_rpc_curve"
            except (requests.RequestException, ValueError, TypeError, KeyError):
                pass
            if price_native is None:
                try:
                    price_native = pumpfun_bonding_curve_price(mint, session=session)
                    if price_native is not None:
                        price_source = "pumpfun_coin_api_curve"
                except (requests.RequestException, ValueError, TypeError, KeyError):
                    pass
            if price_native is None:
                try:
                    price_native = dexscreener_sol_price(mint, session=session)
                    if price_native is not None:
                        price_source = "dexscreener_sol_pool"
                except (requests.RequestException, ValueError, TypeError, KeyError):
                    pass
            if price_native is None:
                position = state.get("positions", {}).get(mint)
                opened_at = position.get("opened_at") if isinstance(position, dict) else None
                age_seconds = None
                try:
                    opened = datetime.fromisoformat(opened_at)
                    if opened.tzinfo is None:
                        opened = opened.replace(tzinfo=timezone.utc)
                    current = now or datetime.now(timezone.utc)
                    age_seconds = (current - opened).total_seconds()
                except (TypeError, ValueError, OverflowError):
                    pass
                if age_seconds is not None and age_seconds >= MAX_HOLD_SECONDS:
                    results[mint] = "one_hour_exit_due_but_price_unavailable_hold_for_verified_quote"
                else:
                    results[mint] = "price_unavailable:rpc_curve_or_coin_api_or_dex"
                continue
            result = process_market_price(state, mint, price_native, now=now)
            results[mint] = result + ":" + str(price_source)
        except (requests.RequestException, ValueError, TypeError, KeyError) as error:
            results[mint] = "price_poll_failed:" + type(error).__name__
    if own_state:
        with _STATE_LOCK:
            save_state(state)
    return results


def paper_position_poll_loop():
    while True:
        try:
            with _STATE_LOCK:
                state = load_state()
                results = poll_open_positions_once(state=state)
                save_state(state)
                if results:
                    print("PUMP.FUN PAPER PRICE POLL:", results, paper_summary(state), flush=True)
        except Exception as error:
            print("PUMP.FUN PAPER PRICE POLL FAILED:", type(error).__name__, flush=True)
        time.sleep(MARKET_POLL_SECONDS)


def paper_summary(state):
    closed = [t for t in state["trades"] if t.get("status") == "paper_sold"]
    pnls = [float(t.get("realized_pnl_sol", 0) or 0) for t in closed]
    pnl = sum(pnls)
    wins = [value for value in pnls if value > 0]
    losses = [value for value in pnls if value < 0]
    costs = [float(t.get("cost_sol", 0) or 0) for t in closed]
    returns = [
        value / cost * 100 for value, cost in zip(pnls, costs) if cost > 0
    ]
    hold_minutes = []
    for trade in closed:
        try:
            opened = datetime.fromisoformat(trade["opened_at"])
            sold = datetime.fromisoformat(trade["sold_at"])
            if opened.tzinfo is None:
                opened = opened.replace(tzinfo=timezone.utc)
            if sold.tzinfo is None:
                sold = sold.replace(tzinfo=timezone.utc)
            hold_minutes.append(max(0.0, (sold - opened).total_seconds() / 60))
        except (KeyError, TypeError, ValueError, OverflowError):
            continue
    exit_reasons = {}
    cumulative = peak = max_drawdown = 0.0
    for trade, value in zip(closed, pnls):
        reason = str(trade.get("exit_reason") or "unknown")
        exit_reasons[reason] = exit_reasons.get(reason, 0) + 1
        cumulative += value
        peak = max(peak, cumulative)
        max_drawdown = max(max_drawdown, peak - cumulative)
    gross_profit = sum(wins)
    gross_loss = abs(sum(losses))
    return {
        "cash_sol": round(float(state["cash_sol"]), 8),
        "open_positions": len(state["positions"]),
        "closed_positions": len(closed),
        "batch_closed_trades": int(state.get("batch_closed_trades", 0)),
        "batch_trade_limit": PAPER_BATCH_TRADE_LIMIT,
        "batch_paused": bool(state.get("batch_paused", False)),
        "stop_loss_pct": None,  # strategy intentionally has no stop-loss
        "take_profit_pct": round((TAKE_PROFIT_MULTIPLE - 1) * 100, 2),
        "realized_pnl_sol": round(pnl, 8),
        "wins": len(wins),
        "losses": len(losses),
        "win_rate_pct": round(len(wins) / len(closed) * 100, 2) if closed else 0.0,
        "average_return_pct": round(sum(returns) / len(returns), 2) if returns else 0.0,
        "average_hold_minutes": round(sum(hold_minutes) / len(hold_minutes), 2) if hold_minutes else 0.0,
        "profit_factor": round(gross_profit / gross_loss, 3) if gross_loss else None,
        "max_drawdown_sol": round(max_drawdown, 8),
        "exit_reasons": exit_reasons,
    }


async def run_forever():
    api_key = os.environ.get("PUMPPORTAL_API_KEY", "").strip()
    if not api_key:
        print("PUMP.FUN PAPER MONITOR DISABLED: PUMPPORTAL_API_KEY is not configured", flush=True)
        return
    import websockets
    import pumpfun_callout_follower

    uri = "wss://pumpportal.fun/api/data?api-key=" + quote(api_key, safe="")
    backoff = 2
    while True:
        try:
            async with websockets.connect(
                uri, ping_interval=20, ping_timeout=20, close_timeout=5,
                max_size=2**20,
            ) as websocket:
                print("PUMP.FUN PAPER MONITOR CONNECTED", flush=True)
                with _STATE_LOCK:
                    state = load_state()
                    wallets = list(state["creator_wallets"])
                    open_mints = list(state["positions"].keys())
                wallets.extend(pumpfun_callout_follower.source_wallets_to_watch())
                live_position = get_live_position()
                if live_position:
                    open_mints.append(live_position["mint"])
                    wallets.append(live_position["creator_wallet"])
                await websocket.send(json.dumps({"method": "subscribeNewToken"}))
                subscribed_wallets = set(wallets)
                if wallets:
                    await websocket.send(json.dumps({
                        "method": "subscribeAccountTrade", "keys": sorted(subscribed_wallets)
                    }))
                pumpfun_callout_follower.set_wallet_stream_connected(True)
                if open_mints:
                    await websocket.send(json.dumps({
                        "method": "subscribeTokenTrade", "keys": open_mints
                    }))
                backoff = 2
                while True:
                    # New caller wallets can be discovered while this socket is
                    # already open. Subscribe them on this same connection.
                    pending_wallets = [
                        wallet for wallet in pumpfun_callout_follower.source_wallets_to_watch()
                        if wallet not in subscribed_wallets
                    ]
                    if pending_wallets:
                        await websocket.send(json.dumps({
                            "method": "subscribeAccountTrade", "keys": pending_wallets
                        }))
                        subscribed_wallets.update(pending_wallets)
                    try:
                        raw = await asyncio.wait_for(websocket.recv(), timeout=1.0)
                    except asyncio.TimeoutError:
                        continue
                    try:
                        event = json.loads(raw)
                    except (TypeError, ValueError):
                        continue
                    if not isinstance(event, dict):
                        continue
                    if "txType" not in event:
                        # PumpPortal sends subscription acknowledgements and may send
                        # account/key errors as message-only payloads. Log a short,
                        # non-secret diagnostic instead of silently discarding them.
                        message = event.get("message")
                        if isinstance(message, str):
                            print("PUMP.FUN SERVER MESSAGE:", message[:200], flush=True)
                        continue
                    caller_result = pumpfun_callout_follower._MONITOR.process_source_trade(event) if pumpfun_callout_follower._MONITOR is not None else "ignored"
                    if caller_result == "paper_sold":
                        print("PUMP.FUN CALLER FOLLOWER PAPER SELL: exact caller wallet sold", "mint=", event.get("mint"), flush=True)
                    with _STATE_LOCK:
                        state = load_state()
                        result = process_event(event, state)
                        if result != "ignored":
                            save_state(state)
                        live_result = handle_live_event(event)
                        if result == "paper_bought" or live_result == "live_bought":
                            creator = event.get("traderPublicKey")
                            await websocket.send(json.dumps({
                                "method": "subscribeTokenTrade", "keys": [event["mint"]]
                            }))
                            if creator not in subscribed_wallets:
                                await websocket.send(json.dumps({
                                    "method": "subscribeAccountTrade", "keys": [creator]
                                }))
                                subscribed_wallets.add(creator)
                        # Record create decisions and every event that affected an
                        # open position, including holds. This distinguishes a quiet
                        # market from a connected socket that never delivers events.
                        if (event.get("txType") == "create" or result != "ignored"
                                or caller_result != "ignored"
                                or live_result not in ("ignored", "disabled")):
                            print("PUMP.FUN EVENT HANDLED:",
                                  "type=", event.get("txType"),
                                  "paper_result=", result,
                                  "caller_result=", caller_result,
                                  "live_result=", live_result,
                                  "mint=", event.get("mint"),
                                  paper_summary(state), flush=True)
        except Exception as error:
            pumpfun_callout_follower.set_wallet_stream_connected(False)
            print("PUMP.FUN WEBSOCKET ERROR:", repr(error), flush=True)
        await asyncio.sleep(backoff)
        backoff = min(60, backoff * 2)


def start_monitor():
    global _STARTED, _PRICE_THREAD
    if not os.environ.get("PUMPPORTAL_API_KEY", "").strip():
        print("PUMP.FUN PAPER MONITOR NOT STARTED: missing PUMPPORTAL_API_KEY", flush=True)
        return None
    if _STARTED:
        return None
    _STARTED = True

    def runner():
        try:
            asyncio.run(run_forever())
        except Exception as error:
            print("PUMP.FUN MONITOR STOPPED:", repr(error), flush=True)

    thread = threading.Thread(target=runner, name="pumpfun-paper-monitor", daemon=True)
    thread.start()
    price_thread = threading.Thread(
        target=paper_position_poll_loop, name="pumpfun-paper-price-poll", daemon=True
    )
    price_thread.start()
    _PRICE_THREAD = price_thread
    print(
        "PUMP.FUN PAPER PRICE POLLER STARTED:",
        bool(price_thread.is_alive()),
        "max_open_positions=", MAX_OPEN_POSITIONS,
        "max_hold_seconds=", MAX_HOLD_SECONDS,
        flush=True,
    )
    return thread
