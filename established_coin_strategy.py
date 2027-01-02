"""Established-coin-only Jupiter strategy.

Candidates come from broad, metrics-filtered Solana discovery and must pass completed 1m/5m candle signals.
SOL is the quote/fee asset, not a SOL-to-SOL swap candidate. No launch feed,
creator tracking, or automatic token discovery is used by this strategy.
"""
from __future__ import annotations

import json
import math
import os
import threading
import time
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

import requests

import candle_signals
import dynamic_coin_discovery
import movement_intelligence
import raydium_live as live_adapter
from raydium_live import (
    readiness as live_readiness,
    buy as live_buy,
    sell as live_sell,
    get_position as get_live_position,
    LiveExecutionError,
)

JUPITER_ORDER_URL = "https://api.jup.ag/swap/v2/order"
SOL_MINT = "So11111111111111111111111111111111111111112"
LAMPORTS_PER_SOL = 1_000_000_000
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"
USDC_UNITS = 1_000_000
PAPER_BUY_USD = 5.00
MIN_NET_PROFIT_PCT = 0.10
# Conservative allowance for the next Solana transaction's network/priority fee.
# Swap/DEX route fees and price impact are already reflected in Jupiter outAmount.
ESTIMATED_EXIT_NETWORK_FEE_LAMPORTS = 100_000
ESTIMATED_PAPER_ENTRY_NETWORK_FEE_LAMPORTS = 100_000
STOP_LOSS_MULTIPLE = 0.85
MOMENTUM_SAMPLES_REQUIRED = 2
MOMENTUM_SAMPLE_SPACING_SECONDS = 5
MAX_PRICE_IMPACT_PCT = 7.5  # Broader Jupiter route tolerance; round-trip loss gate remains 15%.
MAX_ROUNDTRIP_LOSS_PCT = 15.0
SCAN_INTERVAL_SECONDS = 5
MAX_MOVEMENT_CANDIDATES = 12
DEXSCREENER_TOKEN_PAIRS_URL = "https://api.dexscreener.com/token-pairs/v1/solana/{mint}"
FLOW_MAX_RESPONSE_AGE_SECONDS = 90
FLOW_MIN_LIQUIDITY_USD = 100_000
FLOW_MIN_M5_TRADES = 5
FLOW_DOMINANCE_RATIO = 0.60

# Live static allowlist remains restricted to cbBTC.
ESTABLISHED_COINS = (
    {"symbol": "cbBTC", "mint": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij"},
)

# Broader paper-only universe. These non-Pump.fun candidates were screened for
# liquidity, recent volume, and token-authority risk; this list never authorizes live orders.
PAPER_COINS = (
    *ESTABLISHED_COINS,
    {"symbol": "KMNO", "mint": "KMNo3nJsBXfcpJTVhZcXLW7RmTwTt4GVFE7suUBo9sS"},
    {"symbol": "POPCAT", "mint": "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr"},
)

_SESSION = requests.Session()
_FLOW_SESSION = requests.Session()
_LOCK = threading.RLock()
_LAST_REQUEST = 0.0
_RATE_LIMIT_UNTIL = 0.0
_SOL_USD_CACHE = {"at": 0.0, "quote": None}
_POSITION_QUOTE_CACHE = {"at": 0.0, "key": None, "quote": None}
_STOP = threading.Event()
_STARTED = False


class EstablishedStrategyError(RuntimeError):
    pass


def _headers():
    headers = {"Accept": "application/json"}
    key = os.environ.get("JUPITER_API_KEY", "").strip()
    if key:
        headers["x-api-key"] = key
    return headers


def _quote(input_mint: str, output_mint: str, amount: int):
    global _LAST_REQUEST, _RATE_LIMIT_UNTIL
    # Keep below the production key rate and honor server cooldowns after 429.
    min_interval = max(5.0, float(os.environ.get("JUPITER_MIN_REQUEST_INTERVAL_SECONDS", "6.0")))
    with _LOCK:
        now = time.monotonic()
        delay = max(min_interval - (now - _LAST_REQUEST), _RATE_LIMIT_UNTIL - now)
        if delay > 0:
            time.sleep(delay)
        response = _SESSION.get(
            JUPITER_ORDER_URL,
            params={"inputMint": input_mint, "outputMint": output_mint,
                    "amount": str(int(amount)), "slippageBps": "700"},
            headers=_headers(), timeout=15,
        )
        _LAST_REQUEST = time.monotonic()
        if response.status_code == 429:
            # Jupiter's reset header is an absolute Unix timestamp. Prefer it
            # over Retry-After so we resume only when the shared sliding-window
            # bucket actually releases a request slot.
            reset_at = response.headers.get("x-ratelimit-reset", "")
            cooldown = None
            try:
                if reset_at:
                    cooldown = max(0.0, float(reset_at) - time.time())
            except (TypeError, ValueError):
                cooldown = None
            if cooldown is None:
                retry_after = response.headers.get("Retry-After", "")
                try:
                    cooldown = max(0.0, float(retry_after))
                except (TypeError, ValueError):
                    cooldown = 15.0
            _RATE_LIMIT_UNTIL = time.monotonic() + max(30.0, cooldown)
        response.raise_for_status()
    payload = response.json()
    if (not isinstance(payload, dict) or payload.get("errorCode")
            or payload.get("errorMessage")):
        raise EstablishedStrategyError("Jupiter quote unavailable")
    return payload


def _safe_http_error_hint(exc):
    """Classify upstream HTTP errors without logging response bodies or secrets."""
    response = getattr(exc, "response", None)
    if response is None:
        return "no_response"
    if getattr(response, "status_code", None) == 429:
        body = str(getattr(response, "text", "") or "").lower()
        if "[api gateway]" in body:
            return "api_gateway_rate_limit"
        if "too many requests" in body:
            return "firewall_rate_limit"
        return "rate_limit_unspecified"
    return "upstream_http_error"

def _sol_usd_quote():
    """Cache the SOL/USD reference quote briefly; it need not be fetched per scan."""
    now = time.monotonic()
    with _LOCK:
        cached = _SOL_USD_CACHE.get("quote")
        if cached is not None and now - float(_SOL_USD_CACHE.get("at", 0)) < 60.0:
            return cached
        quote = _quote(SOL_MINT, USDC_MINT, LAMPORTS_PER_SOL)
        _SOL_USD_CACHE.update({"at": time.monotonic(), "quote": quote})
        return quote


def _position_quote(position):
    """Reuse the latest executable position quote briefly between candle checks."""
    key = (str(position.get("mint")), str(position.get("token_amount_raw")),
           str(position.get("opened_at", "")))
    now = time.monotonic()
    with _LOCK:
        cached = _POSITION_QUOTE_CACHE.get("quote")
        if (_POSITION_QUOTE_CACHE.get("key") == key and cached is not None
                and now - float(_POSITION_QUOTE_CACHE.get("at", 0)) < 15.0):
            return cached
        quote = _quote(position["mint"], SOL_MINT, int(position["token_amount_raw"]))
        _POSITION_QUOTE_CACHE.update({"at": time.monotonic(), "key": key, "quote": quote})
        return quote

def _impact_pct(quote):
    if quote.get("priceImpact") is not None:
        return abs(float(quote["priceImpact"]))
    return abs(float(quote.get("priceImpactPct", "0"))) * 100.0


def _state_path():
    return Path(os.environ.get(
        "ESTABLISHED_COIN_STATE_PATH", "/data/established_coin_state.json"
    ))


def _load_state():
    path = _state_path()
    try:
        state = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return {"position": None, "cursor": 0, "history": [], "momentum": {}}
    except (OSError, ValueError) as exc:
        raise EstablishedStrategyError("Established-coin state unreadable; halted") from exc
    if not isinstance(state, dict):
        raise EstablishedStrategyError("Established-coin state invalid; halted")
    state.setdefault("position", None)
    state.setdefault("cursor", 0)
    state.setdefault("history", [])
    state.setdefault("momentum", {})
    if not isinstance(state["history"], list) or not isinstance(state["cursor"], int):
        raise EstablishedStrategyError("Established-coin state structure invalid; halted")
    if state["position"] is not None and not isinstance(state["position"], dict):
        raise EstablishedStrategyError("Established-coin position invalid; halted")
    return state


def _save_state(state):
    path = _state_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + ".tmp")
    temp.write_text(json.dumps(state, separators=(",", ":"), sort_keys=True), encoding="utf-8")
    os.replace(temp, path)


