"""Isolated PumpPortal-to-candle runner for the single-mint paper scalper.

No wallet, RPC, swap, or live-order code is imported or called. A Railway
volume must be mounted at PAPER_STATE_DIR (default /data) for durable state.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import sqlite3
import time
from collections import deque
from pathlib import Path
from typing import Any

import requests
import websockets

from rhythm_scalper import DESIGNATED_MINT, ScalperConfig, evaluate_tick, new_state
from news_radar import NewsRadar

LOG = logging.getLogger("rhythm_scalper_paper")
WS_BASE = "wss://pumpportal.fun/api/data"
DEX_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/" + DESIGNATED_MINT
SOL_PRICE_URL = "https://api.binance.com/api/v3/ticker/price?symbol=SOLUSDT"


def env_float(name: str, default: float) -> float:
    try:
        value = float(os.getenv(name, str(default)))
    except ValueError as exc:
        raise RuntimeError(f"{name} must be numeric") from exc
    if value < 0:
        raise RuntimeError(f"{name} cannot be negative")
    return value


def config_from_env() -> ScalperConfig:
    return ScalperConfig(
        min_liquidity_usd=env_float("PAPER_MIN_LIQUIDITY_USD", 10000),
        min_volume_5m_usd=env_float("PAPER_MIN_VOLUME_5M_USD", 1000),
        min_buy_ratio=env_float("PAPER_MIN_BUY_RATIO", 0.55),
        min_relative_volume=env_float("PAPER_MIN_RELATIVE_VOLUME", 1.2),
        round_trip_cost_bps=env_float("PAPER_ROUND_TRIP_COST_BPS", 150),
        take_profit_net_bps=env_float("PAPER_TAKE_PROFIT_NET_BPS", 100),
        stop_loss_net_bps=env_float("PAPER_STOP_LOSS_NET_BPS", 200),
        max_trade_usd=3.0,
        cooldown_candles=2,
    )


class Ledger:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(path)
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.execute("PRAGMA synchronous=FULL")
        self.db.execute("""CREATE TABLE IF NOT EXISTS events (
            event_key TEXT PRIMARY KEY, received_at REAL NOT NULL, payload TEXT NOT NULL
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS candles (
            timeframe INTEGER NOT NULL, bucket INTEGER NOT NULL,
            open REAL NOT NULL, high REAL NOT NULL, low REAL NOT NULL,
            close REAL NOT NULL, volume REAL NOT NULL,
            PRIMARY KEY(timeframe, bucket)
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
            action TEXT NOT NULL, reason TEXT NOT NULL, result_json TEXT NOT NULL
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS state (
            id INTEGER PRIMARY KEY CHECK(id=1), state_json TEXT NOT NULL
        )""")
        self.db.commit()

    def load_state(self) -> dict[str, Any]:
        row = self.db.execute("SELECT state_json FROM state WHERE id=1").fetchone()
        if not row:
            return new_state()
        data = json.loads(row[0])
        if data.get("mint") != DESIGNATED_MINT:
            raise RuntimeError("Persisted paper state mint mismatch; refusing to run")
        return data

    def save_state(self, state: dict[str, Any]) -> None:
        self.db.execute("INSERT OR REPLACE INTO state(id,state_json) VALUES(1,?)",
                        (json.dumps(state, separators=(",", ":")),))
        self.db.commit()

    def seen(self, event_key: str) -> bool:
        return self.db.execute("SELECT 1 FROM events WHERE event_key=?", (event_key,)).fetchone() is not None

    def record_event(self, event_key: str, at: float, event: dict[str, Any]) -> bool:
        try:
            self.db.execute("INSERT INTO events VALUES(?,?,?)",
                            (event_key, at, json.dumps(event, separators=(",", ":"))))
            self.db.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def update_candle(self, timeframe: int, at: float, price: float, volume: float) -> None:
        bucket = int(at // timeframe) * timeframe
        row = self.db.execute(
            "SELECT open,high,low,close,volume FROM candles WHERE timeframe=? AND bucket=?",
            (timeframe, bucket)).fetchone()
        if row:
            values = (row[0], max(row[1], price), min(row[2], price), price,
                      row[4] + volume, timeframe, bucket)
            self.db.execute("""UPDATE candles SET open=?,high=?,low=?,close=?,volume=?
                WHERE timeframe=? AND bucket=?""", values)
        else:
            self.db.execute("INSERT INTO candles VALUES(?,?,?,?,?,?,?)",
                            (timeframe, bucket, price, price, price, price, volume))
        self.db.commit()

    def candles(self, timeframe: int, count: int = 100) -> list[dict[str, float]]:
        rows = self.db.execute("SELECT bucket,open,high,low,close,volume FROM candles WHERE timeframe=? AND bucket < ? ORDER BY bucket DESC LIMIT ?",
            (timeframe, int(time.time() // timeframe) * timeframe, count)).fetchall()
        rows.reverse()
        # Gaps are no-trade intervals, not candles; require contiguous completed history.
        expected = int(time.time() // timeframe) * timeframe - timeframe
        if not rows or rows[-1][0] != expected:
            return []
        contiguous = [rows[-1]]
        for row in reversed(rows[:-1]):
            if row[0] == contiguous[0][0] - timeframe:
                contiguous.insert(0, row)
            else:
                break
        return [dict(timestamp=r[0], open=r[1], high=r[2], low=r[3], close=r[4], volume=r[5]) for r in contiguous]

    def decision(self, at: float, result: dict[str, Any]) -> None:
        self.db.execute("INSERT INTO decisions(at,action,reason,result_json) VALUES(?,?,?,?)",
                        (at, result.get("action", "HOLD"), result.get("reason", "unknown"),
                         json.dumps(result, separators=(",", ":"), default=str)))
        self.db.commit()

    def close(self) -> None:
        self.db.close()


class MarketSnapshot:
    def __init__(self):
        self.session = requests.Session()
        self.last_fetch = 0.0
        self.data: dict[str, float] = {}
        self.error = "not_fetched"

    def refresh(self, force: bool = False) -> bool:
        now = time.time()
        if not force and now - self.last_fetch < 15:
            return bool(self.data)
        self.last_fetch = now
        try:
            dex = self.session.get(DEX_TOKEN_URL, timeout=8)
            dex.raise_for_status()
            pairs = dex.json().get("pairs") or []
            pairs = [p for p in pairs if p.get("chainId") == "solana"
                     and p.get("baseToken", {}).get("address") == DESIGNATED_MINT]
            if not pairs:
                raise ValueError("No matching Solana pair returned by DexScreener")
            pair = max(pairs, key=lambda p: float((p.get("liquidity") or {}).get("usd") or 0))
            sol = self.session.get(SOL_PRICE_URL, timeout=8)
            sol.raise_for_status()
            sol_usd = float(sol.json()["price"])
            liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
            volume_5m = float((pair.get("volume") or {}).get("m5") or 0)
            price_usd = float(pair.get("priceUsd") or 0)
            if min(sol_usd, liquidity, price_usd) <= 0:
                raise ValueError("Market snapshot missing positive SOL/USD, token price, or liquidity")
            self.data = {
                "sol_usd": sol_usd, "liquidity_usd": liquidity,
                "volume_5m_usd": volume_5m, "price_usd": price_usd,
            }
            self.error = ""
            return True
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            self.error = str(exc)
            self.data = {}
            LOG.warning("PAPER_ONLY market snapshot unavailable; entries blocked: %s", exc)
            return False


class PaperRunner:
    def __init__(self, ledger: Ledger, cfg: ScalperConfig):
        self.ledger = ledger
        self.cfg = cfg
        self.state = ledger.load_state()
        self.market = MarketSnapshot()
        self.news = NewsRadar()
        self.news_signals: list[dict[str, Any]] = []
        self.flow: deque[tuple[float, str, float]] = deque()
        self.last_event_at = 0.0
        self.last_status = 0.0

    @staticmethod
    def event_key(event: dict[str, Any]) -> str | None:
        signature = event.get("signature") or event.get("txHash")
        return str(signature) if signature else None

    def handle_trade(self, event: dict[str, Any]) -> None:
        if event.get("type") != "tokenTrade" or event.get("mint") != DESIGNATED_MINT:
            return
        tx_type = str(event.get("txType", "")).lower()
        if tx_type not in ("buy", "sell"):
            return
        event_key = self.event_key(event)
        if not event_key:
            LOG.warning("PAPER_ONLY trade ignored: event has no unique transaction signature")
            return
        now = time.time()
        if self.ledger.seen(event_key):
            return
        try:
            sol_amount = float(event["solAmount"])
            if sol_amount <= 0:
                raise ValueError("non-positive SOL trade amount")
            if not self.market.refresh():
                LOG.warning("PAPER_ONLY trade ignored: no fresh SOL/USD and liquidity snapshot")
                return
            sol_price = self.market.data.get("sol_usd", 0)
            if not sol_price:
                LOG.warning("PAPER_ONLY trade ignored: SOL/USD unavailable")
                return
            # PumpPortal's public event docs do not specify tokenAmount decimal
            # normalization. Use the independently quoted DexScreener USD price;
            # use SOL size only for trade-flow volume.
            price_usd = float(self.market.data.get("price_usd", 0))
            volume_usd = sol_amount * sol_price
            if not all(map(lambda x: x > 0 and x < float("inf"),
                           (price_usd, volume_usd))):
                raise ValueError("invalid derived trade price or volume")
        except (KeyError, TypeError, ValueError, OverflowError) as exc:
            LOG.warning("PAPER_ONLY malformed trade ignored: %s", exc)
            return

        if not self.ledger.record_event(event_key, now, event):
            return
        self.last_event_at = now
        self.flow.append((now, tx_type, volume_usd))
        while self.flow and now - self.flow[0][0] > 300:
            self.flow.popleft()
        self.ledger.update_candle(60, now, price_usd, volume_usd)
        self.ledger.update_candle(300, now, price_usd, volume_usd)

        # Refresh metadata on the same tick; stale or absent metadata blocks entries.
        if not self.market.refresh():
            return
        buys = sum(v for _, side, v in self.flow if side == "buy")
        sells = sum(v for _, side, v in self.flow if side == "sell")
        market_data = {
            "liquidity_usd": self.market.data["liquidity_usd"],
            "volume_5m_usd": self.market.data["volume_5m_usd"],
            "buys_m5": buys, "sells_m5": sells,
            "trades_m5": len(self.flow),
        }
        one = self.ledger.candles(60)
        five = self.ledger.candles(300)
        if len(self.flow) < 5:
            result = {"action": "HOLD", "reason": "insufficient_recent_trade_flow",
                      "paper_only": True}
        else:
            result = evaluate_tick(DESIGNATED_MINT, one, five, market_data,
                                   self.state, self.cfg, self.news_signals)
        result.update({"paper_only": True, "live_order_submitted": False})
        self.ledger.decision(now, result)
        self.ledger.save_state(self.state)
        if result["action"] != "HOLD":
            LOG.warning("PAPER_ONLY %s %s price_usd=%.12g budget_usd=%s net_pnl=%s",
                        result["action"], result.get("reason"), price_usd,
                        (result.get("paper_position") or result.get("trade") or {}).get("budget_usd"),
                        (result.get("trade") or {}).get("realized_net_pnl_usd"))

    async def _news_loop(self) -> None:
        while True:
            try:
                await asyncio.to_thread(self.news.poll)
                self.news_signals = self.news.signals_for_mint(DESIGNATED_MINT)
                LOG.info("PAPER_ONLY Trend Radar items=%d signals=%d",
                         len(self.news.items), len(self.news_signals))
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.news_signals = []
                LOG.warning("PAPER_ONLY Trend Radar unavailable; no news boost: %s",
                            type(exc).__name__)
            await asyncio.sleep(15)

    async def run(self) -> None:
        news_task = asyncio.create_task(self._news_loop())
        benzinga_task = asyncio.create_task(self.news.run_benzinga())
        x_task = asyncio.create_task(self.news.run_x_stream())
        api_key = os.getenv("PUMPPORTAL_API_KEY")
        if not api_key:
            raise RuntimeError("PUMPPORTAL_API_KEY is missing; refusing to start")
        if self.ledger.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Paper ledger integrity check failed")
        uri = WS_BASE + "?api-key=" + api_key
        delay = 2
        while True:
            try:
                LOG.warning("PAPER_ONLY connecting to PumpPortal for designated mint only")
                async with websockets.connect(uri, ping_interval=20, ping_timeout=20,
                                              close_timeout=5, max_size=2**20) as ws:
                    await ws.send(json.dumps({
                        "method": "subscribeTokenTrade", "keys": [DESIGNATED_MINT]
                    }))
                    LOG.warning("PAPER_ONLY subscribed to exactly one mint; no orders enabled")
                    delay = 2
                    async for raw in ws:
                        try:
                            event = json.loads(raw)
                        except (json.JSONDecodeError, TypeError):
                            continue
                        if isinstance(event, dict):
                            self.handle_trade(event)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                LOG.error("PAPER_ONLY feed disconnected (%s)", type(exc).__name__)
                await asyncio.sleep(delay)
                delay = min(delay * 2, 60)


def main() -> None:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s %(message)s")
    state_dir = Path(os.getenv("PAPER_STATE_DIR", "/data"))
    if not state_dir.exists() or not state_dir.is_dir():
        raise RuntimeError("PAPER_STATE_DIR must be an attached persistent Railway volume")
    if not os.access(state_dir, os.W_OK):
        raise RuntimeError("Paper state volume is not writable")
    ledger = Ledger(state_dir / "rhythm_scalper_paper.sqlite3")
    runner = PaperRunner(ledger, config_from_env())
    try:
        asyncio.run(runner.run())
    finally:
        runner.ledger.save_state(runner.state)
        runner.ledger.close()


if __name__ == "__main__":
    main()
