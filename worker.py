"""Always-on Railway runner for PolyMaker paper traders and wallet connection page.

Wallet ownership is verified by one-time message signatures. Only public addresses
and verification timestamps are stored; no private keys or transactions are handled.
"""
import json
import hmac
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from Bot import scan_markets
from paper_trader import process_opportunities
from raydium_jupiter import start_monitor
from wallet_preflight import validate_wallet_configuration
from wallet_link import PUBLIC_ORIGIN, WalletLinkError, WalletLinkManager

from solana_reconcile import ReconciliationError, reconcile_position

wallet_links = WalletLinkManager()


def diagnostic_token_matches(authorization, expected_token):
    expected_token = str(expected_token or "").strip()
    return bool(
        expected_token
        and isinstance(authorization, str)
        and hmac.compare_digest(authorization, "Bearer " + expected_token)
    )


class HealthHandler(BaseHTTPRequestHandler):
    def do_GET(self):
        # Ignore query strings and normalize trailing slashes so mobile link wrappers
        # cannot turn a valid /connect request into a false 404.
        request_path = urlsplit(self.path).path.rstrip("/") or "/"
        if request_path == "/api/diagnostics/pumpfun-reconciliation":
            expected = os.environ.get("POLYMAKER_DIAGNOSTIC_TOKEN", "")
            if not diagnostic_token_matches(
                self.headers.get("Authorization", ""), expected
            ):
                self._send_json(403, {"error": "Diagnostic authorization required."})
                return
            try:
                result = reconcile_position()
            except ReconciliationError as error:
                self._send_json(503, {"reconciled": False, "error": str(error)})
            else:
                self._send_json(200, result)
            return
        if request_path == "/api/wallet/status":
            self._send_json(200, wallet_links.status())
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
        raydium_jupiter = {
            "provider": "Raydium LaunchLab + Jupiter Swap API V2",
            "mode": "quote_only",
            "live_orders_enabled": False,
            "ready": False,
        }
        body = json.dumps({
            "status": "ok",
            "mode": "raydium_jupiter_quote_only",
            "live_orders_enabled": False,
            "raydium_jupiter": raydium_jupiter,
            "wallet_preflight": wallet_status,
            "pumpfun_paper_enabled": False,
            "raydium_jupiter_monitor_enabled": True,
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


def log_live_state_diagnostics():
    """Log only the unresolved live-trading state needed for safe reconciliation."""
    paths = {
        "execution": os.environ.get("PUMP_FUN_LIVE_STATE_PATH", "/data/pumpfun_live_state.json"),
        "strategy": os.environ.get("PUMP_FUN_LIVE_STRATEGY_STATE_PATH", "/data/pumpfun_live_strategy_state.json"),
    }
    print("PUMP.FUN LIVE READINESS: " + json.dumps(live_readiness(), sort_keys=True), flush=True)
    for label, path in paths.items():
        try:
            state = json.loads(Path(path).read_text(encoding="utf-8"))
            if not isinstance(state, dict):
                detail = {"error": "state is not a JSON object"}
            elif label == "execution":
                detail = {
                    "pending": bool(state.get("pending")),
                    "day": state.get("day"),
                    "completed_count": len(state.get("completed", [])) if isinstance(state.get("completed", []), list) else "invalid",
                }
            else:
                detail = {
                    "pending": bool(state.get("pending")),
                    "position_recorded_open": isinstance(state.get("position"), dict),
                    "seen_mints_count": len(state.get("seen_mints", [])) if isinstance(state.get("seen_mints", []), list) else "invalid",
                }
            print("PUMP.FUN STATE DIAGNOSTIC " + label + ": " + json.dumps(detail, sort_keys=True), flush=True)
        except FileNotFoundError:
            print("PUMP.FUN STATE DIAGNOSTIC " + label + ": file not found", flush=True)
        except Exception as error:
            print("PUMP.FUN STATE DIAGNOSTIC " + label + ": unreadable (" + type(error).__name__ + ")", flush=True)


def run_read_only_position_reconciliation():
    """Run one read-only chain check without blocking the scanner or exposing identifiers."""
    try:
        result = reconcile_position()
        fields = (
            "position_recorded_open", "current_token_balance_nonzero",
            "confirmed_buy_found", "successful_confirmed_sell_transactions",
            "confirmed_full_exit_sell_transactions", "transactions_examined",
            "transactions_unavailable", "signature_history_window_incomplete",
            "strategy_pending", "execution_pending_count",
            "on_chain_reconciliation_complete", "confirmed_exit", "state_mutated",
        )
        summary = {key: result[key] for key in fields if key in result}
        print("PUMP.FUN READ-ONLY CHAIN RECONCILIATION: " +
              json.dumps(summary, sort_keys=True), flush=True)
    except ReconciliationError as error:
        print("PUMP.FUN READ-ONLY CHAIN RECONCILIATION UNAVAILABLE: " +
              str(error), flush=True)
    except Exception as error:
        print("PUMP.FUN READ-ONLY CHAIN RECONCILIATION ERROR: " +
              type(error).__name__, flush=True)


def start_read_only_position_reconciliation():
    thread = threading.Thread(
        target=run_read_only_position_reconciliation,
        name="pumpfun-read-only-reconciliation",
        daemon=True,
    )
    thread.start()
    return thread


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
    print("PUMP.FUN MARKET MONITOR DISABLED: replaced by Raydium LaunchLab + Jupiter", flush=True)
    print("RAYDIUM/JUPITER MODE: quote-only; live execution disabled", flush=True)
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