def _screen_coin(coin):
    # Screen at the same USD notional as the live adapter's $5.00 trade cap.
    # The old fixed 0.001 SOL screen could be far smaller than the actual order
    # and fail to find a route even when the intended order was routable.
    sol_usd_quote = _sol_usd_quote()
    sol_usd_units = int(sol_usd_quote.get("outAmount", "0"))
    if sol_usd_units <= 0 or not sol_usd_quote.get("routePlan"):
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=sol_usd_route_unavailable", flush=True)
        return None
    sol_price_usd = sol_usd_units / USDC_UNITS
    amount = int((PAPER_BUY_USD / sol_price_usd) * LAMPORTS_PER_SOL)
    if amount <= 0:
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=invalid_usd_sized_amount", flush=True)
        return None
    buy_quote = _quote(SOL_MINT, coin["mint"], amount)
    token_out = int(buy_quote.get("outAmount", "0"))
    if token_out <= 0 or not buy_quote.get("routePlan"):
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=buy_route_unavailable", "amount_lamports=", amount, flush=True)
        return None
    sell_quote = _quote(coin["mint"], SOL_MINT, token_out)
    sol_out = int(sell_quote.get("outAmount", "0"))
    if sol_out <= 0 or not sell_quote.get("routePlan"):
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=sell_route_unavailable", flush=True)
        return None
    impact_pct = _impact_pct(sell_quote)
    if impact_pct > MAX_PRICE_IMPACT_PCT:
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=price_impact", "impact_pct=", round(impact_pct, 3), flush=True)
        return None
    loss_pct = max(0.0, (1.0 - sol_out / amount) * 100.0)
    if loss_pct > MAX_ROUNDTRIP_LOSS_PCT:
        print("ESTABLISHED COIN SCREEN REJECTED:", coin["symbol"],
              "reason=roundtrip_loss", "loss_pct=", round(loss_pct, 3), flush=True)
        return None
    # USD/token avoids false momentum signals caused by SOL/USD moving.
    price_proxy = ((amount / LAMPORTS_PER_SOL) * sol_price_usd) / token_out
    return {"token_amount_raw": token_out, "entry_lamports": amount,
            "roundtrip_loss_pct": loss_pct, "price_proxy": price_proxy}



