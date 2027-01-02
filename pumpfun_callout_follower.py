"""Pump.fun caller-following paper strategy.

Uses Pump.fun's read-only caller leaderboard and callout feed. It never signs,
submits, or broadcasts a trade. A paper entry is opened only when a caller meets
the historical-performance and tail-buyer tests and the exact callout wallet can
be resolved. A paper position closes when that same wallet sells that mint.
"""
from __future__ import annotations

import json
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import requests
import websockets

API = "https://api.pump.fun/v1"
STREAM = API + "/home-feed/new/stream"
PUMPPORTAL = "wss://pumpportal.fun/api/data"
STATE_PATH = os.environ.get("PUMP_FUN_CALLOUT_STATE_PATH", "/data/pumpfun_callout_state.json")
STARTING_CASH_SOL = float(os.environ.get("PUMP_FUN_CALLOUT_STARTING_SOL", "1.0"))
BUY_SOL = float(os.environ.get("PUMP_FUN_CALLOUT_BUY_SOL", "0.01"))
MIN_CALLOUTS = int(os.environ.get("PUMP_FUN_CALLER_MIN_CALLOUTS", "20"))
MIN_12X_RATE = float(os.environ.get("PUMP_FUN_CALLER_MIN_12X_PERCENT", "70"))
MIN_MEDIAN_MULTIPLE = float(os.environ.get("PUMP_FUN_CALLER_MIN_MEDIAN_MULTIPLE", "1.2"))
MIN_TAIL_BUYERS = int(os.environ.get("PUMP_FUN_CALLER_MIN_TAIL_BUYERS", "10"))
MAX_OPEN = int(os.environ.get("PUMP_FUN_CALLOUT_MAX_OPEN", "20"))
SLIPPAGE = 0.01
BASE58 = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")
_LOCK = threading.RLock()
_SESSION = requests.Session()


def _valid_wallet(value):
    return isinstance(value, str) and 32 <= len(value) <= 44 and all(c in BASE58 for c in value)


def _new_state():
    return {"cash_sol": STARTING_CASH_SOL, "positions": {}, "trades": [],
            "callers": {}, "wallet_to_caller": {}, "seen_callouts": [],
            "last_event_id": None}


def load_state(path=None):
    path = path or STATE_PATH
    if not os.path.exists(path):
        return _new_state()
    with open(path, "r", encoding="utf-8") as f:
        state = json.load(f)
    if not isinstance(state, dict):
        raise ValueError("caller-following state must be an object")
    for key, value in _new_state().items():
        state.setdefault(key, value)
    if not isinstance(state["positions"], dict) or not isinstance(state["trades"], list):
        raise ValueError("caller-following ledger has invalid collections")
    return state


def save_state(state, path=None):
    path = path or STATE_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    temp = path + ".tmp"
    with open(temp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True, allow_nan=False)
    os.replace(temp, path)


def qualifies(row, stats):
    """Require a substantial repeat sample, repeatable price lift, and real tail buying."""
    calls = row.get("totalCallouts")
    tracked = row.get("calloutsWithMultiple")
    lift_rate = row.get("onePointTwoXPercent")
    median = row.get("medianMultiple")
    monthly = stats.get("monthly") if isinstance(stats, dict) else None
    if not isinstance(monthly, dict):
        return False
    buyers = monthly.get("tailUniqueBuyers")
    volume = monthly.get("tailVolumeUsd")
    return (
        isinstance(calls, (int, float)) and calls >= MIN_CALLOUTS
        and isinstance(tracked, (int, float)) and tracked >= MIN_CALLOUTS
        and isinstance(lift_rate, (int, float)) and lift_rate >= MIN_12X_RATE
        and isinstance(median, (int, float)) and median >= MIN_MEDIAN_MULTIPLE
        and isinstance(buyers, (int, float)) and buyers >= MIN_TAIL_BUYERS
        and isinstance(volume, (int, float)) and volume > 0
    )


