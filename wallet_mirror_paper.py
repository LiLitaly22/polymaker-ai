"""Paper-only mirror of one public Solana wallet using Solana Tracker trades.

This module never signs, submits, or routes live transactions. Each source-wallet
buy creates a fixed-dollar paper lot with its own timed exit.
"""
import asyncio
import json
import os
import re
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

import requests
import websockets

BASE_URL = "https://data.solanatracker.io"
SOL_MINT = "So11111111111111111111111111111111111111112"
DEFAULT_WALLET = ""
WALLET_ADDRESS = os.getenv("SOLANA_MIRROR_WALLET_ADDRESS", DEFAULT_WALLET).strip()
API_KEY = os.getenv("SOLANA_TRACKER_API_KEY", "").strip()
HELIUS_API_KEY = os.getenv("HELIUS_API_KEY", "").strip()
HELIUS_WS_URL = f"wss://mainnet.helius-rpc.com/?api-key={HELIUS_API_KEY}" if HELIUS_API_KEY else ""
BUY_USD = float(os.getenv("SOLANA_MIRROR_PAPER_BUY_USD", "100"))
HOLD_SECONDS = int(os.getenv("SOLANA_MIRROR_PAPER_HOLD_SECONDS", "1800"))
POLL_SECONDS = max(3, min(60, int(os.getenv("SOLANA_MIRROR_PAPER_POLL_SECONDS", "5"))))
MAX_OPEN_POSITIONS = max(1, min(250, int(os.getenv("SOLANA_MIRROR_PAPER_MAX_OPEN", "50"))))
STARTING_CASH_USD = max(100.0, float(os.getenv("SOLANA_MIRROR_PAPER_STARTING_CASH_USD", "10000")))
MIN_SOURCE_BUY_USD = float(os.getenv("SOLANA_MIRROR_MIN_SOURCE_BUY_USD", "5"))
SLIPPAGE_BPS = max(0, min(2000, int(os.getenv("SOLANA_MIRROR_PAPER_SLIPPAGE_BPS", "50"))))
FEE_BPS = max(0, min(500, int(os.getenv("SOLANA_MIRROR_PAPER_FEE_BPS", "30"))))
EXIT_PRICE_RETRY_SECONDS = max(30, min(1800, int(os.getenv("SOLANA_MIRROR_EXIT_PRICE_RETRY_SECONDS", "300"))))
STATE_PATH = Path(os.getenv("SOLANA_MIRROR_PAPER_STATE_PATH", "/data/solana_mirror_5kh_state.json"))
_STATE_LOCK = threading.RLock()
_MONITOR_THREAD = None
_HELIUS_THREAD = None
_HELIUS_WAKE = threading.Event()
_HELIUS_STATUS = {"connected": False, "last_event_at": None, "last_error": None}
_SESSION = requests.Session()


def _utc_iso(value=None):
    value = value or datetime.now(timezone.utc)
    if isinstance(value, (int, float)):
        value = datetime.fromtimestamp(float(value), timezone.utc)
    if value.tzinfo is None:
        value = value.replace(tzinfo=timezone.utc)
    return value.astimezone(timezone.utc).isoformat()


def _parse_time(value, fallback=None):
    if isinstance(value, (int, float)):
        stamp = float(value)
        if stamp > 10_000_000_000:
            stamp /= 1000.0
        return datetime.fromtimestamp(stamp, timezone.utc)
    if isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
            if parsed.tzinfo is None:
                parsed = parsed.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc)
        except ValueError:
            pass
    return fallback or datetime.now(timezone.utc)


def _nested(value, *keys):
    current = value
    for key in keys:
        if not isinstance(current, dict):
            return None
        current = current.get(key)
    return current


def _number(value, default=0.0):
    try:
        result = float(value)
        return result if result == result and abs(result) != float("inf") else default
    except (TypeError, ValueError):
        return default


def _valid_wallet(value):
    return bool(
        isinstance(value, str)
        and 32 <= len(value) <= 44
        and re.fullmatch(r"[1-9A-HJ-NP-Za-km-z]+", value)
    )


