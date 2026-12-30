"""Single-connection PumpPortal event monitor for the opt-in creator-exit strategy.

The monitor is inert unless PUMP_FUN_LIVE_TRADING_ENABLED=true. It subscribes to
new launches, then to the creator account for the one active position so the
existing live strategy can sell when that creator sells. It never signs or sends
transactions itself; pumpfun_live owns all execution safeguards and accounting.
"""
from __future__ import annotations

import asyncio
import json
import os
import threading
import time
from datetime import datetime, timezone
from urllib.parse import urlencode

import websockets

import pumpfun_live


BASE_URL = "wss://pumpportal.fun/api/data"
ADDRESS_ALPHABET = set("123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz")


def _valid_address(value) -> bool:
    return (
        isinstance(value, str)
        and 32 <= len(value) <= 44
        and all(character in ADDRESS_ALPHABET for character in value)
    )


class PumpFunEventMonitor:
    def __init__(self, *, event_handler=None, position_reader=None, env=None,
                 websocket_connect=None):
        self.env = os.environ if env is None else env
        self.event_handler = pumpfun_live.handle_live_event if event_handler is None else event_handler
        self.position_reader = pumpfun_live.get_live_position if position_reader is None else position_reader
        self.websocket_connect = websockets.connect if websocket_connect is None else websocket_connect
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.RLock()
        self._status = {
            "enabled": self.env.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() == "true",
            "connected": False,
            "reconnects": 0,
            "last_event_at": None,
            "last_error": None,
            "subscriptions": 0,
        }

    def status(self):
        with self._lock:
            return dict(self._status)

    def _set_status(self, **values):
        with self._lock:
            self._status.update(values)

    @staticmethod
    def _subscription(method, keys=None):
        payload = {"method": method}
        if keys is not None:
            payload["keys"] = [keys] if isinstance(keys, str) else list(keys)
        return json.dumps(payload, separators=(",", ":"))

    async def _send(self, websocket, method, keys=None):
        await websocket.send(self._subscription(method, keys))
        self._set_status(subscriptions=self.status()["subscriptions"] + 1)

    async def _handle_event(self, websocket, event, subscribed_creators):
        if not isinstance(event, dict):
            return "ignored"
        mint = event.get("mint")
        tx_type = event.get("txType")
        creator = event.get("traderPublicKey")

        if tx_type == "create":
            # Subscribe before invoking the buy handler to minimize the window
            # in which a creator sale could be missed after a confirmed entry.
            # Track ownership of this temporary subscription: another launch by
            # an already-monitored creator must never cancel the active position's
            # creator-exit subscription when that second launch is rejected.
            newly_subscribed = _valid_address(creator) and creator not in subscribed_creators
            if newly_subscribed:
                await self._send(websocket, "subscribeAccountTrade", creator)
                subscribed_creators.add(creator)
            outcome = self.event_handler(event)
            if outcome == "live_bought":
                self._set_status(active_mint=mint, active_creator=creator)
            elif newly_subscribed:
                await self._send(websocket, "unsubscribeAccountTrade", creator)
                subscribed_creators.discard(creator)
            return outcome

        outcome = self.event_handler(event)
        if outcome == "live_sold":
            active_creator = self.status().get("active_creator")
            if _valid_address(active_creator) and active_creator in subscribed_creators:
                await self._send(websocket, "unsubscribeAccountTrade", active_creator)
                subscribed_creators.discard(active_creator)
            self._set_status(active_mint=None, active_creator=None)
        return outcome

    async def _connection(self):
        api_key = str(self.env.get("PUMPPORTAL_API_KEY", "")).strip()
        if not api_key:
            raise RuntimeError("PUMPPORTAL_API_KEY is not configured")
        uri = BASE_URL + "?" + urlencode({"api-key": api_key})
        async with self.websocket_connect(
            uri, ping_interval=20, ping_timeout=20, close_timeout=10,
            max_size=1_048_576,
        ) as websocket:
            self._set_status(connected=True, last_error=None)
            await self._send(websocket, "subscribeNewToken")
            subscribed_creators = set()
            position = self.position_reader()
            if isinstance(position, dict):
                creator = position.get("creator_wallet")
                if _valid_address(creator):
                    await self._send(websocket, "subscribeAccountTrade", creator)
                    subscribed_creators.add(creator)
                    self._set_status(active_mint=position.get("mint"), active_creator=creator)
            async for raw in websocket:
                if self._stop.is_set():
                    break
                try:
                    event = json.loads(raw)
                except (TypeError, ValueError):
                    self._set_status(last_error="invalid_json_event")
                    continue
                self._set_status(last_event_at=datetime.now(timezone.utc).isoformat())
                try:
                    await self._handle_event(websocket, event, subscribed_creators)
                except Exception as error:
                    # Do not log event payloads, API keys, or wallet data.
                    self._set_status(last_error=type(error).__name__)
                    raise
            if not self._stop.is_set():
                raise ConnectionError("PumpPortal websocket closed")

    def run_forever(self):
        if self.env.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() != "true":
            self._set_status(enabled=False, connected=False, last_error="live_mode_disabled")
            return
        delay = 1
        while not self._stop.is_set():
            try:
                asyncio.run(self._connection())
                delay = 1
            except Exception as error:
                self._set_status(connected=False, last_error=type(error).__name__)
                if self._stop.is_set():
                    break
                self._set_status(reconnects=self.status()["reconnects"] + 1)
                self._stop.wait(delay)
                delay = min(delay * 2, 30)
            finally:
                self._set_status(connected=False)

    def start(self):
        if self.env.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() != "true":
            self._set_status(enabled=False, connected=False, last_error="live_mode_disabled")
            return None
        if self._thread and self._thread.is_alive():
            return self._thread
        self._stop.clear()
        self._set_status(enabled=True)
        self._thread = threading.Thread(
            target=self.run_forever, name="pumpfun-event-monitor", daemon=True
        )
        self._thread.start()
        return self._thread

    def stop(self):
        self._stop.set()
        return self._thread


_MONITOR = None


def start_monitor():
    global _MONITOR
    if _MONITOR is None:
        _MONITOR = PumpFunEventMonitor()
    return _MONITOR.start()


def monitor_status():
    if _MONITOR is None:
        return {
            "enabled": os.environ.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() == "true",
            "connected": False,
            "reconnects": 0,
            "last_event_at": None,
            "last_error": "monitor_not_started",
            "subscriptions": 0,
        }
    return _MONITOR.status()
