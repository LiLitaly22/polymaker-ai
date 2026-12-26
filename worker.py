"""Always-on Railway runner for the existing read-only scanner and paper trader.

This process never submits real orders. Persist paper state on a mounted volume by
setting POLYMAKER_STATE_PATH (Railway: /data/paper_state.json).
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from Bot import scan_markets
from paper_trader import process_opportunities


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path != "/health":
            self.send_error(404)
            return
        body = json.dumps({
            "status": "ok",
            "mode": "paper",
            "live_orders_enabled": False,
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format, *args):
        return


def start_health_server():
    port = int(os.environ.get("PORT", "8080"))
    server = ThreadingHTTPServer(("0.0.0.0", port), HealthHandler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    print("HEALTH SERVER LISTENING:", port, flush=True)
    return server


def scan_once():
    print("POLYMAKER CONTINUOUS PAPER WORKER - READ ONLY", flush=True)
    opportunities = scan_markets()
    process_opportunities(opportunities)
    print("WORKER CYCLE COMPLETE", flush=True)
    return len(opportunities)


def scan_interval_seconds(env=None):
    env = os.environ if env is None else env
    raw = env.get("POLYMAKER_SCAN_INTERVAL_SECONDS", "15")
    try:
        interval = int(raw)
    except (TypeError, ValueError):
        raise ValueError("POLYMAKER_SCAN_INTERVAL_SECONDS must be an integer")
    if interval < 5 or interval > 300:
        raise ValueError("Scan interval must be between 5 and 300 seconds")
    return interval


def run_forever():
    interval = scan_interval_seconds()
    print("SCAN INTERVAL SECONDS:", interval, flush=True)
    start_health_server()
    while True:
        started = time.monotonic()
        try:
            scan_once()
        except Exception as error:
            print("WORKER CYCLE ERROR:", repr(error), flush=True)
        elapsed = time.monotonic() - started
        delay = max(1, interval - elapsed)
        print("NEXT SCAN IN SECONDS:", round(delay, 1), flush=True)
        time.sleep(delay)


if __name__ == "__main__":
    run_forever()