def new_state(wallet=None):
    return {
        "version": 1,
        "wallet": wallet or WALLET_ADDRESS,
        "initialized": False,
        "created_at": _utc_iso(),
        "last_poll_at": None,
        "last_trade_at": None,
        "last_error": None,
        "seen_trade_ids": [],
        "open_positions": [],
        "closed_positions": [],
        "source_sells": [],
        "realized_exits": [],
        "skipped_trades": [],
        "starting_cash_usd": STARTING_CASH_USD,
        "cash_usd": STARTING_CASH_USD,
    }


def load_state(path=None, wallet=None):
    path = Path(path or STATE_PATH)
    wallet = wallet or WALLET_ADDRESS
    if path.exists():
        state = json.loads(path.read_text())
        if not isinstance(state, dict):
            raise ValueError("wallet mirror state is not an object")
        saved_wallet = state.get("wallet")
        if wallet and saved_wallet != wallet:
            raise ValueError("wallet mirror state belongs to a different source wallet")
        state.setdefault("seen_trade_ids", [])
        state.setdefault("open_positions", [])
        state.setdefault("closed_positions", [])
        state.setdefault("source_sells", [])
        state.setdefault("realized_exits", [])
        state.setdefault("skipped_trades", [])
        state.setdefault("starting_cash_usd", STARTING_CASH_USD)
        state.setdefault("cash_usd", state["starting_cash_usd"])
        state.setdefault("initialized", False)
        return state
    return new_state(wallet)


def save_state(state, path=None):
    path = Path(path or STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True))
    os.replace(temporary, path)


def _extract_owner(trade):
    wallet = trade.get("wallet")
    if isinstance(wallet, dict):
        return wallet.get("owner")
    if isinstance(wallet, str):
        return wallet
    return trade.get("owner") or trade.get("walletOwner") or trade.get("ownerAddress")


def _parse_trade(trade, source_wallet):
    if not isinstance(trade, dict):
        return None
    # Never mirror a fee-payer-only transaction. The actual token owner must match.
    if _extract_owner(trade) != source_wallet:
        return None

    from_obj = trade.get("from") if isinstance(trade.get("from"), dict) else {}
    to_obj = trade.get("to") if isinstance(trade.get("to"), dict) else {}
    from_mint = from_obj.get("mint") or from_obj.get("address")
    to_mint = to_obj.get("mint") or to_obj.get("address")
    side = str(trade.get("type") or trade.get("side") or "").lower()
    if side not in ("buy", "sell"):
        if from_mint == SOL_MINT and to_mint and to_mint != SOL_MINT:
            side = "buy"
        elif to_mint == SOL_MINT and from_mint and from_mint != SOL_MINT:
            side = "sell"
        else:
            return None

    token = trade.get("token") if isinstance(trade.get("token"), dict) else {}
    mint = token.get("mint") or token.get("address") or (
        to_mint if side == "buy" else from_mint
    )
    if not isinstance(mint, str) or mint == SOL_MINT or not 32 <= len(mint) <= 44:
        return None

    price = _number(
        trade.get("priceUsd")
        or trade.get("price_usd")
        or _nested(trade, "price", "usd")
        or _nested(token, "price", "usd")
    )
    volume = _number(
        trade.get("volumeUsd")
        or trade.get("volume_usd")
        or _nested(trade, "volume", "usd")
    )
    if volume <= 0:
        amount = _number(
            _nested(to_obj, "amount") if side == "buy" else _nested(from_obj, "amount")
        )
        volume = amount * price
    if price <= 0 or volume <= 0:
        return None

    tx = (
        trade.get("tx") or trade.get("signature") or trade.get("transactionHash")
        or trade.get("txid") or trade.get("transaction")
    )
    swap_index = trade.get("swapIndex", trade.get("index", 0))
    # Provider timestamps can vary between repeated history reads. Use transaction
    # signature + swap index as stable identity when available.
    fallback_time = trade.get("timestamp", trade.get("time", ""))
    legacy_trade_id = f"{tx or 'no-tx'}:{swap_index}:{mint}:{side}:{fallback_time}"
    trade_id = (
        f"{tx}:{swap_index}:{mint}:{side}"
        if tx else legacy_trade_id
    )
    timestamp = _parse_time(
        trade.get("timestamp") or trade.get("time") or trade.get("blockTime")
    )
    return {
        "id": trade_id,
        "legacy_id": legacy_trade_id,
        "side": side,
        "mint": mint,
        "symbol": token.get("symbol") or to_obj.get("symbol") or from_obj.get("symbol") or "UNKNOWN",
        "name": token.get("name") or to_obj.get("name") or from_obj.get("name"),
        "price_usd": price,
        "volume_usd": volume,
        "token_amount": _number(
            trade.get("amount")
            or (_nested(trade, "from", "amount") if side == "sell" else _nested(trade, "to", "amount"))
        ),
        "timestamp": _utc_iso(timestamp),
        "tx": tx,
        "platform": trade.get("program") or trade.get("platform") or trade.get("source"),
    }


