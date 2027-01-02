import json
import math
import os
import urllib.error
import urllib.request
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"
STATE_PATH = os.environ.get("POLYMAKER_STATE_PATH", "paper_state.json")
STARTING_CASH = 1000.0
MAX_PAIR_COST = 1.0
MIN_GROSS_EDGE = 0.01
MAX_TRADE_BUDGET = min(100.0, max(0.01, float(os.environ.get("POLYMAKER_PAPER_TRADE_USD", "100.0"))))
MAX_TOTAL_EXPOSURE = min(100.0, max(0.01, float(os.environ.get("POLYMAKER_MAX_EXPOSURE_USD", "100.0"))))
EARLY_EXIT_ENABLED = os.environ.get("POLYMAKER_PAPER_EARLY_EXIT_ENABLED", "false").strip().lower() == "true"


def load_state():
    # On first boot with a newly mounted Railway volume, seed it from the
    # repository's last committed paper state. Never overwrite an existing
    # volume state; it is the durable source of truth after migration.
    if not os.path.exists(STATE_PATH):
        legacy_path = os.environ.get("POLYMAKER_LEGACY_STATE_PATH", "")
        if legacy_path and os.path.isfile(legacy_path):
            os.makedirs(os.path.dirname(os.path.abspath(STATE_PATH)), exist_ok=True)
            with open(legacy_path, "r", encoding="utf-8") as source:
                legacy_state = json.load(source)
            if not isinstance(legacy_state, dict):
                raise ValueError("Legacy paper account state must be a JSON object")
            temporary_path = STATE_PATH + ".migration.tmp"
            with open(temporary_path, "w", encoding="utf-8") as destination:
                json.dump(legacy_state, destination, indent=2, sort_keys=True, allow_nan=False)
            os.replace(temporary_path, STATE_PATH)
            print("PAPER STATE MIGRATED TO PERSISTENT VOLUME:", STATE_PATH)
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        if not isinstance(state, dict):
            raise ValueError("Paper account state must be a JSON object")

        state.setdefault("cash", STARTING_CASH)
        state.setdefault("positions", {})
        state.setdefault("trades", [])
        state.setdefault("seen_markets", [])
        state.setdefault("settled_positions", [])

        if isinstance(state["cash"], bool):
            raise ValueError("Paper account cash must be a finite nonnegative number")
        try:
            cash = float(state["cash"])
        except (TypeError, ValueError):
            raise ValueError("Paper account cash must be a finite nonnegative number")
        if not math.isfinite(cash) or cash < 0:
            raise ValueError("Paper account cash must be a finite nonnegative number")
        if not isinstance(state["positions"], dict):
            raise ValueError("Paper account positions must be an object")
        if not all(isinstance(market_id, str) and market_id and market_id == market_id.strip()
                   for market_id in state["positions"]):
            raise ValueError("Paper account positions must use trimmed, nonempty market IDs")
        if not isinstance(state["trades"], list):
            raise ValueError("Paper account trades must be a list")
        if not all(isinstance(trade, dict) for trade in state["trades"]):
            raise ValueError("Paper account trades must contain objects")
        if not isinstance(state["settled_positions"], list):
            raise ValueError("Paper account settled_positions must be a list")
        if not all(isinstance(position, dict) for position in state["settled_positions"]):
            raise ValueError("Paper account settled_positions must contain objects")
        if not isinstance(state["seen_markets"], list):
            raise ValueError("Paper account seen_markets must be a list")
        if not all(isinstance(market_id, str) and market_id and market_id == market_id.strip()
                   for market_id in state["seen_markets"]):
            raise ValueError("Paper account seen_markets must contain trimmed, nonempty IDs")
        if len(state["seen_markets"]) != len(set(state["seen_markets"])):
            raise ValueError("Paper account seen_markets contains duplicate IDs")
        settled_ids = [
            position.get("market_id") for position in state["settled_positions"]
        ]
        if (any(not isinstance(market_id, str) or not market_id
                or market_id != market_id.strip()
                for market_id in settled_ids)
                or len(set(settled_ids)) != len(settled_ids)
                or not set(settled_ids).issubset(set(state["seen_markets"]))):
            raise ValueError("Paper account settled history has invalid market IDs")
        if not all(isinstance(market_id, str) and market_id for market_id in state["positions"]):
            raise ValueError("Paper account positions must use nonempty market IDs")
        if not all(isinstance(position, dict) for position in state["positions"].values()):
            raise ValueError("Paper account positions must contain objects")
        if not set(state["positions"]).issubset(set(state["seen_markets"])):
            raise ValueError("Paper account open positions must be present in seen_markets")
        if set(state["positions"]).intersection(settled_ids):
            raise ValueError("Paper account market cannot be both open and settled")

        state["cash"] = cash
        return state
    return {
        "cash": STARTING_CASH,
        "positions": {},
        "trades": [],
        "seen_markets": []
    }


