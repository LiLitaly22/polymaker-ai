"""Read-only Bitquery Solana telemetry. Never imports or calls trading code."""
import json
import os
import threading
import time
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

ENDPOINT = os.environ.get(
    "BITQUERY_GRAPHQL_URL", "https://streaming.bitquery.io/graphql"
).strip()
QUERY = """
query PolyMakerBitqueryHealth {
  Solana {
    DEXTrades(
      limit: {count: 1}
      orderBy: {descending: Block_Time}
    ) {
      Block { Time }
      Trade { Dex { ProtocolName } }
    }
  }
}
"""

_HTTP_402_COOLDOWN_SECONDS = 3600
_HTTP_402_COOLDOWN_UNTIL = 0.0
_HTTP_402_LOCK = threading.Lock()


def query_latest_solana_trade(timeout=15):
    """Fetch one indexed Solana DEX trade; returns sanitized status only."""
    global _HTTP_402_COOLDOWN_UNTIL
    token = os.environ.get("BITQUERY_ACCESS_TOKEN", "").strip()
    if not token:
        return {"configured": False, "ok": False, "error": "token_missing"}
    with _HTTP_402_LOCK:
        if time.monotonic() < _HTTP_402_COOLDOWN_UNTIL:
            return {"configured": True, "ok": False, "error": "http_402",
                    "cooldown": True}
    payload = json.dumps({"query": QUERY}).encode("utf-8")
    request = Request(
        ENDPOINT,
        data=payload,
        headers={
            "Authorization": "Bearer " + token,
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )
    try:
        with urlopen(request, timeout=timeout) as response:
            body = json.loads(response.read().decode("utf-8"))
        if not isinstance(body, dict):
            raise ValueError("invalid_response")
        if body.get("errors"):
            return {"configured": True, "ok": False, "error": "graphql_error"}
        trades = body.get("data", {}).get("Solana", {}).get("DEXTrades")
        if not isinstance(trades, list):
            return {"configured": True, "ok": False, "error": "unexpected_schema"}
        latest = trades[0] if trades else {}
        block = latest.get("Block") or {}
        trade = latest.get("Trade") or {}
        dex = trade.get("Dex") or {}
        return {
            "configured": True,
            "ok": True,
            "trade_found": bool(trades),
            "latest_block_time": block.get("Time"),
            "latest_dex": dex.get("ProtocolName"),
            "checked_at": int(time.time()),
        }
    except HTTPError as error:
        if error.code == 402:
            # HTTP 402 is an account entitlement/billing/quota response, not a
            # transient transport failure. Stop polling for an hour to avoid
            # repeating a request that cannot succeed until the account changes.
            with _HTTP_402_LOCK:
                _HTTP_402_COOLDOWN_UNTIL = max(
                    _HTTP_402_COOLDOWN_UNTIL,
                    time.monotonic() + _HTTP_402_COOLDOWN_SECONDS,
                )
        return {"configured": True, "ok": False, "error": "http_" + str(error.code)}
    except (URLError, TimeoutError):
        return {"configured": True, "ok": False, "error": "network_error"}
    except (ValueError, TypeError, KeyError):
        return {"configured": True, "ok": False, "error": "invalid_response"}


class BitqueryReadOnlyMonitor:
    """Optional telemetry loop; does not feed signals or execute transactions."""
    def __init__(self, interval_seconds=60):
        self.interval_seconds = max(30, int(interval_seconds))
        self._stop = threading.Event()
        self._thread = None
        self._lock = threading.Lock()
        self._status = {
            "configured": bool(os.environ.get("BITQUERY_ACCESS_TOKEN", "").strip()),
            "ok": False,
            "state": "not_checked",
        }

    def status(self):
        with self._lock:
            return dict(self._status)

    def _run(self):
        while not self._stop.is_set():
            result = query_latest_solana_trade()
            with self._lock:
                self._status = dict(result)
            print(
                "BITQUERY READ-ONLY:",
                "ok" if result.get("ok") else result.get("error", "unavailable"),
                "trade_found=", result.get("trade_found", False),
                flush=True,
            )
            self._stop.wait(self.interval_seconds)

    def start(self):
        if not os.environ.get("BITQUERY_ACCESS_TOKEN", "").strip():
            print("BITQUERY READ-ONLY DISABLED: token not configured", flush=True)
            return None
        if self._thread is not None and self._thread.is_alive():
            return self._thread
        self._thread = threading.Thread(
            target=self._run, name="bitquery-read-only", daemon=True
        )
        self._thread.start()
        return self._thread

    def stop(self):
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=2)