def _chart_rhythm_features(prices, radius=2):
    """Summarize recurring swing timing and size from sampled prices."""
    clean = [float(p) for p in prices if isinstance(p, (int, float)) and p > 0]
    if len(clean) < 12:
        return {"phase": "building_rhythm", "swings": 0, "cycle_samples": None,
                "dip_pct": None, "rally_pct": None, "regularity": None}
    pivots = []
    for i in range(radius, len(clean) - radius):
        left, right = clean[i-radius:i], clean[i+1:i+radius+1]
        if all(clean[i] < value for value in left + right):
            pivots.append((i, "trough", clean[i]))
        elif all(clean[i] > value for value in left + right):
            pivots.append((i, "peak", clean[i]))
    troughs = [item for item in pivots if item[1] == "trough"]
    cycle_lengths = [troughs[i][0] - troughs[i-1][0] for i in range(1, len(troughs))]
    cycle = sum(cycle_lengths) / len(cycle_lengths) if cycle_lengths else None
    regularity = None
    if len(cycle_lengths) >= 2 and cycle:
        mad = sum(abs(value - cycle) for value in cycle_lengths) / len(cycle_lengths)
        regularity = max(0.0, 1.0 - mad / cycle)
    dip_values, rally_values = [], []
    for previous, current in zip(pivots, pivots[1:]):
        if previous[1] == "peak" and current[1] == "trough":
            dip_values.append((previous[2] - current[2]) / previous[2] * 100.0)
        elif previous[1] == "trough" and current[1] == "peak":
            rally_values.append((current[2] - previous[2]) / previous[2] * 100.0)
    last_pivot = pivots[-1] if pivots else None
    phase = "forming_swing"
    if last_pivot:
        phase = "rebound_after_trough" if last_pivot[1] == "trough" else "pullback_after_peak"
    if len(clean) >= 4 and phase == "forming_swing":
        recent_change = math.log(clean[-1] / clean[-4])
        phase = "rising_leg" if recent_change > 0 else "falling_leg" if recent_change < 0 else phase
    return {
        "phase": phase, "swings": len(pivots),
        "cycle_samples": round(cycle, 2) if cycle is not None else None,
        "cycle_seconds": round(cycle * MOMENTUM_SAMPLE_SPACING_SECONDS, 1) if cycle is not None else None,
        "dip_pct": round(sum(dip_values) / len(dip_values), 3) if dip_values else None,
        "rally_pct": round(sum(rally_values) / len(rally_values), 3) if rally_values else None,
        "regularity": round(regularity, 3) if regularity is not None else None,
        "samples_from_last_pivot": len(clean) - 1 - last_pivot[0] if last_pivot else None,
    }