class PumpFunCalloutFollower:
    def __init__(self, env=None, session=None, price_reader=None):
        self.env = os.environ if env is None else env
        self.session = session or _SESSION
        self.price_reader = price_reader or self._read_price
        self._stop = threading.Event()
        self._thread = None
        self._status = {"enabled": False, "callout_stream_connected": False,
                        "wallet_stream_connected": False, "qualifying_callers": 0,
                        "paper_open_positions": 0, "last_error": None}
        self._state = None

    def _headers(self):
        key = str(self.env.get("PUMP_FUN_API_KEY", "")).strip()
        if not key:
            raise RuntimeError("PUMP_FUN_API_KEY is not configured")
        return {"Authorization": "Bearer " + key, "Accept": "application/json"}

    def _get(self, path, params=None):
        for attempt in range(5):
            response = self.session.get(API + path, params=params, headers=self._headers(), timeout=20)
            if response.status_code == 429 or response.status_code >= 500:
                if attempt == 4:
                    response.raise_for_status()
                wait = float(response.headers.get("Retry-After", "2"))
                time.sleep(max(1.0, min(wait, 30.0)))
                continue
            response.raise_for_status()
            payload = response.json()
            if not isinstance(payload, dict):
                raise ValueError("unexpected Pump.fun API response")
            return payload
        raise RuntimeError("Pump.fun API retry limit reached")

    def _leaderboard(self, period="1m"):
        callers, cursor, generated = {}, None, None
        for _ in range(100):
            params = {"period": period, "sort": "totalCallouts", "limit": 100}
            if cursor:
                params["cursor"] = cursor
            page = self._get("/callout-leaderboard", params)
            if generated is None:
                generated = page.get("generatedAt")
            elif page.get("generatedAt") != generated:
                raise RuntimeError("caller leaderboard rebuilt during pagination; retry next cycle")
            for row in page.get("entries", []):
                if isinstance(row, dict) and row.get("userId"):
                    callers[row["userId"]] = row
            cursor = page.get("nextCursor")
            if not cursor:
                break
        return callers

    def _caller_stats(self, wallet_address):
        return self._get("/users/" + wallet_address + "/callout-stats")

    def _caller_callouts(self, user_id):
        rows, token = [], None
        for _ in range(3):
            params = {"sortBy": "TIMESTAMP", "sortOrder": "DESC", "limit": 100}
            if token:
                params["pageToken"] = token
            page = self._get("/callout/list/" + user_id, params)
            batch = page.get("callouts", page.get("items", []))
            if isinstance(batch, list):
                rows.extend(x for x in batch if isinstance(x, dict))
            token = page.get("nextPageToken") or ""
            if not token:
                break
        return rows

    def refresh_callers_once(self):
        # Use the 7-day board to ensure a caller is still active, then the
        # 30-day board for a meaningful repeatability sample.
        active_board = self._leaderboard(period="1w")
        board = self._leaderboard(period="1m")
        active_counts = {
            user_id: row.get("totalCallouts")
            for user_id, row in active_board.items()
            if isinstance(row.get("totalCallouts"), (int, float))
        }
        eligible = {}
        for user_id, row in board.items():
            active_callouts = active_counts.get(user_id, 0)
            if active_callouts < 5:
                continue
            if ((row.get("totalCallouts") or 0) < MIN_CALLOUTS
                    or (row.get("calloutsWithMultiple") or 0) < MIN_CALLOUTS
                    or (row.get("onePointTwoXPercent") or 0) < MIN_12X_RATE
                    or (row.get("medianMultiple") or 0) < MIN_MEDIAN_MULTIPLE):
                continue
            wallet_address = row.get("walletAddress")
            if not _valid_wallet(wallet_address):
                continue
            stats = self._caller_stats(wallet_address)
            if not qualifies(row, stats):
                continue
            callouts = self._caller_callouts(user_id)
            wallets = set()
            for callout in callouts:
                wallet = callout.get("userId")
                if _valid_wallet(wallet):
                    wallets.add(wallet)
            eligible[user_id] = {
                "user_id": user_id, "username": row.get("username"),
                "active_callouts_7d": active_callouts,
                "total_callouts_30d": row.get("totalCallouts"),
                "tracked_callouts_30d": row.get("calloutsWithMultiple"),
                "one_point_two_x_percent": row.get("onePointTwoXPercent"),
                "median_multiple": row.get("medianMultiple"),
                "average_time_to_peak_ms": row.get("averageTimeToPeakMs"),
                "tail_unique_buyers": (stats.get("monthly") or {}).get("tailUniqueBuyers"),
                "tail_volume_usd": (stats.get("monthly") or {}).get("tailVolumeUsd"),
                "wallets": sorted(wallets),
                "refreshed_at": datetime.now(timezone.utc).isoformat(),
            }
        with _LOCK:
            self._state["callers"] = eligible
            mapping = {}
            for caller_id, caller in eligible.items():
                for wallet in caller["wallets"]:
                    mapping[wallet] = caller_id
            self._state["wallet_to_caller"] = mapping
            save_state(self._state)
        self._status["qualifying_callers"] = len(eligible)
        ranked = sorted(
            eligible.values(),
            key=lambda item: (
                item.get("one_point_two_x_percent") or 0,
                item.get("median_multiple") or 0,
                item.get("active_callouts_7d") or 0,
                item.get("tail_volume_usd") or 0,
            ),
            reverse=True,
        )
        self._status["top_callers"] = [
            {
                "username": item.get("username"),
                "active_callouts_7d": item.get("active_callouts_7d"),
                "tracked_callouts_30d": item.get("tracked_callouts_30d"),
                "hit_rate_1_2x_pct": item.get("one_point_two_x_percent"),
                "median_peak_multiple": item.get("median_multiple"),
                "average_time_to_peak_ms": item.get("average_time_to_peak_ms"),
                "tail_unique_buyers_30d": item.get("tail_unique_buyers"),
                "tail_volume_usd_30d": item.get("tail_volume_usd"),
            }
            for item in ranked[:10]
        ]
        return eligible

    def _resolve_callout_wallet(self, caller_id, event):
        callout = ((event.get("position") or {}).get("callout") or {})
        callout_id = callout.get("calloutId") or callout.get("id") or event.get("calloutId")
        mint = event.get("coinMint") or event.get("mint")
        created = callout.get("createdAt") or event.get("createdAt")
        rows = self._caller_callouts(caller_id)
        for row in rows:
            if callout_id and row.get("calloutId") == callout_id:
                wallet = row.get("userId")
                return wallet if _valid_wallet(wallet) else None
        candidates = [r for r in rows if r.get("coinMint") == mint and _valid_wallet(r.get("userId"))]
        if created is not None and candidates:
            try:
                target = float(created)
                if target < 10_000_000_000:
                    target *= 1000
                candidates.sort(key=lambda r: abs(float(r.get("createdAt", 0)) - target))
            except (TypeError, ValueError):
                pass
        return candidates[0].get("userId") if candidates else None

    def _read_price(self, mint):
        import pumpfun_paper
        for reader in (
            pumpfun_paper.solana_bonding_curve_price,
            pumpfun_paper.pumpfun_bonding_curve_price,
            pumpfun_paper.dexscreener_sol_price,
        ):
            try:
                price = reader(mint)
                if isinstance(price, (int, float)) and price > 0:
                    return float(price)
            except Exception:
                continue
        return None

    def process_callout(self, event):
        if not isinstance(event, dict) or event.get("chain") not in (None, "solana"):
            return "ignored"
        position = event.get("position") or {}
        caller_id = position.get("userId") or (position.get("callout") or {}).get("author", {}).get("userId")
        mint = event.get("coinMint") or event.get("mint")
        if not caller_id or not isinstance(mint, str) or not mint:
            return "ignored"
        with _LOCK:
            caller = self._state["callers"].get(caller_id)
            if not caller:
                return "caller_not_qualified"
            callout_id = ((position.get("callout") or {}).get("calloutId")
                          or (position.get("callout") or {}).get("id")
                          or event.get("calloutId"))
            identity = str(callout_id or (caller_id + ":" + mint + ":" + str(event.get("marketCap"))))
            if identity in self._state["seen_callouts"]:
                return "duplicate"
        wallet = self._resolve_callout_wallet(caller_id, event)
        if not _valid_wallet(wallet):
            return "source_wallet_unresolved"
        with _LOCK:
            caller_wallets = set(caller.get("wallets", []))
            if wallet not in caller_wallets:
                caller_wallets.add(wallet)
                caller["wallets"] = sorted(caller_wallets)
                self._state["wallet_to_caller"][wallet] = caller_id
                save_state(self._state)
        price = self.price_reader(mint)
        if price is None or price <= 0:
            return "paper_price_unavailable"
        with _LOCK:
            if mint in self._state["positions"]:
                return "position_already_open"
            if len(self._state["positions"]) >= MAX_OPEN:
                return "open_position_limit"
            budget = min(BUY_SOL, float(self._state["cash_sol"]))
            if budget <= 0:
                return "paper_cash_empty"
            position_record = {
                "mint": mint, "caller_id": caller_id, "caller_name": caller.get("username"),
                "source_wallet": wallet, "entry_price_sol": price, "tokens": budget / price,
                "cost_sol": budget, "opened_at": datetime.now(timezone.utc).isoformat(),
                "callout_id": identity, "status": "paper_open",
            }
            self._state["cash_sol"] = round(float(self._state["cash_sol"]) - budget, 12)
            self._state["positions"][mint] = position_record
            self._state["trades"].append(dict(position_record))
            self._state["seen_callouts"].append(identity)
            self._state["seen_callouts"] = self._state["seen_callouts"][-50000:]
            save_state(self._state)
        return "paper_bought"

    def process_source_trade(self, event):
        if not isinstance(event, dict) or event.get("txType") != "sell":
            return "ignored"
        mint, wallet = event.get("mint"), event.get("traderPublicKey")
        with _LOCK:
            position = self._state["positions"].get(mint)
            if not isinstance(position, dict) or position.get("source_wallet") != wallet:
                return "ignored"
        price = self.price_reader(mint)
        if price is None or price <= 0:
            return "source_sold_price_unavailable"
        with _LOCK:
            position = self._state["positions"].get(mint)
            if not isinstance(position, dict) or position.get("source_wallet") != wallet:
                return "ignored"
            proceeds = position["tokens"] * price * (1 - SLIPPAGE)
            pnl = proceeds - position["cost_sol"]
            sold = dict(position)
            sold.update({"status": "paper_sold", "sold_at": datetime.now(timezone.utc).isoformat(),
                         "exit_price_sol": price, "exit_proceeds_sol": proceeds,
                         "realized_pnl_sol": pnl, "exit_reason": "caller_wallet_sold"})
            self._state["cash_sol"] = round(float(self._state["cash_sol"]) + proceeds, 12)
            self._state["trades"].append(sold)
            del self._state["positions"][mint]
            save_state(self._state)
        return "paper_sold"

    def _known_source_wallets(self):
        """Return every caller wallet so subscriptions survive websocket reconnects."""
        with _LOCK:
            mapping = self._state.get("wallet_to_caller", {}) if isinstance(self._state, dict) else {}
            return sorted(wallet for wallet in mapping if _valid_wallet(wallet))

    def _backfill_recent_callouts(self):
        """Recover the current New feed after Pump.fun reports a stream reset."""
        page = self._get("/home-feed/new")
        coins = page.get("coins", [])
        if not isinstance(coins, list):
            raise ValueError("unexpected Pump.fun New feed response")
        outcomes = []
        for event in coins:
            if isinstance(event, dict):
                outcome = self.process_callout(event)
                outcomes.append(outcome)
        return outcomes

    def _callout_stream(self):
        delay = 2
        while not self._stop.is_set():
            try:
                headers = self._headers()
                headers["Accept"] = "text/event-stream"
                last_id = self._state.get("last_event_id")
                if last_id:
                    headers["Last-Event-ID"] = last_id
                with self.session.get(STREAM, headers=headers, stream=True, timeout=(15, 45)) as response:
                    response.raise_for_status()
                    self._status["callout_stream_connected"] = True
                    event_name, data, event_id = "message", [], None
                    for raw in response.iter_lines(decode_unicode=True):
                        if self._stop.is_set():
                            break
                        line = raw or ""
                        if line.startswith("id: "):
                            event_id = line[4:]
                        elif line.startswith("event: "):
                            event_name = line[7:]
                        elif line.startswith("data: "):
                            data.append(line[6:])
                        elif line == "":
                            if event_name == "callout" and data:
                                try:
                                    outcome = self.process_callout(json.loads("\n".join(data)))
                                    if outcome != "ignored":
                                        print("PUMP.FUN CALLER PAPER EVENT:", outcome, flush=True)
                                except Exception as error:
                                    self._status["last_error"] = type(error).__name__
                            elif event_name == "reset":
                                try:
                                    recovered = self._backfill_recent_callouts()
                                    print("PUMP.FUN CALLER FEED RESET RECOVERY:", len(recovered), "events", flush=True)
                                except Exception as error:
                                    self._status["last_error"] = type(error).__name__
                            if event_id:
                                with _LOCK:
                                    self._state["last_event_id"] = event_id
                                    save_state(self._state)
                            event_name, data, event_id = "message", [], None
                    delay = 2
            except Exception as error:
                self._status["last_error"] = type(error).__name__
                self._status["callout_stream_connected"] = False
                self._stop.wait(delay)
                delay = min(delay * 2, 30)
            finally:
                self._status["callout_stream_connected"] = False

    def source_wallets_to_watch(self):
        """Wallets to subscribe through the shared PumpPortal connection."""
        return self._known_source_wallets()

    def set_wallet_stream_connected(self, connected):
        self._status["wallet_stream_connected"] = bool(connected)

    def run_forever(self):
        if not str(self.env.get("PUMP_FUN_API_KEY", "")).strip():
            self._status.update(enabled=False, last_error="pump_fun_api_key_missing")
            print("PUMP.FUN CALLER FOLLOWER DISABLED: PUMP_FUN_API_KEY missing", flush=True)
            return
        if not str(self.env.get("PUMPPORTAL_API_KEY", "")).strip():
            self._status.update(enabled=False, last_error="pumpportal_api_key_missing")
            print("PUMP.FUN CALLER FOLLOWER DISABLED: PUMPPORTAL_API_KEY missing", flush=True)
            return
        self._state = load_state()
        self._status["enabled"] = True
        stream = threading.Thread(target=self._callout_stream, name="pumpfun-callout-feed", daemon=True)
        stream.start()
        next_refresh = 0
        while not self._stop.is_set():
            try:
                if time.time() >= next_refresh:
                    self.refresh_callers_once()
                    next_refresh = time.time() + 300
                # Account trades are consumed by pumpfun_paper's existing shared
                # PumpPortal socket; never open a second socket for this strategy.
                self._stop.wait(1)
            except Exception as error:
                self._status["last_error"] = type(error).__name__
                self._stop.wait(3)

    def start(self):
        if not str(self.env.get("PUMP_FUN_API_KEY", "")).strip():
            self._status.update(enabled=False, last_error="pump_fun_api_key_missing")
            return None
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._thread = threading.Thread(target=self.run_forever, name="pumpfun-caller-follower", daemon=True)
        self._thread.start()
        return self._thread

    def stop(self):
        self._stop.set()
        return self._thread

    def status(self):
        return {**self._status, "paper_only": True, "live_orders_enabled": False,
                "paper_open_positions": len((self._state or {}).get("positions", {}))}


_MONITOR = None


def start_monitor():
    global _MONITOR
    if _MONITOR is None:
        _MONITOR = PumpFunCalloutFollower()
    return _MONITOR.start()


def monitor_status():
    if _MONITOR is None:
        return {"enabled": bool(os.environ.get("PUMP_FUN_API_KEY")),
                "paper_only": True, "live_orders_enabled": False,
                "last_error": "monitor_not_started"}
    return _MONITOR.status()


def source_wallets_to_watch():
    return _MONITOR.source_wallets_to_watch() if _MONITOR is not None else []


def process_source_trade(event):
    return _MONITOR.process_source_trade(event) if _MONITOR is not None else "ignored"


def set_wallet_stream_connected(connected):
    if _MONITOR is not None:
        _MONITOR.set_wallet_stream_connected(connected)