def save_state(state):
    temporary_path = STATE_PATH + ".tmp"
    with open(temporary_path, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True, allow_nan=False)
    os.replace(temporary_path, STATE_PATH)


def fetch_market(market_id):
    request = urllib.request.Request(
        f"{GAMMA}/markets/{market_id}",
        headers={"User-Agent": "Mozilla/5.0 PolyMakerAI/1.0",
                 "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())


def parse_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            parsed = json.loads(value)
            return parsed if isinstance(parsed, list) else []
        except (TypeError, ValueError):
            return []
    return []


def settle_resolved_positions(state, market_fetcher=None):
    """Settle only closed binary markets with unambiguous 1/0 final prices."""
    market_fetcher = market_fetcher or fetch_market
    settled = 0

    for market_id, position in list(state["positions"].items()):
        try:
            market = market_fetcher(market_id)
        except Exception as error:
            print("SETTLEMENT CHECK ERROR:", market_id, repr(error))
            continue

        if not isinstance(market, dict) or market.get("closed") is not True:
            continue

        outcomes = parse_list(market.get("outcomes"))
        final_prices = parse_list(market.get("outcomePrices"))
        if len(outcomes) != 2 or len(final_prices) != 2:
            print("SETTLEMENT SKIPPED - unexpected outcome data:", market_id)
            continue

        if any(isinstance(value, bool) for value in final_prices):
            print("SETTLEMENT SKIPPED - boolean outcome price:", market_id)
            continue
        try:
            prices = [float(value) for value in final_prices]
        except (TypeError, ValueError):
            continue

        if (not all(math.isfinite(value) for value in prices)
                or any(value < 0 or value > 1 for value in prices)
                or sorted(prices) != [0.0, 1.0]):
            print("SETTLEMENT SKIPPED - outcome not final:", market_id, prices)
            continue

        labels = [str(value) for value in outcomes]
        expected_labels = [
            str(position.get("outcome_1", "")),
            str(position.get("outcome_2", ""))
        ]
        if (not all(expected_labels) or len(set(labels)) != 2
                or set(labels) != set(expected_labels)):
            print("SETTLEMENT SKIPPED - outcome labels do not match:", market_id)
            continue
        # Gamma prices are aligned to its outcomes array; normalize to the
        # outcome order stored with the paper position before recording them.
        price_by_label = dict(zip(labels, prices))
        prices = [price_by_label[label] for label in expected_labels]

        if any(isinstance(position.get(key), bool) for key in ("shares_each", "cost")):
            print("SETTLEMENT SKIPPED - boolean position accounting:", market_id)
            continue
        try:
            shares = float(position["shares_each"])
            cost = float(position["cost"])
            cash = float(state["cash"])
        except (KeyError, TypeError, ValueError):
            print("SETTLEMENT SKIPPED - invalid position accounting:", market_id)
            continue
        if (not all(math.isfinite(value) and value >= 0 for value in (shares, cost, cash))
                or shares <= 0 or cost <= 0):
            print("SETTLEMENT SKIPPED - invalid position accounting:", market_id)
            continue

        payout = round(sum(shares * price for price in prices), 8)
        profit = round(payout - cost, 8)
        updated_cash = cash + payout
        if not all(math.isfinite(value) for value in (payout, profit, updated_cash)):
            print("SETTLEMENT SKIPPED - accounting overflow:", market_id)
            continue

        position["status"] = "paper_settled"
        position["settled_at"] = datetime.now(timezone.utc).isoformat()
        position["final_outcome_prices"] = prices
        position["payout"] = payout
        position["realized_pnl"] = profit
        position["resolution_source"] = market.get("resolutionSource")
        for trade in state["trades"]:
            if trade.get("market_id") == market_id:
                trade.update(position)
        state["cash"] = round(updated_cash, 8)
        state.setdefault("settled_positions", []).append(position)
        del state["positions"][market_id]
        settled += 1

    return settled



def paper_performance_summary(state):
    """Summarize realized paper P&L without counting open positions as profit."""
    if not isinstance(state, dict):
        raise ValueError("Paper account state must be an object")
    cash_value = state.get("cash")
    if isinstance(cash_value, bool):
        raise ValueError("Paper account cash must be a finite nonnegative number")
    try:
        cash = float(cash_value)
    except (TypeError, ValueError):
        raise ValueError("Paper account cash must be a finite nonnegative number")
    if not math.isfinite(cash) or cash < 0:
        raise ValueError("Paper account cash must be a finite nonnegative number")
    positions = state.get("positions", {})
    if not isinstance(positions, dict):
        raise ValueError("Paper open positions must be an object")
    settled = state.get("settled_positions", [])
    if not isinstance(settled, list):
        raise ValueError("Paper settlement history must be a list")
    realized_values = []
    for position in settled:
        if not isinstance(position, dict) or isinstance(position.get("realized_pnl"), bool):
            raise ValueError("Paper settlement history contains invalid realized P&L")
        try:
            value = float(position["realized_pnl"])
        except (KeyError, TypeError, ValueError):
            raise ValueError("Paper settlement history contains invalid realized P&L")
        if not math.isfinite(value):
            raise ValueError("Paper settlement history contains invalid realized P&L")
        realized_values.append(value)

    realized_pnl = round(sum(realized_values), 8)
    if not math.isfinite(realized_pnl):
        raise ValueError("Paper realized P&L total is not finite")
    wins = sum(value > 0 for value in realized_values)
    losses = sum(value < 0 for value in realized_values)
    breakeven = len(realized_values) - wins - losses
    win_rate = round((wins / len(realized_values)) * 100, 2) if realized_values else 0.0
    return {
        "realized_pnl": realized_pnl,
        "settled_trades": len(realized_values),
        "winning_trades": wins,
        "losing_trades": losses,
        "breakeven_trades": breakeven,
        "win_rate_percent": win_rate,
        "open_positions": len(positions),
        "cash": round(cash, 8),
    }


def fetch_order_book(token_id):
    request = urllib.request.Request(
        f"https://clob.polymarket.com/book?token_id={token_id}",
        headers={"User-Agent": "Mozilla/5.0 PolyMakerAI/1.0",
                 "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=20) as response:
            return json.loads(response.read())
    except urllib.error.HTTPError as error:
        # A 404 means this token currently has no CLOB book. Treat it as
        # unavailable liquidity; never invent a bid or close the position.
        if error.code == 404:
            return {"bids": [], "asks": []}
        raise


def best_bid(book):
    """Return the highest valid bid price and displayed size."""
    if not isinstance(book, dict) or not isinstance(book.get("bids"), list):
        return None
    valid = []
    for level in book["bids"]:
        if not isinstance(level, dict):
            continue
        if isinstance(level.get("price"), bool) or isinstance(level.get("size"), bool):
            continue
        try:
            price = float(level["price"])
            size = float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if math.isfinite(price) and math.isfinite(size) and 0 < price <= 1 and size > 0:
            valid.append((price, size))
    return max(valid, key=lambda item: item[0]) if valid else None


def exit_profitable_positions(state, book_fetcher=None):
    """Paper-sell both legs only when full displayed liquidity supports a gross-profit exit."""
    book_fetcher = book_fetcher or fetch_order_book
    exited = 0
    for market_id, position in list(state["positions"].items()):
        token_1 = position.get("token_id_1")
        token_2 = position.get("token_id_2")
        if not isinstance(token_1, str) or not token_1 or not isinstance(token_2, str) or not token_2:
            continue
        try:
            bid_1 = best_bid(book_fetcher(token_1))
            bid_2 = best_bid(book_fetcher(token_2))
        except Exception as error:
            print("PAPER EXIT CHECK ERROR:", market_id, repr(error))
            continue
        if bid_1 is None or bid_2 is None:
            continue
        try:
            shares = float(position["shares_each"])
            cost = float(position["cost"])
            cash = float(state["cash"])
        except (KeyError, TypeError, ValueError):
            continue
        if (not all(math.isfinite(v) for v in (shares, cost, cash))
                or shares <= 0 or cost <= 0 or cash < 0
                or bid_1[1] < shares or bid_2[1] < shares):
            continue
        proceeds = round(shares * (bid_1[0] + bid_2[0]), 8)
        profit = round(proceeds - cost, 8)
        # Require at least the same 1% gross edge on exit; fees are not modeled.
        if profit < round(shares * MIN_GROSS_EDGE, 8):
            continue
        new_cash = cash + proceeds
        if not math.isfinite(new_cash):
            continue
        sold = dict(position)
        sold.update({
            "status": "paper_sold",
            "sold_at": datetime.now(timezone.utc).isoformat(),
            "exit_price_1": bid_1[0],
            "exit_price_2": bid_2[0],
            "exit_proceeds": proceeds,
            "realized_pnl": profit,
            "exit_reason": "both_leg_gross_profit_target"
        })
        for trade in state["trades"]:
            if trade.get("market_id") == market_id:
                trade.update(sold)
        state["cash"] = round(new_cash, 8)
        state.setdefault("settled_positions", []).append(sold)
        del state["positions"][market_id]
        exited += 1
    return exited

def process_opportunities(opportunities, market_fetcher=None):
    state = load_state()
    settled = settle_resolved_positions(state, market_fetcher=market_fetcher)
    exited = exit_profitable_positions(state) if EARLY_EXIT_ENABLED else 0
    seen = set(state["seen_markets"])
    opened = 0
    # December 25 baseline caps the combined cost of all open paired positions
    # at $100; never let multiple qualifying markets exceed that exposure.
    open_exposure = sum(
        float(position.get("cost", 0) or 0)
        for position in state["positions"].values()
        if isinstance(position, dict)
    )

    for item in opportunities:
        if not isinstance(item, dict):
            print("PAPER TRADE SKIPPED - malformed opportunity:", repr(item))
            continue
        market_id = str(item.get("market_id") or "").strip()
        if not market_id or market_id in seen:
            continue

        raw_values = (
            item.get("price_1"), item.get("price_2"),
            item.get("size_1", 0), item.get("size_2", 0)
        )
        if any(isinstance(value, bool) for value in raw_values):
            print("PAPER TRADE SKIPPED - boolean market value:", market_id)
            continue

        try:
            p1 = float(item["price_1"])
            p2 = float(item["price_2"])
            s1 = float(item.get("size_1", 0))
            s2 = float(item.get("size_2", 0))
            cash = float(state["cash"])
        except (KeyError, TypeError, ValueError):
            print("PAPER TRADE SKIPPED - invalid market values:", market_id)
            continue

        values = (p1, p2, s1, s2, cash)
        if (not all(math.isfinite(value) for value in values)
                or not (0 < p1 <= 1 and 0 < p2 <= 1)
                or s1 <= 0 or s2 <= 0 or cash < 0):
            print("PAPER TRADE SKIPPED - invalid market values:", market_id)
            continue

        pair_cost = p1 + p2
        if (pair_cost <= 0 or pair_cost > MAX_PAIR_COST
                or (1.0 - pair_cost) < MIN_GROSS_EDGE):
            continue

        available_exposure = max(0.0, MAX_TOTAL_EXPOSURE - open_exposure)
        if available_exposure <= 1e-9:
            continue
        shares = min(
            s1, s2, MAX_TRADE_BUDGET / pair_cost,
            available_exposure / pair_cost, cash / pair_cost
        )
        if not math.isfinite(shares) or shares <= 0:
            continue

        cost = shares * pair_cost
        if not math.isfinite(cost) or cost <= 0 or cost > cash + 1e-9:
            print("PAPER TRADE SKIPPED - invalid computed cost:", market_id)
            continue
        remaining_cash = cash - cost
        if not math.isfinite(remaining_cash) or remaining_cash < -1e-9:
            print("PAPER TRADE SKIPPED - invalid remaining cash:", market_id)
            continue

        trade = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "market_id": market_id,
            "question": item.get("question", ""),
            "token_id_1": item.get("token_id_1"),
            "token_id_2": item.get("token_id_2"),
            "outcome_1": item.get("outcome_1"),
            "outcome_2": item.get("outcome_2"),
            "shares_each": shares,
            "price_1": p1,
            "price_2": p2,
            "cost": cost,
            "max_gross_payout": shares,
            "max_gross_profit_if_both_legs_fill": shares - cost,
            "status": "paper_open"
        }
        state["cash"] = round(max(0.0, remaining_cash), 8)
        state["positions"][market_id] = trade
        open_exposure += cost
        state["trades"].append(trade)
        state["seen_markets"].append(market_id)
        seen.add(market_id)
        opened += 1

    save_state(state)
    print("PAPER ACCOUNT CASH:", round(float(state["cash"]), 2))
    print("OPEN PAPER POSITIONS:", len(state["positions"]))
    print("SETTLED PAPER POSITIONS:", len(state.get("settled_positions", [])))
    print("POSITIONS SETTLED THIS RUN:", settled)
    print("PROFITABLE PAPER EXITS THIS RUN:", exited)
    print("PAPER TRADES RECORDED:", len(state["trades"]))
    print("NEW PAPER PAIRS OPENED:", opened)
    performance = paper_performance_summary(state)
    print("REALIZED PAPER P&L USD:", performance["realized_pnl"])
    print("SETTLED PAPER TRADES:", performance["settled_trades"])
    print("WINNING PAPER TRADES:", performance["winning_trades"])
    print("LOSING PAPER TRADES:", performance["losing_trades"])
    print("BREAKEVEN PAPER TRADES:", performance["breakeven_trades"])
    print("PAPER WIN RATE PERCENT:", performance["win_rate_percent"])
    print("OPEN PAPER POSITIONS:", performance["open_positions"])
    print("NOTE: Simulated top-of-book fills are estimates, not confirmed executions.")
    return state


if __name__ == "__main__":
    print("Run through Scan_once.py so live scan results are supplied.")