def _chart_pattern_signal(prices, lookback=6, horizon=3, neighbors=5):
    """Classify the current chart by matching prior return-shape windows.

    Returns BUY, SELL, or HOLD. Analog windows must be historical (never overlap
    the current window); the median forward return of the closest shapes drives
    the decision. A short-term momentum check prevents buying a falling chart.
    """
    clean = [float(p) for p in prices if isinstance(p, (int, float)) and p > 0]
    rhythm = _chart_rhythm_features(clean)
    if len(clean) < 30:
        return {"signal": "HOLD", "reason": "building_chart_history", "matches": 0,
                "rhythm": rhythm}
    returns = [math.log(clean[i] / clean[i - 1]) for i in range(1, len(clean))]
    current = returns[-lookback:]
    current_scale = max(sum(abs(x) for x in current) / len(current), 1e-9)
    current_shape = [x / current_scale for x in current]
    candidates = []
    # Candidate shape must have a complete forward horizon before the live window.
    last_start = len(returns) - lookback - horizon
    for start in range(0, last_start + 1):
        window = returns[start:start + lookback]
        scale = max(sum(abs(x) for x in window) / len(window), 1e-9)
        shape = [x / scale for x in window]
        distance = math.sqrt(sum((a - b) ** 2 for a, b in zip(current_shape, shape)) / lookback)
        future = sum(returns[start + lookback:start + lookback + horizon])
        candidates.append((distance, future))
    candidates.sort(key=lambda item: item[0])
    nearest = candidates[:neighbors]
    if len(nearest) < 3 or nearest[0][0] > 1.35:
        return {"signal": "HOLD", "reason": "no_reliable_pattern_match",
                "matches": len(nearest), "rhythm": rhythm}
    outcomes = sorted(item[1] for item in nearest)
    median_forward = outcomes[len(outcomes) // 2]
    short_trend = sum(returns[-3:]) / 3
    # These are model confidence thresholds, not fixed trade profit targets.
    if median_forward > 0.0015 and short_trend > 0:
        signal = "BUY"
    elif median_forward < -0.0015 or short_trend < -0.002:
        signal = "SELL"
    else:
        signal = "HOLD"
    return {"signal": signal, "reason": "historical_pattern_match",
            "matches": len(nearest), "median_forward_return": median_forward,
            "short_trend": short_trend, "best_match_distance": nearest[0][0],
            "rhythm": rhythm}


def _net_profit_gate(position, quoted_exit_lamports, live_mode):
    """Require projected proceeds to clear entry cost, fees, and a 2% net target."""
    try:
        if live_mode:
            execution = live_adapter._state(allow_pending=True)
            live_position = execution.get("position")
            if (isinstance(live_position, dict)
                    and live_position.get("mint") == position.get("mint")
                    and (live_position.get("accounting_status") != "confirmed"
                         or live_position.get("entry_net_cashflow_lamports") is None)):
                live_adapter.reconcile_entry_accounting(execution)
                live_position = execution.get("position")
            if (not isinstance(live_position, dict)
                    or live_position.get("mint") != position.get("mint")
                    or live_position.get("accounting_status") != "confirmed"
                    or live_position.get("entry_net_cashflow_lamports") is None):
                return {"eligible": False, "reason": "confirmed_entry_fee_accounting_unavailable"}
            entry_net_cashflow = int(live_position["entry_net_cashflow_lamports"])
        else:
            entry_cost = int(position["entry_lamports"])
            entry_net_cashflow = -(entry_cost + ESTIMATED_PAPER_ENTRY_NETWORK_FEE_LAMPORTS)

        # Jupiter's outAmount already reflects route/swap fees and quoted price impact.
        # Subtract only the estimated on-chain fee here; do not double-count buy fees.
        projected_exit_net = int(quoted_exit_lamports) - ESTIMATED_EXIT_NETWORK_FEE_LAMPORTS
        projected_net_profit = entry_net_cashflow + projected_exit_net
        entry_cost_net = abs(entry_net_cashflow)
        target_profit = math.ceil(entry_cost_net * MIN_NET_PROFIT_PCT / 100.0)
        return {
            "eligible": projected_net_profit >= target_profit,
            "reason": "net_profit_target_met" if projected_net_profit >= target_profit else "waiting_for_fee_adjusted_profit",
            "projected_net_profit_lamports": projected_net_profit,
            "target_net_profit_lamports": target_profit,
            "entry_net_cashflow_lamports": entry_net_cashflow,
            "projected_exit_net_lamports": projected_exit_net,
        }
    except (KeyError, TypeError, ValueError, LiveExecutionError):
        return {"eligible": False, "reason": "fee_accounting_unavailable"}


def _record_chart_price(state, mint, price, now=None):
    now = int(time.time()) if now is None else int(now)
    histories = state.setdefault("chart_history", {})
    samples = histories.setdefault(mint, [])
    if samples and now - int(samples[-1]["at"]) < MOMENTUM_SAMPLE_SPACING_SECONDS:
        return samples
    samples.append({"at": now, "price": float(price)})
    samples[:] = samples[-1000:]
    return samples


def _trade_flow_signal(mint, now=None):
    """Read fresh DEX Screener m5 buys/sells from the deepest cbBTC/USDC pool.

    Counts are actual indexed swap transactions, not inferred from candle direction.
    Missing, stale, malformed, illiquid, or low-activity data always returns HOLD.
    """
    try:
        response = _FLOW_SESSION.get(
            DEXSCREENER_TOKEN_PAIRS_URL.format(mint=mint), timeout=10
        )
        response.raise_for_status()
        payload = response.json()
        if not isinstance(payload, list):
            return {"signal": "HOLD", "reason": "invalid_market_flow_payload"}

        # The API exposes rolling m5 counts but no per-count timestamp. Require a
        # recent HTTP Date and account for intermediary cache Age when available.
        date_header = response.headers.get("Date")
        if not date_header:
            return {"signal": "HOLD", "reason": "market_flow_timestamp_missing"}
        server_time = parsedate_to_datetime(date_header)
        if server_time.tzinfo is None:
            server_time = server_time.replace(tzinfo=timezone.utc)
        observed_now = (datetime.now(timezone.utc) if now is None
                       else datetime.fromtimestamp(float(now), timezone.utc))
        cache_age = float(response.headers.get("Age", "0") or 0)
        response_age = (observed_now - server_time).total_seconds() + cache_age
        if response_age < -5 or response_age > FLOW_MAX_RESPONSE_AGE_SECONDS:
            return {"signal": "HOLD", "reason": "stale_market_flow_data",
                    "response_age_seconds": round(response_age, 1)}

        pools = []
        for pair in payload:
            if not isinstance(pair, dict) or pair.get("chainId") != "solana":
                continue
            base = (pair.get("baseToken") or {}).get("address")
            quote = (pair.get("quoteToken") or {}).get("address")
            # Pin the market to the cbBTC/USDC pair family; don't mix unrelated
            # wrapped-BTC markets or infer buy/sell direction from price movement.
            if {base, quote} != {mint, USDC_MINT}:
                continue
            liquidity = float((pair.get("liquidity") or {}).get("usd") or 0)
            if liquidity < FLOW_MIN_LIQUIDITY_USD:
                continue
            m5 = (pair.get("txns") or {}).get("m5")
            if not isinstance(m5, dict):
                continue
            raw_buys, raw_sells = m5.get("buys"), m5.get("sells")
            if raw_buys is None or raw_sells is None:
                continue
            buys, sells = int(raw_buys), int(raw_sells)
            if buys < 0 or sells < 0:
                continue
            # DEX Screener's buys/sells are relative to baseToken. Reverse the
            # direction when cbBTC is the quote asset.
            if base != mint:
                buys, sells = sells, buys
            pools.append({
                "pair_address": pair.get("pairAddress"),
                "liquidity_usd": liquidity, "buys": buys, "sells": sells,
            })

        if not pools:
            return {"signal": "HOLD", "reason": "no_liquid_cbbtc_usdc_pool",
                    "response_age_seconds": round(response_age, 1)}
        pool = max(pools, key=lambda item: item["liquidity_usd"])
        buys, sells = pool["buys"], pool["sells"]
        total = buys + sells
        buy_ratio = buys / total if total else 0.0
        if total < FLOW_MIN_M5_TRADES:
            signal, reason = "HOLD", "insufficient_recent_trade_count"
        elif buys >= 3 and buy_ratio >= FLOW_DOMINANCE_RATIO:
            signal, reason = "BUY", "buy_transactions_dominant"
        elif sells >= 3 and (1.0 - buy_ratio) >= FLOW_DOMINANCE_RATIO:
            signal, reason = "SELL", "sell_transactions_dominant"
        else:
            signal, reason = "HOLD", "no_clear_transaction_dominance"
        return {
            "signal": signal, "reason": reason,
            "pair_address": pool["pair_address"],
            "liquidity_usd": pool["liquidity_usd"],
            "buys_m5": buys, "sells_m5": sells, "total_m5": total,
            "buy_ratio": round(buy_ratio, 4),
            "response_age_seconds": round(response_age, 1),
        }
    except (requests.RequestException, ValueError, TypeError, KeyError, OverflowError):
        return {"signal": "HOLD", "reason": "market_flow_unavailable"}


def _record_trade_flow(state, mint, flow, now=None):
    """Persist timestamped market-flow snapshots for later walk-forward review."""
    now = int(time.time()) if now is None else int(now)
    histories = state.setdefault("trade_flow_history", {})
    samples = histories.setdefault(mint, [])
    if samples and now - int(samples[-1]["at"]) < 10:
        return samples
    row = {"at": now}
    for key in ("signal", "reason", "pair_address", "liquidity_usd",
                "buys_m5", "sells_m5", "total_m5", "buy_ratio",
                "response_age_seconds"):
        if key in flow:
            row[key] = flow[key]
    samples.append(row)
    samples[:] = samples[-2000:]
    return samples


def _resolve_pool_address(mint):
    try:
        candidates = dynamic_coin_discovery.discover_candidates()
        match = next((item for item in candidates if item.get("mint") == mint and item.get("pair_address")), None)
        if match:
            return match["pair_address"]
    except (requests.RequestException, ValueError, TypeError):
        pass
    response = _FLOW_SESSION.get(DEXSCREENER_TOKEN_PAIRS_URL.format(mint=mint), timeout=10)
    response.raise_for_status()
    payload = response.json()
    pools = [item for item in payload if isinstance(item, dict) and item.get("chainId") == "solana" and item.get("pairAddress")]
    if not pools:
        raise EstablishedStrategyError("No Solana candle pool found")
    return max(pools, key=lambda item: float((item.get("liquidity") or {}).get("usd") or 0))["pairAddress"]


def _publish_dynamic_live_allowlist(candidates, now=None):
    """Publish only fresh discovery rows that satisfy established-market thresholds."""
    observed_at = time.time() if now is None else float(now)
    verified = []
    for item in candidates:
        try:
            metrics = [float(item.get(key, 0)) for key in
                       ("pool_age_days", "market_cap_usd", "liquidity_usd", "volume_1h_usd")]
            if (not all(math.isfinite(value) for value in metrics)
                    or metrics[0] < 30 or metrics[1] < 500_000
                    or metrics[2] < 100_000 or metrics[3] < 25_000
                    or not isinstance(item.get("pair_address"), str)):
                continue
            verified.append({"mint": str(item["mint"]), "symbol": str(item.get("symbol") or item["mint"][:8]), "pair_address": item["pair_address"], "pool_age_days": float(item["pool_age_days"]), "market_cap_usd": float(item["market_cap_usd"]), "liquidity_usd": float(item["liquidity_usd"]), "volume_1h_usd": float(item["volume_1h_usd"])})
        except (KeyError, TypeError, ValueError):
            continue
    path = Path(os.environ.get("POLYMAKER_ESTABLISHED_LIVE_ALLOWLIST_PATH", "/data/established_coin_live_allowlist.json"))
    temporary = path.with_name(path.name + ".tmp")
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        temporary.write_text(json.dumps({"observed_at": observed_at, "candidates": verified}, separators=(",", ":"), sort_keys=True), encoding="utf-8")
        os.replace(temporary, path)
    except OSError as exc:
        print("DYNAMIC ESTABLISHED LIVE ALLOWLIST WRITE FAILED:", type(exc).__name__, flush=True)
        return 0
    return len(verified)

def _candle_bundle(mint, pool_address=None):
    """Build chart confirmations and a separate multi-signal movement score."""
    pool = pool_address or _resolve_pool_address(mint)
    one = candle_signals.fetch_closed_candles(pool, mint, "1m")
    five = candle_signals.fetch_closed_candles(pool, mint, "5m")
    one_signal = _chart_pattern_signal([item["close"] for item in one])
    five_signal = _chart_pattern_signal([item["close"] for item in five])
    flow = _trade_flow_signal(mint)
    market_data = {
        "buys_m5": flow.get("buys_m5", -1),
        "sells_m5": flow.get("sells_m5", -1),
        "liquidity_usd": flow.get("liquidity_usd", -1),
    }
    movement = movement_intelligence.score_candidate(one, five, market_data)
    return {"pool_address": pool, "1m": one_signal, "5m": five_signal,
            "movement": movement, "market_flow": flow,
            "latest_1m_at": one[-1]["timestamp"], "latest_5m_at": five[-1]["timestamp"]}


def _signal_votes(bundle):
    """Count independent 1m, 5m and transaction-flow BUY/SELL signals."""
    signals = (
        bundle.get("1m", {}).get("signal"),
        bundle.get("5m", {}).get("signal"),
        bundle.get("market_flow", {}).get("signal"),
    )
    return {
        "BUY": sum(signal == "BUY" for signal in signals),
        "SELL": sum(signal == "SELL" for signal in signals),
        "HOLD": sum(signal not in ("BUY", "SELL") for signal in signals),
    }

def _strong_buy_timeframes(bundle):
    """Return chart timeframes with unusually clear historical-pattern BUY evidence.

    Strength requires at least four close historical analogues, a close shape match,
    a forward-return median at least twice the ordinary BUY threshold, and positive
    recent trend. DEX transaction flow has no calibrated confidence field, so it
    cannot be labeled STRONG by itself.
    """
    strong = []
    for timeframe in ("1m", "5m"):
        signal = bundle.get(timeframe, {})
        if (signal.get("signal") == "BUY"
                and int(signal.get("matches", 0) or 0) >= 4
                and float(signal.get("best_match_distance", float("inf"))) <= 0.9
                and float(signal.get("median_forward_return", 0) or 0) >= 0.003
                and float(signal.get("short_trend", 0) or 0) > 0):
            strong.append(timeframe)
    return strong


def _buy_entry_confirmed(bundle):
    """Preserve the original chart gate and add independent chart/flow entry paths.

    The original 1m BUY with no 5m SELL remains valid even when flow is missing.
    Additional paths require 5m not to be SELL: either 5m BUY plus fresh flow BUY,
    or one unusually strong completed-chart BUY. Flow never replaces chart signals.
    """
    one = bundle.get("1m", {}).get("signal")
    five = bundle.get("5m", {}).get("signal")
    flow = bundle.get("market_flow", {}).get("signal")
    original_chart_gate = one == "BUY" and five != "SELL"
    additive_flow_gate = five == "BUY" and flow == "BUY" and one != "SELL"
    strong_timeframes = _strong_buy_timeframes(bundle)
    additive_strong_gate = bool(strong_timeframes) and five != "SELL"
    votes = _signal_votes(bundle)
    return (original_chart_gate or additive_flow_gate or additive_strong_gate,
            strong_timeframes, votes)


def _rank_movement_candidates(candidates, state):
    """Score every discovered candidate and rank strongest first.

    Ranking is advisory only: the existing 1m/5m chart-pattern gate, fresh live
    allowlist, route checks, fee accounting and execution preflight still apply.
    """
    ranked = []
    diagnostics = []
    # Bound chart/flow API work per cycle; discovery is broader than this live
    # scoring shortlist, and the shortlist is refreshed on every scan.
    shortlist = list(candidates)[:MAX_MOVEMENT_CANDIDATES]
    for coin in shortlist:
        mint = coin.get("mint")
        if not mint:
            continue
        try:
            bundle = _candle_bundle(mint, coin.get("pair_address"))
            movement = bundle["movement"]
            confirmed, strong_timeframes, votes = _buy_entry_confirmed(bundle)
            chart_ok = confirmed
            row = dict(coin)
            row["movement"] = movement
            row["chart_confirmed"] = chart_ok
            row["candle_bundle"] = bundle
            ranked.append(row)
            diagnostics.append({
                "symbol": row.get("symbol", mint[:8]),
                "score": movement["score"],
                "chart_confirmed": chart_ok,
                "buy_votes": votes["BUY"],
                "strong_buy_timeframes": strong_timeframes,
                "sell_votes": votes["SELL"],
                "signal_votes": votes,
                "flow_reason": bundle.get("market_flow", {}).get("reason", "market_flow_missing"),
                "warnings": movement["warnings"],
            })
        except (requests.RequestException, ValueError, TypeError,
                candle_signals.CandleDataError, movement_intelligence.MovementDataError) as exc:
            diagnostics.append({"symbol": coin.get("symbol", mint[:8]),
                                "score": None, "chart_confirmed": False,
                                "reason": type(exc).__name__})
    ranked.sort(key=lambda row: row["movement"]["score"], reverse=True)
    state["movement_ranking"] = diagnostics[:MAX_MOVEMENT_CANDIDATES]
    state["movement_ranking_meta"] = {"discovered": len(candidates),
                                      "scored": len(shortlist),
                                      "at": int(time.time())}
    if ranked:
        print("POLYMAKER MOVEMENT RANKING:", [
            {"symbol": row.get("symbol"), "score": row["movement"]["score"],
             "chart_confirmed": row["chart_confirmed"]}
            for row in ranked[:10]
        ], flush=True)
    return ranked


def _momentum_confirmed(state, mint, price_proxy=None, pool_address=None):
    try:
        signals = _candle_bundle(mint, pool_address)
    except (requests.RequestException, ValueError, TypeError, candle_signals.CandleDataError) as exc:
        print("ESTABLISHED COIN CANDLE CHECK HOLD:", mint, type(exc).__name__, flush=True)
        return False
    state.setdefault("candle_signals", {})[mint] = signals
    _save_state(state)
    print("ESTABLISHED COIN 1M/5M CANDLE CHECK:", signals, flush=True)
    confirmed, strong_timeframes, votes = _buy_entry_confirmed(signals)
    print("ESTABLISHED COIN SIGNAL VOTE:", votes,
          "strong_buy_timeframes=", strong_timeframes, flush=True)
    return confirmed


def _clear_verified_stale_paper_position(state, position):
    """Clear only a paper record proven unrelated to any live wallet holding."""
    if position.get("live") is not False:
        return False
    mint = position.get("mint")
    if mint not in {coin["mint"] for coin in ESTABLISHED_COINS}:
        return False
    try:
        execution = live_adapter._state(allow_pending=True)
        if execution.get("pending") is not None or execution.get("position") is not None:
            return False
        signer = live_adapter._wallet_keypair()
        address = str(signer.pubkey())
        if live_adapter._token_balance_raw(address, mint) != 0:
            return False
        # Re-read both state files immediately before clearing the stale paper record.
        latest = _load_state()
        latest_position = latest.get("position")
        execution = live_adapter._state(allow_pending=True)
        if (not isinstance(latest_position, dict)
                or latest_position.get("live") is not False
                or latest_position.get("mint") != mint
                or execution.get("pending") is not None
                or execution.get("position") is not None
                or live_adapter._token_balance_raw(address, mint) != 0):
            return False
        latest["position"] = None
        _save_state(latest)
        print("ESTABLISHED COIN STALE PAPER POSITION CLEARED SAFELY:",
              position.get("symbol"), "live_position=false pending=false wallet_tokens=0",
              flush=True)
        state.clear()
        state.update(latest)
        return True
    except Exception as exc:
        print("ESTABLISHED COIN STALE PAPER RECONCILIATION DEFERRED:",
              type(exc).__name__, flush=True)
        return False


def scan_once():
    status = live_readiness()
    if status.get("enabled") and not status.get("ready"):
        print("ESTABLISHED COIN LIVE MODE BLOCKED:", status.get("reason", "preflight_failed"), flush=True)
        return {"position_open": False, "live_blocked": True}

    state = _load_state()
    position = state.get("position")
    if position and position.get("live") and position.get("mint") not in live_adapter.ESTABLISHED_MINTS and position.get("route_type") not in ("jupiter", "launchlab"):
        print("UNREVIEWED LIVE POSITION DETECTED; manual reconciliation required",
              position.get("symbol"), flush=True)
        return {"position_open": True, "live_blocked": True, "reason": "unreviewed_live_position"}
    if status.get("enabled"):
        actual = get_live_position()
        if actual and (not position or actual.get("mint") != position.get("mint")):
            print("ESTABLISHED COIN LIVE/PAPER STATE MISMATCH; halted", flush=True)
            return {"position_open": True, "live_blocked": True, "reason": "state_mismatch"}
        if position and position.get("live") and not actual:
            print("ESTABLISHED COIN LIVE POSITION MISSING; halted for reconciliation", flush=True)
            return {"position_open": True, "live_blocked": True, "reason": "live_position_missing"}

    if position and status.get("enabled") and _clear_verified_stale_paper_position(state, position):
        position = None

    if position:
        try:
            quote = _position_quote(position)
            value = int(quote.get("outAmount", "0"))
            if value <= 0 or not quote.get("routePlan"):
                return {"position_open": True, "exit": False, "reason": "sell_quote_unavailable"}
            # Convert the current sell quote to USD/token so entry and exit
            # chart samples use the same unit even when SOL/USD moves.
            sol_usd_quote = _quote(SOL_MINT, USDC_MINT, LAMPORTS_PER_SOL)
            sol_usd_units = int(sol_usd_quote.get("outAmount", "0"))
            if sol_usd_units <= 0 or not sol_usd_quote.get("routePlan"):
                return {"position_open": True, "exit": False, "reason": "sol_usd_quote_unavailable"}
            token_price_usd = (value / LAMPORTS_PER_SOL) * (sol_usd_units / USDC_UNITS) / max(1, int(position["token_amount_raw"]))
            stop = int(position["entry_lamports"] * STOP_LOSS_MULTIPLE)
            emergency_exit = value <= stop
            if emergency_exit:
                signals = {"1m": {"signal": "HOLD", "reason": "emergency_stop"},
                           "5m": {"signal": "HOLD", "reason": "emergency_stop"}}
                profit_gate = {"eligible": False, "reason": "emergency_stop_overrides_profit_gate"}
                exit_reason = "emergency_stop_loss_15_percent"
            else:
                signals = _candle_bundle(position["mint"], position.get("pool_address"))
                position["pool_address"] = signals["pool_address"]
                state.setdefault("candle_signals", {})[position["mint"]] = signals
                _save_state(state)
                profit_gate = _net_profit_gate(position, value, bool(position.get("live")))
                votes = _signal_votes(signals)
                original_chart_exit = (signals["1m"]["signal"] == "SELL"
                                       and signals["5m"]["signal"] == "SELL")
                additive_flow_exit = votes["SELL"] >= 2
                exit_reason = (("1m_5m_bearish_reversal_net_profit"
                                if original_chart_exit else "multi_signal_sell_net_profit")
                               if (original_chart_exit or additive_flow_exit)
                               and profit_gate["eligible"] else None)
            if _signal_votes(signals)["SELL"] >= 1:
                print("ESTABLISHED COIN CANDLE EXIT CHECK:", signals, flush=True)
                print("FEE-AWARE PROFIT CHECK:", profit_gate, flush=True)
            if exit_reason:
                gross_pnl = value - int(position["entry_lamports"])
                accounting_status = "estimated_paper_fees"
                if position.get("live"):
                    result = live_sell(position["mint"], "established-sell:" + position["mint"] + ":" + str(position.get("opened_at", 0)))
                    execution = live_adapter._state(allow_pending=True)
                    realized = next((item for item in reversed(execution.get("realized_trades", []))
                                     if item.get("sell_signature") == result["signature"]), None)
                    if not isinstance(realized, dict) or realized.get("accounting_status") != "confirmed":
                        raise EstablishedStrategyError("Confirmed sell lacks realized net cashflow accounting")
                    pnl = int(realized["net_profit_lamports"])
                    accounting_status = "confirmed_onchain_net_cashflow"
                    print("ESTABLISHED COIN LIVE SELL CONFIRMED:", position["symbol"],
                          "signature=", result["signature"], "net_pnl_lamports=", pnl, flush=True)
                else:
                    pnl = int(profit_gate.get("projected_net_profit_lamports", gross_pnl))
                state["history"].append({
                    "symbol": position["symbol"], "mint": position["mint"],
                    "entry_lamports": int(position["entry_lamports"]),
                    "exit_lamports": value, "gross_pnl_lamports": gross_pnl,
                    "pnl_lamports": pnl, "accounting_status": accounting_status,
                    "exit_reason": exit_reason,
                    "mode": "live" if position.get("live") else "paper",
                    "closed_at": int(time.time()),
                })
                state["history"] = state["history"][-500:]
                state["position"] = None
                _save_state(state)
                return {"position_open": False, "exit": True,
                        "reason": exit_reason, "pnl_lamports": pnl}
            print("ESTABLISHED COIN POSITION:", position["symbol"],
                  "current_value_lamports=", value, "1m=", signals["1m"]["signal"],
                  "5m=", signals["5m"]["signal"], "emergency_stop_lamports=", stop, flush=True)
            return {"position_open": True, "exit": False, "reason": "holding"}
        except (KeyError, ValueError, TypeError, requests.RequestException, EstablishedStrategyError, candle_signals.CandleDataError) as exc:
            response = getattr(exc, "response", None)
            http_status = getattr(response, "status_code", None)
            retry_after = getattr(response, "headers", {}).get("Retry-After") if response is not None else None
            print("ESTABLISHED COIN POSITION CHECK FAILED; held safely:",
                  type(exc).__name__, "http_status=", http_status,
                  "http_hint=", _safe_http_error_hint(exc),
                  "retry_after=", retry_after, flush=True)
            return {"position_open": True, "exit": False, "reason": "position_check_unavailable"}

    # Broad established-coin discovery; live mints must pass the fresh metrics allowlist.
    try:
        discovered = dynamic_coin_discovery.discover_candidates()
    except (requests.RequestException, ValueError, TypeError) as exc:
        print("ESTABLISHED COIN DISCOVERY UNAVAILABLE:", type(exc).__name__, flush=True)
        discovered = []
    allowlisted_count = _publish_dynamic_live_allowlist(discovered)
    print("DYNAMIC ESTABLISHED LIVE ALLOWLIST REFRESHED:", allowlisted_count, flush=True)
    merged = {item["mint"]: item for item in discovered if item.get("mint")}
    for item in PAPER_COINS:
        merged.setdefault(item["mint"], dict(item))
    candidates = sorted(merged.values(), key=lambda item: (
        float(item.get("volume_1h_usd", 0) or 0),
        float(item.get("liquidity_usd", 0) or 0)), reverse=True)
    if not candidates:
        return {"position_open": False, "entry": False, "reason": "no_established_candidates"}
    ranked = _rank_movement_candidates(candidates, state)
    _save_state(state)
    eligible = [row for row in ranked if row.get("chart_confirmed")
                and row["movement"]["decision"] == "WATCH"]
    if not eligible:
        return {"position_open": False, "entry": False,
                "reason": "no_candidate_passed_movement_and_1m_5m_confirmation"}
    coin = eligible[0]
    start = candidates.index(next(item for item in candidates if item.get("mint") == coin.get("mint")))
    if status.get("enabled") and not live_adapter._is_tradable_mint(coin["mint"]):
        state["cursor"] = (start + 1) % len(candidates)
        _save_state(state)
        print("ESTABLISHED COIN LIVE CANDIDATE SKIPPED: not on fresh metrics allowlist", coin.get("symbol"), flush=True)
        return {"position_open": False, "entry": False, "reason": "live_allowlist_block"}
    try:
            screened = _screen_coin(coin)
            if not screened:
                state["cursor"] = (start + 1) % len(candidates)
                _save_state(state)
                return {"position_open": False, "entry": False, "reason": "route_screen_failed"}
            if not _momentum_confirmed(state, coin["mint"], screened["price_proxy"], coin.get("pair_address")):
                print("ESTABLISHED COIN WAITING FOR 1M/5M CANDLE SIGNAL:", coin["symbol"], flush=True)
                state["cursor"] = (start + 1) % len(candidates)
                _save_state(state)
                return {"position_open": False, "entry": False, "reason": "candle_signal_hold"}
            live_result = None
            if status.get("enabled"):
                live_result = live_buy(coin["mint"], "established-buy:" + coin["mint"] + ":" + str(int(time.time())))
            entry_lamports = (
                int(round(float(live_result["entry_sol"]) * LAMPORTS_PER_SOL))
                if live_result else screened["entry_lamports"]
            )
            token_amount = (
                int(live_result["token_amount_raw"])
                if live_result else screened["token_amount_raw"]
            )
            state["position"] = {
                "symbol": coin["symbol"], "mint": coin["mint"],
                "token_amount_raw": token_amount,
                "entry_lamports": entry_lamports,
                "opened_at": int(time.time()), "live": bool(live_result),
                "pool_address": coin.get("pair_address"),
                "route_type": "jupiter" if live_result else None,
                "entry_signature": live_result.get("signature") if live_result else None,
            }
            state["cursor"] = (start + 1) % len(candidates)
            _save_state(state)
            if live_result:
                print("ESTABLISHED COIN LIVE BUY CONFIRMED:", coin["symbol"],
                      "signature=", live_result["signature"], flush=True)
            else:
                print("ESTABLISHED COIN PAPER ENTRY:", coin["symbol"],
                      "entry_rule=historical_chart_pattern", flush=True)
            return {"position_open": True, "entry": True, "symbol": coin["symbol"]}
    except (KeyError, ValueError, TypeError, requests.RequestException, EstablishedStrategyError, LiveExecutionError, candle_signals.CandleDataError) as exc:
        print("ESTABLISHED COIN CANDIDATE SKIPPED:", coin.get("symbol", coin.get("mint")),
              "reason=", type(exc).__name__, str(exc)[:120], flush=True)
        state["cursor"] = (start + 1) % len(candidates)
        _save_state(state)
    return {"position_open": False, "entry": False}


def _run():
    interval = max(5, min(int(os.environ.get(
        "ESTABLISHED_COIN_SCAN_INTERVAL_SECONDS", SCAN_INTERVAL_SECONDS
    )), 300))
    while not _STOP.is_set():
        started = time.monotonic()
        try:
            scan_once()
        except Exception as exc:
            print("ESTABLISHED COIN SCAN ERROR:", type(exc).__name__, str(exc)[:180], flush=True)
        _STOP.wait(max(1, interval - (time.monotonic() - started)))


def start_monitor():
    global _STARTED
    if _STARTED:
        return None
    status = live_readiness()
    print("ESTABLISHED COIN EXECUTION READINESS:",
          "mode=", status.get("mode"),
          "enabled=", bool(status.get("enabled")),
          "ready=", bool(status.get("ready")),
          "max_trade_usd=", status.get("max_trade_usd"),
          "daily_spend_cap_sol=", status.get("daily_spend_cap_sol"),
          "fee_reserve_sol=", status.get("fee_reserve_sol"),
          "reason=", status.get("reason", "none"), flush=True)
    _STARTED = True
    thread = threading.Thread(target=_run, name="established-coin-monitor", daemon=True)
    thread.start()
    return thread


def stop_monitor():
    _STOP.set()