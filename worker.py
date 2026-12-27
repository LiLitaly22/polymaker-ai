"""Always-on Railway runner for PolyMaker paper traders and wallet connection page.

Wallet ownership is verified by one-time message signatures. Only public addresses
and verification timestamps are stored; no private keys or transactions are handled.
"""
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from Bot import scan_markets
from paper_trader import process_opportunities
from pumpfun_paper import start_monitor
from wallet_preflight import validate_wallet_configuration
from wallet_link import PUBLIC_ORIGIN, WalletLinkError, WalletLinkManager
from pumpfun_live import live_readiness

wallet_links = WalletLinkManager()


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Ignore query strings and normalize trailing slashes so mobile link wrappers
        # cannot turn a valid /connect request into a false 404.
        request_path = urlsplit(self.path).path.rstrip("/") or "/"
        if request_path == "/api/wallet/status":
            self._send_json(200, wallet_links.status())
            return
        if request_path == "/api/internal/state":
            import hmac
            supplied = urlsplit(self.path).query
            token = supplied.removeprefix("token=") if supplied.startswith("token=") else ""
            expected = os.environ.get("POLYMAKER_DIAGNOSTIC_TOKEN", "")
            if not expected or not hmac.compare_digest(token, expected):
                self._send_json(404, {"error": "Not found"})
                return
            def safe_state(path):
                try:
                    data = json.loads(Path(path).read_text(encoding="utf-8"))
                    if not isinstance(data, dict):
                        return {"error": "State file is not a JSON object"}
                    def redact(value):
                        if isinstance(value, dict):
                            return {str(k): ("[REDACTED]" if any(word in str(k).lower() for word in ("private_key", "secret", "api_key", "token", "rpc_url")) else redact(v)) for k, v in value.items()}
                        if isinstance(value, list):
                            return [redact(v) for v in value]
                        return value
                    return redact(data)
                except FileNotFoundError:
                    return {"error": "File not found"}
                except Exception as error:
                    return {"error": type(error).__name__ + ": unable to read valid JSON"}
            self._send_json(200, {
                "execution_state": safe_state(os.environ.get("PUMP_FUN_LIVE_STATE_PATH", "/data/pumpfun_live_state.json")),
                "strategy_state": safe_state(os.environ.get("PUMP_FUN_LIVE_STRATEGY_STATE_PATH", "/data/pumpfun_live_strategy_state.json")),
            })
            return
        if request_path == "/connect":
            try:
                page = Path(__file__).with_name("wallet_connect.html").read_bytes()
            except OSError:
                self.send_error(503, "Wallet connection page is unavailable")
                return
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(page)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("Content-Security-Policy", "default-src 'none'; connect-src 'self'; script-src 'unsafe-inline'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'")
            self.end_headers()
            self.wfile.write(page)
            return
        if request_path != "/health":
            self.send_error(404)
            return
        try:
            wallets = validate_wallet_configuration()
            wallet_status = {
                "configured": wallets["configured"],
                "paper_only": wallets["paper_only"],
                "live_execution_enabled": wallets["live_execution_enabled"],
                "missing_variables": wallets["missing_variables"],
            }
        except Exception as error:
            wallet_status = {
                "configured": False,
                "paper_only": True,
                "live_execution_enabled": False,
                "configuration_error": str(error),
            }
        pumpfun_live = live_readiness()
        body = json.dumps({
            "status": "ok",
            "mode": pumpfun_live["mode"],
            "live_orders_enabled": pumpfun_live["ready"],
            "pumpfun_live": pumpfun_live,
            "wallet_preflight": wallet_status,
            "pumpfun_paper_enabled": bool(os.environ.get("PUMPPORTAL_API_KEY", "").strip()),
        }).encode("utf-8")
        self.send_response(200)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_json(self, status, payload):
        body = json.dumps(payload).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        self.wfile.write(body)

    def do_POST(self):
        request_path = urlsplit(self.path).path.rstrip("/") or "/"
        if request_path not in ("/api/wallet/challenge", "/api/wallet/verify"):
            self._send_json(404, {"error": "Not found."})
            return
        if self.headers.get("Origin") != PUBLIC_ORIGIN:
            self._send_json(403, {"error": "Request origin not allowed."})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length < 1 or length > 8192:
                raise WalletLinkError("Invalid request size.")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if not isinstance(payload, dict):
                raise WalletLinkError("Invalid request.")
            if request_path.endswith("/challenge"):
                result = wallet_links.challenge(payload.get("chain"), payload.get("address"))
            else:
                result = wallet_links.verify(
                    payload.get("chain"), payload.get("address"),
                    payload.get("nonce"), payload.get("signature")
                )
            self._send_json(200, result)
        except (WalletLinkError, ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
            self._send_json(400, {"error": str(error)})
        except Exception:
            self._send_json(500, {"error": "Wallet verification failed safely. Please retry."})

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
    start_monitor()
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