def fetch_wallet_trades(wallet=None, session=None):
    wallet = wallet or WALLET_ADDRESS
    session = session or _SESSION
    if not API_KEY:
        raise RuntimeError("SOLANA_TRACKER_API_KEY is not configured")
    if not _valid_wallet(wallet):
        raise ValueError("SOLANA_MIRROR_WALLET_ADDRESS is not a valid Solana public key")
    response = session.get(
        f"{BASE_URL}/v2/wallet/{wallet}/trades",
        params={"limit": 100, "fields": "full", "sortDirection": "DESC"},
        headers={"x-api-key": API_KEY},
        timeout=8,
    )
    response.raise_for_status()
    payload = response.json()
    if isinstance(payload, list):
        return payload
    if not isinstance(payload, dict):
        return []
    trades = payload.get("trades") or payload.get("data") or payload.get("result") or []
    if isinstance(trades, dict):
        trades = trades.get("trades") or trades.get("items") or trades.get("data") or []
    return trades if isinstance(trades, list) else []


def fetch_token_price_usd(mint, session=None):
    session = session or _SESSION
    response = session.get(
        f"{BASE_URL}/tokens/{mint}",
        headers={"x-api-key": API_KEY},
        timeout=8,
    )
    response.raise_for_status()
    payload = response.json()
    candidates = [
        payload.get("priceUsd"),
        _nested(payload, "price", "usd"),
        _nested(payload, "token", "price", "usd"),
        _nested(payload, "token", "priceUsd"),
    ]
    pools = payload.get("pools") if isinstance(payload, dict) else None
    if isinstance(pools, list):
        for pool in pools:
            if isinstance(pool, dict):
                candidates.extend([
                    pool.get("priceUsd"),
                    _nested(pool, "price", "usd"),
                ])
    for candidate in candidates:
        price = _number(candidate)
        if price > 0:
            return price
    return None


def _open_paper_lot(state, trade, now):
    budget = BUY_USD
    entry_price = trade["price_usd"] * (1 + SLIPPAGE_BPS / 10000.0)
    entry_fee = budget * FEE_BPS / 10000.0
    lot = {
        "lot_id": trade["id"],
        "mint": trade["mint"],
        "symbol": trade["symbol"],
        "name": trade.get("name"),
        "source_buy_at": trade["timestamp"],
        "source_tx": trade.get("tx"),
        "source_platform": trade.get("platform"),
        "source_buy_usd": trade["volume_usd"],
        "source_token_amount": trade.get("token_amount", 0.0),
        "source_remaining_tokens": trade.get("token_amount", 0.0),
        "source_price_usd": trade["price_usd"],
        "entry_price_source": "source_wallet_trade_price",
        "opened_at": _utc_iso(now),
        "exit_at": _utc_iso(now.timestamp() + HOLD_SECONDS),
        "hold_seconds": HOLD_SECONDS,
        "paper_buy_usd": budget,
        "entry_fee_usd": entry_fee,
        "entry_price_usd": entry_price,
        "tokens": budget / entry_price,
        "remaining_cost_usd": budget + entry_fee,
        "realized_pnl_usd": 0.0,
        "last_price_usd": entry_price,
        "source_sell_at": None,
        "source_sell_price_usd": None,
    }
    state["cash_usd"] = _number(state.get("cash_usd"), 10000.0) - budget - entry_fee
    state.setdefault("open_positions", []).append(lot)
    return lot


