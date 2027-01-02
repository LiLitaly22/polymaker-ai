"""Paper-only rhythm scalper runner using DexScreener + GeckoTerminal data.

No wallet, RPC, swap, or live-order code is imported or called. DexScreener
provides current pool metadata/flow; GeckoTerminal supplies historical OHLCV.
The public GeckoTerminal endpoint is polled once per minute to stay below its
published approximate 10 requests/minute limit.
"""
from __future__ import annotations

from dataclasses import replace

import asyncio
import json
import logging
import os
import sqlite3
import time
from pathlib import Path
from typing import Any, Iterable

import requests

from rhythm_scalper import DESIGNATED_MINT, ScalperConfig, evaluate_tick, new_state

LOG = logging.getLogger("rhythm_scalper_paper")
DEX_TOKEN_URL = "https://api.dexscreener.com/latest/dex/tokens/" + DESIGNATED_MINT
GECKO_POOL_OHLCV = "https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute"
GECKO_HEADERS = {"Accept": "application/json;version=20230203"}
MARKET_REFRESH_SECONDS = 15
CANDLE_REFRESH_SECONDS = 60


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
        take_profit_net_bps=env_float("PAPER_TAKE_PROFIT_NET_BPS", 1500),
        stop_loss_net_bps=env_float("PAPER_STOP_LOSS_NET_BPS", 1500),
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
        self.db.execute("""CREATE TABLE IF NOT EXISTS strategy_lab_states (
            profile TEXT PRIMARY KEY, state_json TEXT NOT NULL
        )""")
        self.db.execute("""CREATE TABLE IF NOT EXISTS strategy_lab_decisions (
            id INTEGER PRIMARY KEY AUTOINCREMENT, at REAL NOT NULL,
            profile TEXT NOT NULL, action TEXT NOT NULL, reason TEXT NOT NULL,
            result_json TEXT NOT NULL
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

    def load_strategy_state(self, profile: str) -> dict[str, Any]:
        row = self.db.execute(
            "SELECT state_json FROM strategy_lab_states WHERE profile=?", (profile,)
        ).fetchone()
        if not row:
            return new_state()
        state = json.loads(row[0])
        if state.get("mint") != DESIGNATED_MINT:
            raise RuntimeError(f"Strategy lab mint mismatch for {profile}; refusing to run")
        return state

    def save_strategy_result(self, profile: str, at: float,
                             state: dict[str, Any], result: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT OR REPLACE INTO strategy_lab_states(profile,state_json) VALUES(?,?)",
            (profile, json.dumps(state, separators=(",", ":"))),
        )
        self.db.execute(
            "INSERT INTO strategy_lab_decisions(at,profile,action,reason,result_json) "
            "VALUES(?,?,?,?,?)",
            (at, profile, result.get("action", "HOLD"),
             result.get("reason", "unknown"),
             json.dumps(result, separators=(",", ":"), default=str)),
        )
        self.db.commit()

    def upsert_candles(self, timeframe: int, rows: Iterable[dict[str, float]]) -> int:
        count = 0
        for row in rows:
            bucket = int(row["timestamp"])
            values = (timeframe, bucket, float(row["open"]), float(row["high"]),
                      float(row["low"]), float(row["close"]), float(row["volume"]))
            if not all(value == value and abs(value) != float("inf") for value in values[2:]):
                continue
            if min(values[2:6]) <= 0 or values[6] < 0:
                continue
            self.db.execute("""INSERT OR REPLACE INTO candles
                (timeframe,bucket,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?)""",
                values)
            count += 1
        self.db.commit()
        return count

    def candles(self, timeframe: int, count: int = 100) -> list[dict[str, float]]:
        rows = self.db.execute(
            """SELECT bucket,open,high,low,close,volume FROM candles
               WHERE timeframe=? AND bucket < ? ORDER BY bucket DESC LIMIT ?""",
            (timeframe, int(time.time() // timeframe) * timeframe, count),
        ).fetchall()
        rows.reverse()
        if not rows:
            return []
        # Public OHLCV providers can publish the last closed minute late.
        # Accept a short, explicit freshness window instead of requiring the
        # final row to match this exact wall-clock minute. Older data fails closed.
        closed_bucket = int(time.time() // timeframe) * timeframe
        max_age_seconds = 180 if timeframe == 60 else 600
        age_seconds = closed_bucket - int(rows[-1][0])
        if age_seconds < timeframe or age_seconds > max_age_seconds:
            return []
        contiguous = [rows[-1]]
        for row in reversed(rows[:-1]):
            if row[0] == contiguous[0][0] - timeframe:
                contiguous.insert(0, row)
            else:
                break
        return [
            dict(timestamp=r[0], open=r[1], high=r[2], low=r[3],
                 close=r[4], volume=r[5]) for r in contiguous
        ]

    def decision(self, at: float, result: dict[str, Any]) -> None:
        self.db.execute(
            "INSERT INTO decisions(at,action,reason,result_json) VALUES(?,?,?,?)",
            (at, result.get("action", "HOLD"), result.get("reason", "unknown"),
             json.dumps(result, separators=(",", ":"), default=str)),
        )
        self.db.commit()

    def close(self) -> None:
        self.db.close()


class MarketSnapshot:
    """Current pool price, liquidity, 5m volume and trade-count pressure."""

    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()
        self.last_fetch = 0.0
        self.data: dict[str, Any] = {}
        self.error = "not_fetched"

    @staticmethod
    def choose_pair(payload: dict[str, Any]) -> dict[str, Any]:
        pairs = payload.get("pairs") or []
        candidates = [
            pair for pair in pairs
            if pair.get("chainId") == "solana"
            and (pair.get("baseToken") or {}).get("address") == DESIGNATED_MINT
            and pair.get("pairAddress")
        ]
        if not candidates:
            raise ValueError("No Solana pair with the designated mint as base token")
        return max(
            candidates,
            key=lambda pair: float((pair.get("liquidity") or {}).get("usd") or 0),
        )

    def refresh(self, force: bool = False) -> bool:
        now = time.time()
        if not force and self.data and now - self.last_fetch < MARKET_REFRESH_SECONDS:
            return True
        self.last_fetch = now
        try:
            response = self.session.get(DEX_TOKEN_URL, timeout=10)
            response.raise_for_status()
            pair = self.choose_pair(response.json())
            liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
            volume_5m = float((pair.get("volume") or {}).get("m5") or 0)
            price_usd = float(pair.get("priceUsd") or 0)
            txns = (pair.get("txns") or {}).get("m5") or {}
            buys = float(txns.get("buys") or 0)
            sells = float(txns.get("sells") or 0)
            if not all(map(lambda n: n >= 0 and n < float("inf"),
                           (liquidity, volume_5m, buys, sells))):
                raise ValueError("DexScreener returned invalid market statistics")
            if price_usd <= 0 or liquidity <= 0:
                raise ValueError("DexScreener price or liquidity is unavailable")
            self.data = {
                "pair_address": pair["pairAddress"],
                "price_usd": price_usd,
                "liquidity_usd": liquidity,
                "volume_5m_usd": volume_5m,
                # DexScreener exposes 5m transaction counts, not buy/sell USD sizes.
                "buys_m5": buys,
                "sells_m5": sells,
                "flow_metric": "transaction_count",
                "pair_url": pair.get("url", ""),
            }
            self.error = ""
            return True
        except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
            self.error = f"{type(exc).__name__}: {exc}"
            self.data = {}
            LOG.warning("PAPER_ONLY market snapshot unavailable; entries blocked: %s",
                        self.error)
            return False


def aggregate_five_minute(one_minute: Iterable[dict[str, float]]) -> list[dict[str, float]]:
    """Aggregate only complete groups of five consecutive one-minute candles."""
    groups: dict[int, list[dict[str, float]]] = {}
    for row in one_minute:
        bucket = int(row["timestamp"]) // 300 * 300
        groups.setdefault(bucket, []).append(row)
    result = []
    for bucket, rows in sorted(groups.items()):
        rows.sort(key=lambda row: int(row["timestamp"]))
        expected = [bucket + offset * 60 for offset in range(5)]
        if [int(row["timestamp"]) for row in rows] != expected:
            continue
        result.append({
            "timestamp": bucket,
            "open": float(rows[0]["open"]),
            "high": max(float(row["high"]) for row in rows),
            "low": min(float(row["low"]) for row in rows),
            "close": float(rows[-1]["close"]),
            "volume": sum(float(row["volume"]) for row in rows),
        })
    return result


class HistoricalCandleFeed:
    """Seed and refresh real OHLCV from the selected DexScreener pool."""

    def __init__(self, session: requests.Session | None = None):
        self.session = session or requests.Session()

    def refresh(self, pair_address: str) -> tuple[list[dict[str, float]], list[dict[str, float]]]:
        url = GECKO_POOL_OHLCV.format(pool=pair_address)
        response = self.session.get(
            url,
            params={
                "aggregate": 1,
                "limit": 1000,
                "currency": "usd",
                "token": "base",
                "include_empty_intervals": "true",
            },
            headers=GECKO_HEADERS,
            timeout=15,
        )
        response.raise_for_status()
        payload = response.json()
        raw = ((payload.get("data") or {}).get("attributes") or {}).get("ohlcv_list")
        if not isinstance(raw, list) or not raw:
            raise ValueError("GeckoTerminal returned no OHLCV candles for selected pool")
        one_minute = []
        for item in raw:
            if not isinstance(item, list) or len(item) < 6:
                continue
            try:
                timestamp, open_, high, low, close, volume = (
                    int(item[0]), float(item[1]), float(item[2]), float(item[3]),
                    float(item[4]), float(item[5]),
                )
            except (TypeError, ValueError, OverflowError):
                continue
            if (timestamp <= 0 or min(open_, high, low, close) <= 0
                    or volume < 0 or not all(
                        value < float("inf") and value == value
                        for value in (open_, high, low, close, volume)
                    )):
                continue
            one_minute.append({
                "timestamp": timestamp, "open": open_, "high": high,
                "low": low, "close": close, "volume": volume,
            })
        one_minute.sort(key=lambda row: row["timestamp"])
        # Exclude the currently forming minute; only closed bars can trigger decisions.
        current_minute = int(time.time() // 60) * 60
        one_minute = [row for row in one_minute if row["timestamp"] < current_minute]
        if not one_minute:
            raise ValueError("GeckoTerminal returned no completed one-minute candles")
        return one_minute, aggregate_five_minute(one_minute)


class PaperRunner:
    def __init__(
        self,
        ledger: Ledger,
        cfg: ScalperConfig,
        market: MarketSnapshot | None = None,
        candle_feed: HistoricalCandleFeed | None = None,
    ):
        self.ledger = ledger
        self.cfg = cfg
        self.state = ledger.load_state()
        self.experimental_profiles = {
            "lower_activity_gates": replace(
                cfg, min_liquidity_usd=min(cfg.min_liquidity_usd, 5000.0),
                min_volume_5m_usd=min(cfg.min_volume_5m_usd, 250.0),
                min_buy_ratio=min(cfg.min_buy_ratio, 0.50),
                min_relative_volume=min(cfg.min_relative_volume, 1.0),
            ),
            "faster_exit": replace(
                cfg, take_profit_net_bps=1500.0, stop_loss_net_bps=1500.0,
                cooldown_candles=1,
            ),
            "earlier_momentum": replace(
                cfg, min_buy_ratio=min(cfg.min_buy_ratio, 0.50),
                min_relative_volume=min(cfg.min_relative_volume, 1.0),
                take_profit_net_bps=1500.0, stop_loss_net_bps=1500.0,
                cooldown_candles=1, min_movement_score=55.0,
            ),
            # Deliberately paper-only probe for the current low-volume regime.
            # The baseline and existing experiments retain their original gates.
            "low_volume_probe": replace(
                cfg, min_liquidity_usd=min(cfg.min_liquidity_usd, 5000.0),
                min_volume_5m_usd=min(cfg.min_volume_5m_usd, 50.0),
                min_buy_ratio=min(cfg.min_buy_ratio, 0.45),
                min_relative_volume=min(cfg.min_relative_volume, 0.80),
                take_profit_net_bps=1500.0, stop_loss_net_bps=1500.0,
                cooldown_candles=1, min_movement_score=45.0,
            ),
            # More aggressive paper-only experiment. It still requires a bullish
            # 5m chart, rising short EMA, buy pressure and a dip/rebound pattern.
            "aggressive_probe": replace(
                cfg, min_liquidity_usd=min(cfg.min_liquidity_usd, 5000.0),
                min_volume_5m_usd=min(cfg.min_volume_5m_usd, 50.0),
                min_buy_ratio=min(cfg.min_buy_ratio, 0.35),
                min_relative_volume=min(cfg.min_relative_volume, 0.50),
                take_profit_net_bps=1500.0, stop_loss_net_bps=1500.0,
                cooldown_candles=0, min_movement_score=20.0,
            ),
            # Flow-leading paper test: buys strong, liquid bid pressure before
            # EMA/5m confirmation. Isolated state lets us compare early entries
            # against the trend-confirmed baseline without changing it.
            "early_flow_probe": replace(
                cfg, min_liquidity_usd=min(cfg.min_liquidity_usd, 5000.0),
                min_volume_5m_usd=max(500.0, min(cfg.min_volume_5m_usd, 500.0)),
                min_buy_ratio=max(0.55, cfg.min_buy_ratio),
                min_relative_volume=max(0.80, min(cfg.min_relative_volume, 0.80)),
                take_profit_net_bps=1500.0, stop_loss_net_bps=1500.0,
                cooldown_candles=0, min_movement_score=35.0,
                require_ema_confirmation=False,
                require_five_minute_bullish=False,
                require_dip_rebound=False,
            ),
        }
        self.experimental_states = {
            name: ledger.load_strategy_state(name)
            for name in self.experimental_profiles
        }
        self.market = market or MarketSnapshot()
        self.candle_feed = candle_feed or HistoricalCandleFeed()
        self.last_candle_refresh = 0.0
        self.last_pair_address = ""
        self.last_evaluated_candle: int | None = None
        self.last_status = 0.0

    def tick(self, force: bool = False) -> dict[str, Any] | None:
        if not self.market.refresh(force=force):
            return None
        market = dict(self.market.data)
        pair_address = str(market["pair_address"])
        now = time.time()
        should_refresh_candles = (
            force or pair_address != self.last_pair_address
            or now - self.last_candle_refresh >= CANDLE_REFRESH_SECONDS
        )
        if should_refresh_candles:
            try:
                one_minute, five_minute = self.candle_feed.refresh(pair_address)
                self.ledger.upsert_candles(60, one_minute)
                self.ledger.upsert_candles(300, five_minute)
                self.last_candle_refresh = now
                self.last_pair_address = pair_address
                LOG.info(
                    "PAPER_ONLY candle feed refreshed pool=%s 1m=%d 5m=%d",
                    pair_address, len(one_minute), len(five_minute),
                )
            except (requests.RequestException, ValueError, KeyError, TypeError) as exc:
                LOG.warning("PAPER_ONLY historical candles unavailable: %s: %s",
                            type(exc).__name__, exc)
                return None

        one = self.ledger.candles(60)
        five = self.ledger.candles(300)
        if not one or not five:
            LOG.warning(
                "PAPER_ONLY waiting for fresh contiguous candles 1m=%d 5m=%d "
                "latest_1m=%s latest_5m=%s",
                len(one), len(five),
                one[-1]["timestamp"] if one else "unavailable",
                five[-1]["timestamp"] if five else "unavailable",
            )
            return None
        candle_id = int(one[-1]["timestamp"])
        if candle_id == self.last_evaluated_candle:
            return None

        result = evaluate_tick(
            DESIGNATED_MINT, one, five, market, self.state, self.cfg,
        )
        result.update({
            "paper_only": True,
            "live_order_submitted": False,
            "pool_address": pair_address,
            "flow_metric": market.get("flow_metric"),
        })
        self.ledger.decision(now, result)
        self.ledger.save_state(self.state)
        for profile, profile_cfg in self.experimental_profiles.items():
            profile_state = self.experimental_states[profile]
            profile_result = evaluate_tick(
                DESIGNATED_MINT, one, five, market, profile_state, profile_cfg,
            )
            profile_result.update({
                "profile": profile, "paper_only": True,
                "live_order_submitted": False, "pool_address": pair_address,
                "flow_metric": market.get("flow_metric"),
            })
            self.ledger.save_strategy_result(profile, now, profile_state, profile_result)
            LOG.info(
                "PAPER_ONLY EXPERIMENT profile=%s action=%s reason=%s "
                "score=%s net_pnl=%s closed_trades=%d entry_checks=%s market_checks=%s",
                profile, profile_result.get("action"), profile_result.get("reason"),
                (profile_result.get("movement") or {}).get("score"),
                (profile_result.get("trade") or {}).get("realized_net_pnl_usd"),
                len(profile_state.get("trades", [])),
                profile_result.get("entry_checks"),
                profile_result.get("market_checks"),
            )
        self.last_evaluated_candle = candle_id
        LOG.info(
            "PAPER_ONLY DECISION action=%s reason=%s candle=%s price_usd=%.12g "
            "liquidity_usd=%.2f volume_5m_usd=%.2f buys_m5=%s sells_m5=%s "
            "score=%s paper_pnl=%s",
            result.get("action"), result.get("reason"), candle_id,
            market["price_usd"], market["liquidity_usd"], market["volume_5m_usd"],
            market["buys_m5"], market["sells_m5"],
            (result.get("movement") or {}).get("score"),
            (result.get("trade") or {}).get("realized_net_pnl_usd"),
        )
        return result

    async def run(self) -> None:
        if self.ledger.db.execute("PRAGMA integrity_check").fetchone()[0] != "ok":
            raise RuntimeError("Paper ledger integrity check failed")
        LOG.warning(
            "PAPER_ONLY polling started mint=%s market_interval=%ss candle_interval=%ss "
            "trade_cap_usd=3 live_orders=disabled",
            DESIGNATED_MINT, MARKET_REFRESH_SECONDS, CANDLE_REFRESH_SECONDS,
        )
        while True:
            self.tick()
            now = time.time()
            if now - self.last_status >= 60:
                one = self.ledger.candles(60)
                five = self.ledger.candles(300)
                LOG.info(
                    "PAPER_ONLY heartbeat pair=%s price=%s liquidity=%s "
                    "candles_1m=%d candles_5m=%d",
                    self.market.data.get("pair_address", "unavailable"),
                    self.market.data.get("price_usd", "unavailable"),
                    self.market.data.get("liquidity_usd", "unavailable"),
                    len(one), len(five),
                )
                self.last_status = now
            await asyncio.sleep(MARKET_REFRESH_SECONDS)


def main() -> None:
    logging.basicConfig(
        level=os.getenv("LOG_LEVEL", "INFO"),
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )
    state_dir = Path(os.getenv("PAPER_STATE_DIR", "/data"))
    state_dir.mkdir(parents=True, exist_ok=True)
    if not state_dir.is_dir():
        raise RuntimeError("PAPER_STATE_DIR must be an attached persistent Railway volume")
    if not os.access(state_dir, os.W_OK):
        raise RuntimeError("Paper state volume is not writable")
    ledger = Ledger(state_dir / "rhythm_scalper_paper.sqlite3")
    runner = PaperRunner(ledger, config_from_env())
    try:
        asyncio.run(runner.run())
    finally:
        ledger.save_state(runner.state)
        ledger.close()


if __name__ == "__main__":
    main()
