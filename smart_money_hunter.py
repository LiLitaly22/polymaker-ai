"""Read-only 72-hour watch of three selected Solana wallets with an isolated paper mirror.

Uses Solana Tracker Wallet Trades V2 REST polling. It never creates or submits
blockchain transactions and never imports trading/execution modules.
"""
import json
import os
import sqlite3
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

API_BASE = "https://data.solanatracker.io"
WATCHED_WALLETS = (
    "Fvg7nexyiy9PtXrEfdrfHX55gzUxnXZC8UbhgtT9sB6e",
    "CekgnQ8uXndjwpM2RpSitgr46USTieTNJ3Zs6VkEm3qN",
    "Bwdh18LjinKvmaaygPVukBpjisPy1VkrnzKUAYuzHuNc",
)
STUDY_SECONDS = 72 * 60 * 60
POLL_SECONDS = 60 * 60
RETRY_SECONDS = 15 * 60
OVERLAP_SECONDS = 120
PAGE_LIMIT = 500
MAX_PAGES_PER_WALLET = 4
PAPER_BUY_USD = 3.0
DEFAULT_DB_PATH = "/data/smart_money_hunter.sqlite3"


class HunterError(Exception):
    pass


def _finite_positive(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    if number <= 0 or number != number or number == float("inf"):
        return None
    return number


def _trade_key(wallet, trade):
    return "|".join(str(part) for part in (
        wallet, trade.get("tx"), trade.get("swapIndex", 0),
        trade.get("token"), str(trade.get("type", "")).lower(),
    ))


def _normalize_trade(wallet, trade):
    """Accept only swaps owned by the watched wallet, not fee-payer-only matches."""
    if not isinstance(trade, dict) or trade.get("owner") != wallet:
        return None
    side = str(trade.get("type", "")).lower()
    mint = trade.get("token")
    tx = trade.get("tx")
    try:
        timestamp_ms = int(trade.get("time"))
        slot = int(trade.get("slot", 0) or 0)
        swap_index = int(trade.get("swapIndex", 0) or 0)
    except (TypeError, ValueError):
        return None
    amount = _finite_positive(trade.get("amount"))
    price = _finite_positive(trade.get("priceUsd"))
    if side not in ("buy", "sell") or not mint or not tx or timestamp_ms <= 0 or not amount:
        return None
    return {
        "wallet": wallet,
        "tx": str(tx),
        "swap_index": swap_index,
        "slot": slot,
        "time_ms": timestamp_ms,
        "side": side,
        "mint": str(mint),
        "amount": amount,
        "price_usd": price,
        "volume_usd": _finite_positive(trade.get("volumeUsd")),
        "market_cap_usd": _finite_positive(trade.get("marketCapUsd")),
        "quote_amount": _finite_positive(trade.get("quoteAmount")),
        "quote_token": trade.get("quoteToken"),
        "program": trade.get("program"),
        "platform": trade.get("platform"),
        "pools": trade.get("pools") if isinstance(trade.get("pools"), list) else [],
        "fee_usd": _finite_positive((trade.get("fees") or {}).get("totalUsd"))
            if isinstance(trade.get("fees"), dict) else None,
        "price_estimated": bool(trade.get("priceEstimated")),
        "raw": trade,
    }


class SmartMoneyHunter:
    def __init__(self, db_path=None, env=None, clock=None, opener=None):
        self.env = os.environ if env is None else env
        self.db_path = db_path or self.env.get("SMART_MONEY_HUNTER_DB_PATH", DEFAULT_DB_PATH)
        self.clock = clock or time.time
        self.opener = opener or urlopen
        self._lock = threading.RLock()
        self._status = {
            "enabled": self._enabled(),
            "configured": bool(self.env.get("SOLANA_TRACKER_API_KEY", "").strip()),
            "running": False,
            "state": "disabled",
            "last_error": None,
        }
        self._stop = threading.Event()
        self._thread = None
        self._initialize()

    def _enabled(self):
        return str(self.env.get("SMART_MONEY_HUNTER_ENABLED", "false")).strip().lower() == "true"

    def _connect(self):
        parent = os.path.dirname(self.db_path)
        if parent:
            os.makedirs(parent, exist_ok=True)
        connection = sqlite3.connect(self.db_path, timeout=20)
        connection.row_factory = sqlite3.Row
        connection.execute("PRAGMA journal_mode=WAL")
        connection.execute("PRAGMA busy_timeout=20000")
        return connection

    def _initialize(self):
        with self._connect() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS meta (
                    key TEXT PRIMARY KEY,
                    value TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS trades (
                    event_key TEXT PRIMARY KEY,
                    wallet TEXT NOT NULL,
                    tx TEXT NOT NULL,
                    swap_index INTEGER NOT NULL,
                    slot INTEGER NOT NULL,
                    time_ms INTEGER NOT NULL,
                    side TEXT NOT NULL,
                    mint TEXT NOT NULL,
                    amount REAL NOT NULL,
                    price_usd REAL,
                    volume_usd REAL,
                    market_cap_usd REAL,
                    quote_amount REAL,
                    quote_token TEXT,
                    program TEXT,
                    platform TEXT,
                    pools_json TEXT NOT NULL,
                    fee_usd REAL,
                    price_estimated INTEGER NOT NULL,
                    raw_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS idx_trades_time ON trades(time_ms);
                CREATE INDEX IF NOT EXISTS idx_trades_wallet_mint ON trades(wallet, mint);
                CREATE TABLE IF NOT EXISTS paper_positions (
                    wallet TEXT NOT NULL,
                    mint TEXT NOT NULL,
                    wallet_qty REAL NOT NULL DEFAULT 0,
                    paper_qty REAL NOT NULL DEFAULT 0,
                    paper_cost_usd REAL NOT NULL DEFAULT 0,
                    realized_pnl_usd REAL NOT NULL DEFAULT 0,
                    last_price_usd REAL,
                    paper_buy_count INTEGER NOT NULL DEFAULT 0,
                    paper_sell_count INTEGER NOT NULL DEFAULT 0,
                    PRIMARY KEY(wallet, mint)
                );
                CREATE TABLE IF NOT EXISTS poll_runs (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    started_at INTEGER NOT NULL,
                    finished_at INTEGER NOT NULL,
                    wallets_ok INTEGER NOT NULL,
                    trades_seen INTEGER NOT NULL,
                    error TEXT
                );
            """)

    def _meta(self, key):
        with self._connect() as db:
            row = db.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
        return row["value"] if row else None

    def _set_meta(self, key, value):
        with self._connect() as db:
            db.execute(
                "INSERT INTO meta(key,value) VALUES(?,?) "
                "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (key, str(value)),
            )

    def _fetch_wallet_trades(self, wallet, time_from):
        api_key = self.env.get("SOLANA_TRACKER_API_KEY", "").strip()
        if not api_key:
            raise HunterError("api_key_missing")
        collected = []
        cursor = None
        for page_number in range(MAX_PAGES_PER_WALLET):
            params = {
                "limit": PAGE_LIMIT,
                "sortDirection": "ASC",
                "time_from": max(0, int(time_from)),
                "fields": "full",
            }
            if cursor:
                params["cursor"] = cursor
            url = f"{API_BASE}/v2/wallet/{wallet}/trades?{urlencode(params)}"
            request = Request(url, headers={
                "x-api-key": api_key,
                "Accept": "application/json",
                "User-Agent": "PolyMaker-SmartMoneyHunter/1.0",
            })
            try:
                with self.opener(request, timeout=25) as response:
                    payload = json.loads(response.read().decode("utf-8"))
            except HTTPError as error:
                raise HunterError(f"provider_http_{error.code}") from None
            except (URLError, TimeoutError):
                raise HunterError("provider_network_error") from None
            except (UnicodeDecodeError, json.JSONDecodeError):
                raise HunterError("provider_invalid_json") from None
            if not isinstance(payload, dict) or not isinstance(payload.get("trades"), list):
                raise HunterError("provider_unexpected_schema")
            collected.extend(payload["trades"])
            if not payload.get("hasNextPage"):
                break
            cursor = payload.get("nextCursor")
            if not cursor:
                raise HunterError("provider_cursor_missing")
        else:
            raise HunterError("page_limit_reached")
        return collected

    def _save_trade_and_mirror(self, db, row, study_start):
        if row["time_ms"] < study_start * 1000:
            return False
        key = _trade_key(row["wallet"], row["raw"])
        inserted = db.execute(
            """INSERT OR IGNORE INTO trades(
                event_key,wallet,tx,swap_index,slot,time_ms,side,mint,amount,
                price_usd,volume_usd,market_cap_usd,quote_amount,quote_token,
                program,platform,pools_json,fee_usd,price_estimated,raw_json
            ) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                key, row["wallet"], row["tx"], row["swap_index"], row["slot"],
                row["time_ms"], row["side"], row["mint"], row["amount"],
                row["price_usd"], row["volume_usd"], row["market_cap_usd"],
                row["quote_amount"], row["quote_token"], row["program"],
                row["platform"], json.dumps(row["pools"]), row["fee_usd"],
                int(row["price_estimated"]), json.dumps(row["raw"], separators=(",", ":")),
            ),
        ).rowcount
        if not inserted:
            return False

        current = db.execute(
            "SELECT * FROM paper_positions WHERE wallet=? AND mint=?",
            (row["wallet"], row["mint"]),
        ).fetchone()
        if current is None:
            db.execute(
                "INSERT INTO paper_positions(wallet,mint) VALUES(?,?)",
                (row["wallet"], row["mint"]),
            )
            current = db.execute(
                "SELECT * FROM paper_positions WHERE wallet=? AND mint=?",
                (row["wallet"], row["mint"]),
            ).fetchone()

        wallet_qty = float(current["wallet_qty"])
        paper_qty = float(current["paper_qty"])
        cost = float(current["paper_cost_usd"])
        realized = float(current["realized_pnl_usd"])
        price = row["price_usd"]

        if row["side"] == "buy":
            wallet_qty += row["amount"]
            if price:
                paper_qty += PAPER_BUY_USD / price
                cost += PAPER_BUY_USD
            db.execute(
                """UPDATE paper_positions SET wallet_qty=?,paper_qty=?,paper_cost_usd=?,
                   last_price_usd=COALESCE(?,last_price_usd),paper_buy_count=paper_buy_count+1
                   WHERE wallet=? AND mint=?""",
                (wallet_qty, paper_qty, cost, price, row["wallet"], row["mint"]),
            )
        else:
            # If the observed wallet position was opened before this study, do not
            # invent a paper position or short-sale it. Preserve the sell event only.
            if wallet_qty > 0 and paper_qty > 0:
                fraction = min(1.0, row["amount"] / wallet_qty)
                paper_sold = paper_qty * fraction
                cost_released = cost * fraction
                proceeds = paper_sold * price if price else 0.0
                realized += proceeds - cost_released
                wallet_qty = max(0.0, wallet_qty - row["amount"])
                paper_qty = max(0.0, paper_qty - paper_sold)
                cost = max(0.0, cost - cost_released)
                db.execute(
                    """UPDATE paper_positions SET wallet_qty=?,paper_qty=?,paper_cost_usd=?,
                       realized_pnl_usd=?,last_price_usd=COALESCE(?,last_price_usd),
                       paper_sell_count=paper_sell_count+1 WHERE wallet=? AND mint=?""",
                    (wallet_qty, paper_qty, cost, realized, price, row["wallet"], row["mint"]),
                )
            else:
                db.execute(
                    "UPDATE paper_positions SET wallet_qty=MAX(0,wallet_qty-?),"
                    "last_price_usd=COALESCE(?,last_price_usd) WHERE wallet=? AND mint=?",
                    (row["amount"], price, row["wallet"], row["mint"]),
                )
        return True

    def poll_once(self):
        if not self._enabled():
            raise HunterError("disabled")
        if not self.env.get("SOLANA_TRACKER_API_KEY", "").strip():
            raise HunterError("api_key_missing")
        now = int(self.clock())
        existing_start = self._meta("study_started_at")
        last_poll = self._meta("last_successful_poll_at")
        first_poll = existing_start is None
        cycle_start = now if first_poll else int(existing_start)
        time_from = max(0, now - 60) if first_poll else max(0, int(last_poll or existing_start) - OVERLAP_SECONDS)

        all_rows = []
        wallet_success = 0
        for wallet in WATCHED_WALLETS:
            trades = self._fetch_wallet_trades(wallet, time_from)
            wallet_success += 1
            for trade in trades:
                normalized = _normalize_trade(wallet, trade)
                if normalized:
                    all_rows.append(normalized)

        if first_poll:
            study_start = cycle_start
            self._set_meta("study_started_at", study_start)
        else:
            study_start = int(existing_start)

        all_rows.sort(key=lambda item: (
            item["time_ms"], item["slot"], item["swap_index"], item["wallet"], item["mint"]
        ))
        inserted = 0
        with self._connect() as db:
            for row in all_rows:
                inserted += int(self._save_trade_and_mirror(db, row, study_start))
            db.execute(
                "INSERT INTO poll_runs(started_at,finished_at,wallets_ok,trades_seen,error) "
                "VALUES(?,?,?,?,NULL)",
                (now, int(self.clock()), wallet_success, len(all_rows)),
            )
        self._set_meta("last_successful_poll_at", int(self.clock()))
        self._set_meta("last_successful_poll_iso", time.strftime(
            "%Y-%m-%dT%H:%M:%SZ", time.gmtime(self.clock())
        ))
        with self._lock:
            self._status.update({
                "enabled": True, "configured": True, "running": True,
                "state": "observing", "last_error": None,
                "last_poll_at": int(self.clock()), "last_poll_trades_seen": len(all_rows),
                "last_poll_new_events": inserted, "wallets_checked": wallet_success,
            })
        print(
            "SMART MONEY HUNTER POLL OK:",
            f"wallets={wallet_success}", f"trades_seen={len(all_rows)}",
            f"new_events={inserted}", "mode=read_only_paper_only", flush=True,
        )
        return {"wallets_checked": wallet_success, "trades_seen": len(all_rows),
                "new_events": inserted, "study_started_at": study_start}

    def status(self):
        with self._lock:
            result = dict(self._status)
        result["enabled"] = self._enabled()
        result["configured"] = bool(self.env.get("SOLANA_TRACKER_API_KEY", "").strip())
        started = self._meta("study_started_at")
        last = self._meta("last_successful_poll_at")
        result["study_started_at"] = int(started) if started else None
        result["study_ends_at"] = int(started) + STUDY_SECONDS if started else None
        result["last_successful_poll_at"] = int(last) if last else None
        if started:
            remaining = max(0, int(started) + STUDY_SECONDS - int(self.clock()))
            result["remaining_seconds"] = remaining
            result["state"] = "complete" if remaining == 0 else (
                "observing" if result.get("last_error") is None else "degraded"
            )
        elif not result["enabled"]:
            result["state"] = "disabled"
        elif not result["configured"]:
            result["state"] = "waiting_for_api_key"
        else:
            result["state"] = result.get("state", "starting")
        with self._connect() as db:
            result["trade_events"] = db.execute("SELECT COUNT(*) FROM trades").fetchone()[0]
            result["paper_positions"] = db.execute(
                "SELECT COUNT(*) FROM paper_positions WHERE paper_qty > 0"
            ).fetchone()[0]
            result["realized_paper_pnl_usd"] = round(db.execute(
                "SELECT COALESCE(SUM(realized_pnl_usd),0) FROM paper_positions"
            ).fetchone()[0], 6)
            result["watched_wallets"] = len(WATCHED_WALLETS)
        result.update({
            "execution_enabled": False,
            "live_orders_enabled": False,
            "paper_buy_usd_per_observed_buy": PAPER_BUY_USD,
            "poll_interval_seconds": POLL_SECONDS,
            "api_calls_per_hour_expected": len(WATCHED_WALLETS),
            "database_path": self.db_path,
        })
        return result

    def _run(self):
        with self._lock:
            self._status.update({"running": True, "state": "starting"})
        while not self._stop.is_set():
            try:
                current = self._meta("study_started_at")
                if current and int(self.clock()) >= int(current) + STUDY_SECONDS:
                    with self._lock:
                        self._status.update({"state": "complete", "running": False})
                    print("SMART MONEY HUNTER 72-HOUR STUDY COMPLETE", flush=True)
                    return
                self.poll_once()
                delay = POLL_SECONDS
            except Exception as error:
                reason = str(error) if isinstance(error, HunterError) else type(error).__name__
                with self._lock:
                    self._status.update({
                        "running": True, "state": "degraded", "last_error": reason,
                    })
                print("SMART MONEY HUNTER POLL FAILED SAFELY:", reason, flush=True)
                delay = RETRY_SECONDS
            self._stop.wait(delay)
        with self._lock:
            self._status.update({"running": False, "state": "stopped"})

    def start(self):
        if not self._enabled():
            print("SMART MONEY HUNTER DISABLED: SMART_MONEY_HUNTER_ENABLED is not true", flush=True)
            return None
        if not self.env.get("SOLANA_TRACKER_API_KEY", "").strip():
            print("SMART MONEY HUNTER WAITING: SOLANA_TRACKER_API_KEY missing", flush=True)
            return None
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._thread = threading.Thread(
            target=self._run, name="smart-money-hunter-72h", daemon=True
        )
        self._thread.start()
        return self._thread

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=3)