def _record_source_sell(state, trade):
    """Mirror the source wallet's observed sell fraction across our open paper lots.

    The denominator is the source-token inventory represented by buys observed
    since this monitor's baseline. Older/unobserved wallet inventory is not
    guessed; sells larger than tracked inventory are capped at 100%.
    """
    signal = {
        "mint": trade["mint"],
        "symbol": trade["symbol"],
        "source_sell_at": trade["timestamp"],
        "source_sell_price_usd": trade["price_usd"],
        "source_sell_usd": trade["volume_usd"],
        "source_token_amount": trade.get("token_amount", 0.0),
        "source_tx": trade.get("tx"),
    }
    state.setdefault("source_sells", []).append(signal)
    state["source_sells"] = state["source_sells"][-1000:]

    matching = [
        lot for lot in state.get("open_positions", [])
        if lot.get("mint") == trade["mint"] and _number(lot.get("source_remaining_tokens")) > 0
    ]
    tracked_source_tokens = sum(_number(lot.get("source_remaining_tokens")) for lot in matching)
    sold_source_tokens = _number(trade.get("token_amount"))
    if not matching or tracked_source_tokens <= 0 or sold_source_tokens <= 0:
        signal["mirror_status"] = "not_mirrored_missing_tracked_token_amount"
        return 0

    sell_fraction = min(1.0, sold_source_tokens / tracked_source_tokens)
    exit_price = trade["price_usd"] * (1 - SLIPPAGE_BPS / 10000.0)
    mirrored_lots = 0
    for lot in matching:
        source_before = _number(lot.get("source_remaining_tokens"))
        paper_before = _number(lot.get("tokens"))
        if source_before <= 0 or paper_before <= 0:
            continue
        source_sold = source_before * sell_fraction
        paper_sold = paper_before * sell_fraction
        gross = paper_sold * exit_price
        exit_fee = gross * FEE_BPS / 10000.0
        net = gross - exit_fee
        cost_before = _number(lot.get("remaining_cost_usd"))
        allocated_cost = cost_before * sell_fraction
        pnl = net - allocated_cost

        lot["source_remaining_tokens"] = max(0.0, source_before - source_sold)
        lot["tokens"] = max(0.0, paper_before - paper_sold)
        lot["remaining_cost_usd"] = max(0.0, cost_before - allocated_cost)
        lot["realized_pnl_usd"] = _number(lot.get("realized_pnl_usd")) + pnl
        lot["last_price_usd"] = trade["price_usd"]
        state["cash_usd"] = _number(state.get("cash_usd")) + net
        state.setdefault("realized_exits", []).append({
            "lot_id": lot.get("lot_id"),
            "mint": lot["mint"],
            "symbol": lot.get("symbol"),
            "source_tx": trade.get("tx"),
            "source_sell_at": trade["timestamp"],
            "source_token_amount_sold": source_sold,
            "paper_tokens_sold": paper_sold,
            "sell_fraction_pct": sell_fraction * 100,
            "exit_price_usd": exit_price,
            "gross_proceeds_usd": gross,
            "exit_fee_usd": exit_fee,
            "net_proceeds_usd": net,
            "allocated_cost_usd": allocated_cost,
            "pnl_usd": pnl,
            "exit_reason": "mirrored_source_wallet_sell",
        })
        mirrored_lots += 1

        if lot["tokens"] <= max(1e-12, paper_before * 1e-9):
            closed = dict(lot)
            closed.update({
                "closed_at": _utc_iso(),
                "exit_price_usd": exit_price,
                "exit_price_source": "source_wallet_sell",
                "exit_reason": "mirrored_source_wallet_full_exit",
                "pnl_usd": _number(lot.get("realized_pnl_usd")),
                "return_pct": (
                    _number(lot.get("realized_pnl_usd"))
                    / (_number(lot.get("paper_buy_usd")) + _number(lot.get("entry_fee_usd")))
                    * 100
                ) if (_number(lot.get("paper_buy_usd")) + _number(lot.get("entry_fee_usd"))) else 0.0,
            })
            state.setdefault("closed_positions", []).append(closed)
            lot["_mirror_closed"] = True

    state["open_positions"] = [
        lot for lot in state.get("open_positions", []) if not lot.pop("_mirror_closed", False)
    ]
    state["realized_exits"] = state.get("realized_exits", [])[-5000:]
    signal["mirror_status"] = "mirrored"
    signal["mirrored_fraction_pct"] = sell_fraction * 100
    signal["mirrored_lots"] = mirrored_lots
    return mirrored_lots


