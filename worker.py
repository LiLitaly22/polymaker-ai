"""Always-on Railway runner for PolyMaker live strategies and wallet connection page.

Wallet ownership is verified by one-time message signatures. Only public addresses
and verification timestamps are stored; no private keys or transactions are handled.
"""
import hmac
import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import urlsplit

from polymarket_us_scanner import fetch_btc_market_snapshots
import established_coin_strategy as established_strategy
import raydium_live as live_adapter
from bitquery_readonly import BitqueryReadOnlyMonitor
from massive_market_data import MassiveDataError, verify_connection as verify_massive_connection

bitquery_monitor = BitqueryReadOnlyMonitor()

from raydium_live import readiness as raydium_live_readiness
from wallet_link import PUBLIC_ORIGIN, WalletLinkError, WalletLinkManager


wallet_links = WalletLinkManager()

# JUP is not an allowed trading asset. This exact legacy mint is recognized only
# so a stale paper-only record can be cleared after independent zero-balance checks.
LEGACY_JUP_MINT = "JUPyiwrYJFskUPiHa7hkeR8VUtAeFoSYbKedZNsDvCN"


def reconcile_stale_jup_paper_position_once():
    """Quarantine legacy JUP state without touching wallet tokens or live execution."""
    try:
        strategy_state = established_strategy._load_state()
        position = strategy_state.get("position")
        if not isinstance(position, dict):
            print("JUP RECONCILIATION CHECK: no saved position record", flush=True)
            return False
        if position.get("symbol") != "JUP":
            return False

        execution_state = live_adapter._state(allow_pending=True)
        if (execution_state.get("pending") is not None
                or execution_state.get("position") is not None):
            pending = execution_state.get("pending")
            tracked = execution_state.get("position")
            pending_action = pending.get("action") if isinstance(pending, dict) else None
            tracked_mint = tracked.get("mint") if isinstance(tracked, dict) else None
            print("JUP RECONCILIATION BLOCKED: pending_transaction=", pending is not None,
                  "pending_action=", pending_action,
                  "tracked_position=", tracked is not None,
                  "tracked_mint=", tracked_mint,
                  "; no state changed", flush=True)
            return False

        # A legacy JUP record marked live is not safe to delete as paper. Preserve
        # it as a quarantined historical record and leave every wallet token alone.
        # With no live adapter position and no pending transaction, it cannot block
        # the adapter's separate cbBTC-only strategy.
        if position.get("live") is True:
            legacy = strategy_state.setdefault("legacy_positions", [])
            if not isinstance(legacy, list):
                print("JUP RECONCILIATION BLOCKED: legacy history is invalid", flush=True)
                return False
            identity = (position.get("mint"), position.get("entry_signature"),
                        position.get("opened_at"))
            already_saved = any(
                isinstance(item, dict)
                and (item.get("mint"), item.get("entry_signature"), item.get("opened_at")) == identity
                for item in legacy
            )
            if not already_saved:
                archived = dict(position)
                archived["quarantined_reason"] = "legacy_non_allowlisted_position"
                archived["quarantined_at"] = int(time.time())
                legacy.append(archived)
                strategy_state["legacy_positions"] = legacy[-100:]
            strategy_state["position"] = None
            established_strategy._save_state(strategy_state)
            print("LEGACY JUP POSITION QUARANTINED: wallet tokens untouched; no adapter position or pending transaction",
                  flush=True)
            return True

        # A paper-only JUP record may be cleared only after a zero-balance check.
        if position.get("live") is not False:
            print("JUP RECONCILIATION BLOCKED: position mode is ambiguous; no state changed", flush=True)
            return False
        saved_mint = position.get("mint")
        if (not isinstance(saved_mint, str)
                or not 32 <= len(saved_mint) <= 44
                or any(ch not in "123456789ABCDEFGHJKLMNPQRSTUVWXYZabcdefghijkmnopqrstuvwxyz" for ch in saved_mint)):
            print("STALE JUP PAPER RECONCILIATION BLOCKED: saved mint is invalid", flush=True)
            return False
        signer = live_adapter._wallet_keypair()
        address = str(signer.pubkey())
        if live_adapter._token_balance_raw(address, saved_mint) != 0:
            print("STALE JUP PAPER RECONCILIATION BLOCKED: wallet still has JUP tokens; no state changed", flush=True)
            return False
        latest_strategy = established_strategy._load_state()
        latest_execution = live_adapter._state(allow_pending=True)
        latest_position = latest_strategy.get("position")
        if (not isinstance(latest_position, dict)
                or latest_position.get("symbol") != "JUP"
                or latest_position.get("mint") != saved_mint
                or latest_position.get("live") is not False
                or latest_execution.get("pending") is not None
                or latest_execution.get("position") is not None
                or live_adapter._token_balance_raw(address, saved_mint) != 0):
            print("STALE JUP PAPER RECONCILIATION BLOCKED: state changed during verification", flush=True)
            return False
        latest_strategy["position"] = None
        established_strategy._save_state(latest_strategy)
        print("STALE PAPER JUP POSITION CLEARED: zero wallet balance; no live position or pending transaction", flush=True)
        return True
    except Exception as error:
        print("JUP RECONCILIATION FAILED SAFELY:", type(error).__name__, flush=True)
        return False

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
        if request_path == "/api/wallet/status":
            self._send_json(200, wallet_links.status())
            return
        if request_path == "/api/pumpfun/manual/status":
            import pumpfun_live
            token = os.environ.get("PUMP_FUN_COMMAND_TOKEN", "").strip()
            if not diagnostic_token_matches(self.headers.get("Authorization"), token):
                self._send_json(401, {"error": "Unauthorized."})
                return
            self._send_json(200, {
                "mode": "manual_commands_only",
                "readiness": pumpfun_live.live_readiness(),
                "automatic_event_trading": False,
            })
            return
        if request_path == "/api/diagnostics/established-position":
            expected_token = os.environ.get("POLYMAKER_DIAGNOSTIC_TOKEN", "")
            if not diagnostic_token_matches(self.headers.get("Authorization"), expected_token):
                self._send_json(401, {"error": "Unauthorized."})
                return
            try:
                readiness = live_adapter.readiness()
                strategy_state = established_strategy._load_state()
                execution_state = live_adapter._state(allow_pending=True)
                signer = live_adapter._wallet_keypair()
                address = str(signer.pubkey())
                positions = []
                for coin in established_strategy.ESTABLISHED_COINS:
                    positions.append({
                        "symbol": coin["symbol"],
                        "strategy_position": bool(
                            strategy_state.get("position")
                            and strategy_state["position"].get("mint") == coin["mint"]
                        ),
                        "live_adapter_position": bool(
                            execution_state.get("position")
                            and execution_state["position"].get("mint") == coin["mint"]
                        ),
                        "wallet_token_balance_raw": str(
                            live_adapter._token_balance_raw(address, coin["mint"])
                        ),
                    })
                self._send_json(200, {
                    "status": "read_only_reconciliation",
                    "live_enabled": bool(readiness.get("enabled")),
                    "live_ready": bool(readiness.get("ready")),
                    "pending_transaction": execution_state.get("pending") is not None,
                    "pending_action": (
                        (execution_state.get("pending") or {}).get("action")
                        if isinstance(execution_state.get("pending"), dict) else None
                    ),
                    "strategy_position_symbol": (
                        (strategy_state.get("position") or {}).get("symbol")
                        if isinstance(strategy_state.get("position"), dict) else None
                    ),
                    "live_adapter_position_symbol": (
                        next((coin["symbol"] for coin in established_strategy.ESTABLISHED_COINS
                              if execution_state.get("position")
                              and execution_state["position"].get("mint") == coin["mint"]), None)
                    ),
                    "wallet_sol": live_adapter._wallet_sol(address),
                    "coins": positions,
                    "state_mutated": False,
                })
            except Exception as error:
                self._send_json(503, {
                    "error": "Read-only reconciliation unavailable.",
                    "reason": type(error).__name__,
                    "state_mutated": False,
                })
            return
        if request_path == "/api/diagnostics/polymarket-us":
            expected_token = os.environ.get("POLYMAKER_DIAGNOSTIC_TOKEN", "")
            if not diagnostic_token_matches(self.headers.get("Authorization"), expected_token):
                self._send_json(401, {"error": "Unauthorized."})
                return
            try:
                # Authenticated, read-only account snapshot using the official US SDK.
                # This route never creates, modifies, or submits orders.
                key_id = os.environ.get("POLYMARKET_US_API_KEY_ID", "").strip()
                secret_key = os.environ.get("POLYMARKET_US_SECRET_KEY", "").strip()
                if not key_id or not secret_key:
                    self._send_json(503, {
                        "status": "credentials_missing",
                        "error": "Polymarket US API Key ID and Secret Key are not configured.",
                        "orders_submitted": False,
                        "state_mutated": False,
                    })
                    return
                from polymarket_us import PolymarketUS
                client = PolymarketUS(key_id=key_id, secret_key=secret_key)
                try:
                    balances = client.account.balances()
                    positions = client.portfolio.positions()
                finally:
                    client.close()
                self._send_json(200, {
                    "status": "read_only_account_snapshot",
                    "balances": balances,
                    "positions": positions,
                    "orders_submitted": False,
                    "state_mutated": False,
                })
            except Exception as error:
                self._send_json(503, {
                    "error": "Polymarket US read-only account check unavailable.",
                    "reason": type(error).__name__,
                    "orders_submitted": False,
                    "state_mutated": False,
                })
            return
        if request_path == "/api/diagnostics/massive-market-data":
            expected_token = os.environ.get("POLYMAKER_DIAGNOSTIC_TOKEN", "")
            if not diagnostic_token_matches(self.headers.get("Authorization"), expected_token):
                self._send_json(401, {"error": "Unauthorized."})
                return
            try:
                # Read-only credential and aggregate check; never feeds trading decisions.
                result = verify_massive_connection()
                self._send_json(200, {
                    "status": "verified",
                    **result,
                    "orders_submitted": False,
                    "state_mutated": False,
                })
            except MassiveDataError as error:
                self._send_json(503, {
                    "status": "unverified",
                    "reason": str(error),
                    "orders_submitted": False,
                    "state_mutated": False,
                })
            except Exception as error:
                self._send_json(503, {
                    "status": "unverified",
                    "reason": type(error).__name__,
                    "orders_submitted": False,
                    "state_mutated": False,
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
        if request_path == "/control":
            try:
                page = Path(__file__).with_name("pumpfun_control.html").read_bytes()
            except OSError:
                self.send_error(503, "PolyMaker control page is unavailable")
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
        wallet_status = raydium_live_readiness()
        bitquery_status = bitquery_monitor.status()
        pumpfun_enabled = pumpfun_live_mode_requested()
        if pumpfun_enabled:
            import pumpfun_live
            pumpfun_readiness = pumpfun_live.live_readiness()
            pumpfun_monitor_status = {
                "connected": False, "mode": "manual_commands_only",
                "automatic_event_trading": False,
                "command_token_configured": bool(os.environ.get("PUMP_FUN_COMMAND_TOKEN", "").strip()),
            }
            active_mode = "pumpfun_manual_live_ready" if (
                pumpfun_readiness.get("ready") and pumpfun_monitor_status["command_token_configured"]
            ) else "pumpfun_manual_blocked"
            active_live_orders = False
        else:
            pumpfun_readiness = {"enabled": False, "ready": False, "mode": "disabled"}
            pumpfun_monitor_status = {"connected": False, "last_error": "live_mode_disabled"}
            active_mode = "established_coins_live" if wallet_status.get("enabled") and wallet_status.get("ready") else "established_coins_paper"
            active_live_orders = bool(wallet_status.get("enabled") and wallet_status.get("ready"))
        jupiter_key_configured = bool(os.environ.get("JUPITER_API_KEY", "").strip())
        raydium_jupiter = {
            "provider": "Established Solana coins (metrics-gated) + Jupiter Swap API V2",
            "mode": "paper" if pumpfun_enabled else ("live" if wallet_status.get("enabled") and wallet_status.get("ready") else "paper"),
            "paper_strategy_enabled": not pumpfun_enabled,
            "jupiter_access_mode": "keyed" if jupiter_key_configured else "keyless_0.5_rps",
            "jupiter_api_key_configured": jupiter_key_configured,
            "live_orders_enabled": bool(not pumpfun_enabled and wallet_status.get("enabled") and wallet_status.get("ready")),
            "live_readiness": wallet_status,
            "ready": bool(wallet_status.get("ready") and not pumpfun_enabled),
        }
        body = json.dumps({
            "status": "ok",
            "mode": active_mode,
            "live_orders_enabled": active_live_orders,
            "established_coins": raydium_jupiter,
            "wallet_preflight": wallet_status,
            "pumpfun_live": {
                "readiness": pumpfun_readiness,
                "monitor": pumpfun_monitor_status,
            },
            "pumpfun_paper_enabled": False,
            "established_coin_monitor_enabled": not pumpfun_enabled,
            "polymarket_us": {"scanner": "btc_up_down_ending_within_20_minutes", "scanner_mode": "read_only", "paper_trading_enabled": False, "live_orders_enabled": False},
            "bitquery_read_only": bitquery_status,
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
        if request_path == "/api/diagnostics/clear-stale-paper-position":
            expected_token = os.environ.get("POLYMAKER_DIAGNOSTIC_TOKEN", "")
            if not diagnostic_token_matches(self.headers.get("Authorization"), expected_token):
                self._send_json(401, {"error": "Unauthorized."})
                return
            try:
                # Clear only a positively identified paper-only record. Never touch
                # live adapter state, pending transactions, or any nonzero token balance.
                strategy_state = established_strategy._load_state()
                execution_state = live_adapter._state(allow_pending=True)
                position = strategy_state.get("position")
                if not isinstance(position, dict) or position.get("live") is not False:
                    self._send_json(409, {"error": "Saved position is not explicitly paper; no change made.", "state_mutated": False})
                    return
                if execution_state.get("pending") is not None or execution_state.get("position") is not None:
                    self._send_json(409, {"error": "Live adapter has a position or pending transaction; no change made.", "state_mutated": False})
                    return
                mint = position.get("mint")
                coin = next((item for item in established_strategy.ESTABLISHED_COINS if item["mint"] == mint), None)
                if coin is None:
                    self._send_json(409, {"error": "Saved paper position mint is not on the allowlist; no change made.", "state_mutated": False})
                    return
                signer = live_adapter._wallet_keypair()
                address = str(signer.pubkey())
                if live_adapter._token_balance_raw(address, mint) != 0:
                    self._send_json(409, {"error": "Wallet has tokens for this mint; no change made.", "state_mutated": False})
                    return
                # Re-read both state files immediately before the only write.
                latest_strategy = established_strategy._load_state()
                latest_execution = live_adapter._state(allow_pending=True)
                latest_position = latest_strategy.get("position")
                if (not isinstance(latest_position, dict)
                        or latest_position.get("live") is not False
                        or latest_position.get("mint") != mint
                        or latest_execution.get("pending") is not None
                        or latest_execution.get("position") is not None
                        or live_adapter._token_balance_raw(address, mint) != 0):
                    self._send_json(409, {"error": "State changed during reconciliation; no change made.", "state_mutated": False})
                    return
                latest_strategy["position"] = None
                established_strategy._save_state(latest_strategy)
                self._send_json(200, {
                    "status": "stale_paper_position_cleared",
                    "symbol": coin["symbol"],
                    "live_position_touched": False,
                    "pending_transaction_touched": False,
                    "state_mutated": True,
                })
            except Exception as error:
                self._send_json(503, {
                    "error": "Safe paper-position reconciliation unavailable.",
                    "reason": type(error).__name__,
                    "state_mutated": False,
                })
            return
        if request_path == "/api/pumpfun/manual/command":
            expected_token = os.environ.get("PUMP_FUN_COMMAND_TOKEN", "").strip()
            if not diagnostic_token_matches(self.headers.get("Authorization"), expected_token):
                self._send_json(401, {"error": "Unauthorized.", "transaction_submitted": False})
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 1 or length > 4096:
                    self._send_json(400, {"error": "Invalid request size.", "transaction_submitted": False})
                    return
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                import pumpfun_manual
                result = pumpfun_manual.execute_manual_command(payload)
                self._send_json(200, {
                    "status": "confirmed", "action": payload.get("action"),
                    "mint": payload.get("mint"), "signature": result["signature"],
                    "explorer_url": result["explorer_url"],
                })
            except (ValueError, UnicodeDecodeError, json.JSONDecodeError) as error:
                self._send_json(400, {"error": str(error), "transaction_submitted": False})
            except Exception as error:
                message = str(error).lower()
                self._send_json(409, {
                    "error": str(error)[:250], "reason": type(error).__name__,
                    "transaction_submitted": "unknown" if ("unresolved" in message or "reconciliation" in message) else False,
                })
            return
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
    """Read-only BTC Up/Down scan; never creates simulated or live orders."""
    snapshots = fetch_btc_market_snapshots(window_minutes=20, limit=500)
    print("POLYMARKET US BTC SCAN COMPLETE:", "markets=", len(snapshots), "mode=read_only", "paper_orders=0", "live_orders=0", flush=True)
    return snapshots


def polymarket_scan_loop():
    """Continuously refresh the Dec 25 BTC Up/Down market filter."""
    interval = scan_interval_seconds()
    while True:
        try:
            scan_once()
        except Exception as error:
            print("POLYMARKET US BTC SCAN FAILED CLOSED:", type(error).__name__, flush=True)
        time.sleep(interval)


def pumpfun_live_mode_requested(env=None):
    env = os.environ if env is None else env
    return env.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() == "true"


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



def close_jup_position_once():
    """Execute the user's explicitly authorized one-shot full JUP position close."""
    request_id = "manual-close-jup-request-20261228"
    try:
        readiness = live_adapter.readiness()
        if not readiness.get("enabled") or not readiness.get("ready"):
            print("MANUAL JUP CLOSE BLOCKED: live execution not ready; no transaction sent",
                  readiness.get("reason", "preflight_failed"), flush=True)
            return
        execution_state = live_adapter._state(allow_pending=True)
        if execution_state.get("pending") is not None:
            print("MANUAL JUP CLOSE BLOCKED: unresolved transaction; no new transaction sent", flush=True)
            return
        tracked = execution_state.get("position")
        if not isinstance(tracked, dict) or tracked.get("mint") != LEGACY_JUP_MINT:
            print("MANUAL JUP CLOSE BLOCKED: exact tracked JUP position not found; no transaction sent",
                  flush=True)
            return
        strategy_state = established_strategy._load_state()
        strategy_position = strategy_state.get("position")
        if strategy_position is not None and (
                not isinstance(strategy_position, dict)
                or strategy_position.get("mint") != LEGACY_JUP_MINT):
            print("MANUAL JUP CLOSE BLOCKED: strategy state contains a different position; no transaction sent",
                  flush=True)
            return
        result = live_adapter.close_legacy_jup_position(request_id)
        if isinstance(strategy_position, dict) and strategy_position.get("mint") == LEGACY_JUP_MINT:
            strategy_state["history"].append({
                "symbol": "JUP", "mint": LEGACY_JUP_MINT,
                "entry_lamports": int(strategy_position.get("entry_lamports", 0)),
                "exit_reason": "manual_close_authorized",
                "mode": "live",
                "exit_signature": result.get("signature"),
                "closed_at": int(time.time()),
            })
            strategy_state["history"] = strategy_state["history"][-500:]
            strategy_state["position"] = None
            established_strategy._save_state(strategy_state)
        print("MANUAL JUP CLOSE COMPLETE: status=", result.get("status"),
              "signature=", result.get("signature", "none"), flush=True)
    except Exception as error:
        print("MANUAL JUP CLOSE FAILED SAFELY:", type(error).__name__, flush=True)

def close_bonk_position_once():
    """Honor an explicit one-shot manual BONK close request, fail-closed."""
    request_flag = os.environ.get("POLYMAKER_CLOSE_BONK_ON_START", "").strip().lower()
    if request_flag != "true":
        return
    bonk_mint = "DezXAZ8z7PnrnRJjz3wXBoRgixCa6xjnB7YaB1pPB263"
    request_id = "manual-close-bonk-request-20261228"
    try:
        readiness = live_adapter.readiness()
        if not readiness.get("enabled") or not readiness.get("ready"):
            print("MANUAL BONK CLOSE BLOCKED: live execution not ready; no transaction sent", flush=True)
            return
        execution_state = live_adapter._state(allow_pending=True)
        if request_id in execution_state.get("completed", []):
            print("MANUAL BONK CLOSE ALREADY COMPLETED: idempotency record found", flush=True)
            return
        if execution_state.get("pending") is not None:
            print("MANUAL BONK CLOSE BLOCKED: unresolved transaction; no new transaction sent", flush=True)
            return
        live_position = execution_state.get("position")
        signer = live_adapter._wallet_keypair()
        wallet_address = str(signer.pubkey())
        balance = live_adapter._token_balance_raw(wallet_address, bonk_mint)
        if not live_position:
            if balance == 0:
                execution_state.setdefault("completed", []).append(request_id)
                execution_state["completed"] = execution_state["completed"][-1000:]
                live_adapter._save(execution_state)
                print("MANUAL BONK CLOSE NOT NEEDED: no adapter position and zero BONK balance", flush=True)
            else:
                print("MANUAL BONK CLOSE BLOCKED: BONK wallet balance exists without matching live position", flush=True)
            return
        if live_position.get("mint") != bonk_mint:
            print("MANUAL BONK CLOSE BLOCKED: active live position is not BONK", flush=True)
            return
        strategy_state = established_strategy._load_state()
        strategy_position = strategy_state.get("position")
        if strategy_position and strategy_position.get("mint") != bonk_mint:
            print("MANUAL BONK CLOSE BLOCKED: strategy state contains a different position", flush=True)
            return
        if balance <= 0:
            print("MANUAL BONK CLOSE BLOCKED: live BONK token balance is zero; reconciliation required", flush=True)
            return
        result = live_adapter.sell(bonk_mint, request_id)
        if strategy_position and strategy_position.get("mint") == bonk_mint:
            strategy_state["history"].append({
                "symbol": "BONK", "mint": bonk_mint,
                "entry_lamports": int(strategy_position.get("entry_lamports", 0)),
                "exit_reason": "manual_close",
                "mode": "live",
                "exit_signature": result["signature"],
                "closed_at": int(time.time()),
            })
            strategy_state["history"] = strategy_state["history"][-500:]
            strategy_state["position"] = None
            established_strategy._save_state(strategy_state)
        print("MANUAL BONK LIVE SELL CONFIRMED: signature=", result["signature"], flush=True)
    except Exception as error:
        print("MANUAL BONK CLOSE FAILED SAFELY:", type(error).__name__, flush=True)



def massive_connection_check_once():
    """Verify Massive credentials and completed reference bars without touching strategy state."""
    if not (os.environ.get("POLYGON_API_KEY") or os.environ.get("MASSIVE_API_KEY") or "").strip():
        print("MASSIVE READ-ONLY CHECK SKIPPED: api_key_missing", flush=True)
        return False
    try:
        result = verify_massive_connection()
        print(
            "MASSIVE READ-ONLY CHECK OK:",
            "ticker=", result["ticker"],
            "1m_bars=", result["one_minute_bars"],
            "5m_bars=", result["five_minute_bars"],
            "strategy_feed=", result["strategy_feed"],
            flush=True,
        )
        return True
    except MassiveDataError as error:
        print("MASSIVE READ-ONLY CHECK FAILED:", str(error), flush=True)
    except Exception as error:
        print("MASSIVE READ-ONLY CHECK FAILED:", type(error).__name__, flush=True)
    return False


def run_forever():
    interval = scan_interval_seconds()
    print("SCAN INTERVAL SECONDS:", interval, flush=True)
    start_health_server()
    massive_thread = threading.Thread(target=massive_connection_check_once, name="massive-market-data-check", daemon=True)
    massive_thread.start()
    polymarket_thread = threading.Thread(target=polymarket_scan_loop, name="polymarket-us-btc-scanner", daemon=True)
    polymarket_thread.start()
    print("POLYMARKET US BTC SCANNER STARTED:", bool(polymarket_thread.is_alive()), flush=True)
    bitquery_thread = bitquery_monitor.start()
    print("BITQUERY READ-ONLY MONITOR STARTED:", bool(bitquery_thread), flush=True)
    pumpfun_enabled = os.environ.get("PUMP_FUN_LIVE_TRADING_ENABLED", "").strip().lower() == "true"
    if pumpfun_enabled:
        import pumpfun_live
        import pumpfun_manual
        print("PUMP.FUN MANUAL MINT MODE REQUESTED; AUTOMATIC EVENT TRADING DISABLED; ESTABLISHED-COIN EXECUTOR PAUSED", flush=True)
        # User-supplied HTTP commands are the sole Pump.fun execution trigger.
        # No launch, creator-sale, or profit-target event monitor is started.
        while True:
            readiness = pumpfun_live.live_readiness()
            command_token_ready = bool(os.environ.get("PUMP_FUN_COMMAND_TOKEN", "").strip())
            if not readiness.get("ready") or not command_token_ready:
                print("PUMP.FUN MANUAL COMMANDS BLOCKED:", readiness.get("reason", "command token missing"), flush=True)
            else:
                print("PUMP.FUN MANUAL COMMAND API READY; automatic event trading remains disabled", flush=True)
            time.sleep(60)
    else:
        print("ESTABLISHED SOLANA COINS: metrics-gated discovery; completed 1m/5m OHLCV signals; Jupiter execution safeguards active", flush=True)
        close_bonk_position_once()
        close_jup_position_once()
        reconcile_stale_jup_paper_position_once()
        monitor_thread = established_strategy.start_monitor()
        print("ESTABLISHED COIN JUPITER MONITOR STARTED:", bool(monitor_thread), flush=True)
        # Preserve the existing established-coin monitor unchanged when the
        # separate Pump.fun creator-exit mode is not explicitly enabled.
        while True:
            if monitor_thread is not None and not monitor_thread.is_alive():
                print("ESTABLISHED COIN MONITOR THREAD STOPPED; restarting monitor", flush=True)
                monitor_thread = established_strategy.start_monitor()
            time.sleep(30)


if __name__ == "__main__":
    run_forever()