def _close_due_positions(state, session, now):
    remaining = []
    closed_now = []
    for lot in state.get("open_positions", []):
        exit_at = _parse_time(lot.get("exit_at"))
        if now < exit_at:
            remaining.append(lot)
            continue
        try:
            current_price = fetch_token_price_usd(lot["mint"], session=session)
        except Exception as error:
            current_price = None
            lot["last_price_error"] = type(error).__name__
        if current_price is None:
            overdue = (now - exit_at).total_seconds()
            if overdue < EXIT_PRICE_RETRY_SECONDS:
                lot["exit_pending"] = True
                remaining.append(lot)
                continue
            current_price = _number(lot.get("last_price_usd"), lot["entry_price_usd"])
            exit_source = "last_known_price_fallback"
        else:
            lot["last_price_usd"] = current_price
            exit_source = "solana_tracker_token_price"

        exit_price = current_price * (1 - SLIPPAGE_BPS / 10000.0)
        gross_proceeds = lot["tokens"] * exit_price
        exit_fee = gross_proceeds * FEE_BPS / 10000.0
        net_proceeds = gross_proceeds - exit_fee
        total_cost = lot["paper_buy_usd"] + lot["entry_fee_usd"]
        pnl = net_proceeds - total_cost
        closed = dict(lot)
        closed.update({
            "closed_at": _utc_iso(now),
            "exit_price_usd": exit_price,
            "exit_price_source": exit_source,
            "gross_proceeds_usd": gross_proceeds,
            "exit_fee_usd": exit_fee,
            "net_proceeds_usd": net_proceeds,
            "total_cost_usd": total_cost,
            "pnl_usd": pnl,
            "return_pct": (pnl / total_cost * 100) if total_cost else 0.0,
            "exit_reason": "fixed_30m_time_exit",
            "actual_hold_seconds": max(0.0, (now - _parse_time(lot["opened_at"])).total_seconds()),
        })
        state["cash_usd"] = _number(state.get("cash_usd"), 10000.0) + net_proceeds
        state.setdefault("closed_positions", []).append(closed)
        closed_now.append(closed)
    state["open_positions"] = remaining
    state["closed_positions"] = state.get("closed_positions", [])[-5000:]
    return closed_now


def poll_once(state=None, session=None, now=None):
    session = session or _SESSION
    now = now or datetime.now(timezone.utc)
    if now.tzinfo is None:
        now = now.replace(tzinfo=timezone.utc)
    state = state if state is not None else load_state()
    wallet = state.get("wallet") or WALLET_ADDRESS
    raw_trades = fetch_wallet_trades(wallet=wallet, session=session)
    parsed = []
    for item in raw_trades:
        parsed_trade = _parse_trade(item, wallet)
        if parsed_trade:
            parsed.append(parsed_trade)
    parsed.sort(key=lambda item: _parse_time(item["timestamp"]))

    # First poll seeds the cursor only. Never replay old buys as new paper entries.
    if not state.get("initialized"):
        state["seen_trade_ids"] = [key for item in parsed for key in (item["id"], item.get("legacy_id")) if key][-2000:]
        state["initialized"] = True
        state["last_poll_at"] = _utc_iso(now)
        if parsed:
            state["last_trade_at"] = parsed[-1]["timestamp"]
        closed = _close_due_positions(state, session, now)
        save_state(state)
        print(
            "WALLET MIRROR BASELINE SEEDED:",
            "trades_seen=", len(parsed),
            "historical_buys_not_replayed=true",
            flush=True,
        )
        return {"seeded": len(parsed), "buys": 0, "sells": 0, "closed": len(closed)}

    seen_ids = list(state.get("seen_trade_ids", []))
    seen = set(seen_ids)
    buys = sells = 0
    for trade in parsed:
        if trade["id"] in seen or trade.get("legacy_id") in seen:
            continue
        seen.add(trade["id"])
        seen_ids.append(trade["id"])
        if trade.get("legacy_id"):
            seen.add(trade["legacy_id"])
            seen_ids.append(trade["legacy_id"])
        state["last_trade_at"] = trade["timestamp"]
        if trade["side"] == "buy":
            required_cash = BUY_USD * (1 + FEE_BPS / 10000.0)
            if _number(state.get("cash_usd"), STARTING_CASH_USD) < required_cash:
                state.setdefault("skipped_trades", []).append({
                    "trade_id": trade["id"], "reason": "insufficient_paper_cash",
                })
                continue
            if trade["volume_usd"] < MIN_SOURCE_BUY_USD:
                state.setdefault("skipped_trades", []).append({
                    "trade_id": trade["id"], "reason": "source_buy_below_minimum",
                    "source_buy_usd": trade["volume_usd"],
                })
                continue
            if len(state.get("open_positions", [])) >= MAX_OPEN_POSITIONS:
                state.setdefault("skipped_trades", []).append({
                    "trade_id": trade["id"], "reason": "max_open_positions",
                })
                continue
            lot = _open_paper_lot(state, trade, now)
            buys += 1
            print(
                "WALLET MIRROR PAPER BUY:",
                "symbol=", lot["symbol"],
                "paper_usd=", round(lot["paper_buy_usd"], 2),
                "source_buy_usd=", round(lot["source_buy_usd"], 2),
                "hold_seconds=", HOLD_SECONDS,
                "mint=", lot["mint"],
                flush=True,
            )
        else:
            mirrored = _record_source_sell(state, trade)
            sells += 1
            print(
                "WALLET MIRROR SOURCE SELL SIGNAL:",
                "symbol=", trade["symbol"],
                "source_sell_usd=", round(trade["volume_usd"], 2),
                "mint=", trade["mint"],
                "mirrored_lots=", mirrored,
                flush=True,
            )

    state["seen_trade_ids"] = seen_ids[-2000:]
    state["skipped_trades"] = state.get("skipped_trades", [])[-1000:]
    state["last_poll_at"] = _utc_iso(now)
    closed = _close_due_positions(state, session, now)
    if closed:
        print(
            "WALLET MIRROR PAPER EXITS:",
            "closed=", len(closed),
            "realized_pnl_usd=", round(sum(item["pnl_usd"] for item in closed), 2),
            flush=True,
        )
    save_state(state)
    return {"seeded": 0, "buys": buys, "sells": sells, "closed": len(closed)}


def paper_summary(state=None):
    state = state if state is not None else load_state()
    closed = state.get("closed_positions", [])
    open_positions = state.get("open_positions", [])
    closed_lot_ids = {item.get("lot_id") for item in closed}
    closed_pnl = sum(_number(item.get("pnl_usd")) for item in closed)
    open_realized_pnl = sum(
        _number(item.get("pnl_usd"))
        for item in state.get("realized_exits", [])
        if item.get("lot_id") not in closed_lot_ids
    )
    pnl = closed_pnl + open_realized_pnl
    wins = sum(1 for item in closed if _number(item.get("pnl_usd")) > 0)
    holds = [_number(item.get("actual_hold_seconds")) for item in closed]
    return {
        "enabled": bool(WALLET_ADDRESS and API_KEY),
        "initialized": bool(state.get("initialized")),
        "paper_only": True,
        "source_wallet_label": "tracked_public_wallet",
        "paper_buy_usd": BUY_USD,
        "starting_cash_usd": _number(state.get("starting_cash_usd"), STARTING_CASH_USD),
        "max_open_positions": MAX_OPEN_POSITIONS,
        "hold_seconds": HOLD_SECONDS,
        "poll_seconds": POLL_SECONDS,
        "open_positions": len(open_positions),
        "closed_positions": len(closed),
        "source_sell_signals": len(state.get("source_sells", [])),
        "mirrored_sell_events": len(state.get("realized_exits", [])),
        "source_sell_counterfactual_lots": sum(
            1 for item in closed if item.get("source_sell_exit_pnl_usd") is not None
        ),
        "source_sell_counterfactual_pnl_usd": round(sum(
            _number(item.get("source_sell_exit_pnl_usd"))
            for item in closed if item.get("source_sell_exit_pnl_usd") is not None
        ), 4),
        "skipped_trades": len(state.get("skipped_trades", [])),
        "realized_pnl_usd": round(pnl, 4),
        "win_rate_pct": round(wins / len(closed) * 100, 2) if closed else 0.0,
        "average_hold_minutes": round(sum(holds) / len(holds) / 60, 2) if holds else 0.0,
        "cash_usd": round(_number(state.get("cash_usd"), 10000.0), 4),
        "last_trade_at": state.get("last_trade_at"),
        "last_poll_at": state.get("last_poll_at"),
        "last_error": state.get("last_error"),
    }


def _monitor_loop():
    state = load_state()
    session = requests.Session()
    print(
        "WALLET MIRROR PAPER MONITOR STARTED:",
        "paper_buy_usd=", BUY_USD,
        "hold_seconds=", HOLD_SECONDS,
        "poll_seconds=", POLL_SECONDS,
        "wallet_configured=true",
        "live_execution=false",
        flush=True,
    )
    while True:
        triggered = _HELIUS_WAKE.wait(timeout=POLL_SECONDS)
        if triggered:
            _HELIUS_WAKE.clear()
        try:
            result = poll_once(state=state, session=session)
            state["last_error"] = None
            if result.get("seeded") or result.get("buys") or result.get("sells") or result.get("closed"):
                print("WALLET MIRROR PAPER POLL:", result, "trigger=", "helius" if triggered else "fallback", flush=True)
        except Exception as error:
            state["last_error"] = type(error).__name__
            try:
                save_state(state)
            except Exception:
                pass
            status = getattr(getattr(error, "response", None), "status_code", None)
            print(
                "WALLET MIRROR PAPER POLL ERROR:",
                type(error).__name__,
                "http_status=", status,
                flush=True,
            )
        time.sleep(POLL_SECONDS)



async def _helius_ws_session():
    """Subscribe to the source wallet with free standard Solana logsSubscribe."""
    async with websockets.connect(
        HELIUS_WS_URL, ping_interval=30, ping_timeout=20, close_timeout=5,
        open_timeout=15, max_size=2**20,
    ) as ws:
        await ws.send(json.dumps({
            "jsonrpc": "2.0", "id": 1, "method": "logsSubscribe",
            "params": [{"mentions": [WALLET_ADDRESS]}, {"commitment": "processed"}],
        }))
        response = json.loads(await asyncio.wait_for(ws.recv(), timeout=15))
        if "result" not in response:
            raise RuntimeError("Helius logsSubscribe rejected: " + str(response.get("error", "unknown")))
        _HELIUS_STATUS.update({"connected": True, "last_error": None})
        print("HELIUS WALLET STREAM CONNECTED: method=logsSubscribe commitment=processed", flush=True)
        async for raw in ws:
            message = json.loads(raw)
            if message.get("method") == "logsNotification":
                _HELIUS_STATUS["last_event_at"] = _utc_iso()
                _HELIUS_WAKE.set()


def _helius_listener_loop():
    """Reconnect with bounded exponential backoff; polling remains as fallback."""
    delay = 1
    while True:
        try:
            asyncio.run(_helius_ws_session())
            delay = 1
        except Exception as error:
            _HELIUS_STATUS.update({"connected": False, "last_error": type(error).__name__})
            print("HELIUS WALLET STREAM ERROR:", type(error).__name__, "retry_seconds=", delay, flush=True)
            time.sleep(delay)
            delay = min(delay * 2, 30)


def start_monitor():
    global _MONITOR_THREAD, _HELIUS_THREAD
    if not WALLET_ADDRESS:
        print("WALLET MIRROR PAPER MONITOR DISABLED: no source wallet configured", flush=True)
        return None
    if not API_KEY:
        print("WALLET MIRROR PAPER MONITOR BLOCKED: SOLANA_TRACKER_API_KEY missing", flush=True)
        return None
    if not _valid_wallet(WALLET_ADDRESS):
        print("WALLET MIRROR PAPER MONITOR BLOCKED: invalid source wallet address", flush=True)
        return None
    if _MONITOR_THREAD and _MONITOR_THREAD.is_alive():
        return _MONITOR_THREAD
    try:
        load_state()
    except Exception as error:
        print("WALLET MIRROR PAPER MONITOR BLOCKED:", type(error).__name__, flush=True)
        return None
    if HELIUS_API_KEY and (_HELIUS_THREAD is None or not _HELIUS_THREAD.is_alive()):
        _HELIUS_THREAD = threading.Thread(
            target=_helius_listener_loop, name="helius-wallet-stream", daemon=True
        )
        _HELIUS_THREAD.start()
    else:
        print("HELIUS WALLET STREAM DISABLED: HELIUS_API_KEY missing; polling fallback active", flush=True)
    _MONITOR_THREAD = threading.Thread(
        target=_monitor_loop, name="solana-wallet-mirror-paper", daemon=True
    )
    _MONITOR_THREAD.start()
    return _MONITOR_THREAD
