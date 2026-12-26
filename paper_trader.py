import json
import os
from datetime import datetime, timezone

STATE_PATH = "paper_state.json"
STARTING_CASH = 1000.0
MAX_PAIR_COST = 0.965
MAX_TRADE_BUDGET = 50.0


def load_state():
    if os.path.exists(STATE_PATH):
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            state = json.load(f)
        state.setdefault("cash", STARTING_CASH)
        state.setdefault("positions", {})
        state.setdefault("trades", [])
        state.setdefault("seen_markets", [])
        return state
    return {
        "cash": STARTING_CASH,
        "positions": {},
        "trades": [],
        "seen_markets": []
    }


def save_state(state):
    with open(STATE_PATH, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, sort_keys=True)


def process_opportunities(opportunities):
    state = load_state()
    seen = set(state["seen_markets"])
    opened = 0

    for item in opportunities:
        market_id = str(item.get("market_id") or "")
        if not market_id or market_id in seen:
            continue

        p1 = float(item["price_1"])
        p2 = float(item["price_2"])
        s1 = float(item.get("size_1", 0))
        s2 = float(item.get("size_2", 0))
        pair_cost = p1 + p2

        if p1 <= 0 or p2 <= 0 or pair_cost <= 0 or pair_cost > MAX_PAIR_COST:
            continue

        # Buy equal share counts so one complete pair pays $1 at resolution.
        shares = min(s1, s2, MAX_TRADE_BUDGET / pair_cost,
                     float(state["cash"]) / pair_cost)
        if shares <= 0:
            continue

        cost = shares * pair_cost
        if cost > float(state["cash"]) + 1e-9:
            continue

        trade = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "market_id": market_id,
            "question": item.get("question", ""),
            "token_id_1": item.get("token_id_1"),
            "token_id_2": item.get("token_id_2"),
            "shares_each": shares,
            "price_1": p1,
            "price_2": p2,
            "cost": cost,
            "max_gross_payout": shares,
            "max_gross_profit_if_both_legs_fill": shares - cost,
            "status": "paper_open"
        }
        state["cash"] = round(float(state["cash"]) - cost, 8)
        state["positions"][market_id] = trade
        state["trades"].append(trade)
        state["seen_markets"].append(market_id)
        seen.add(market_id)
        opened += 1

    save_state(state)
    print("PAPER ACCOUNT CASH:", round(float(state["cash"]), 2))
    print("OPEN PAPER POSITIONS:", len(state["positions"]))
    print("PAPER TRADES RECORDED:", len(state["trades"]))
    print("NEW PAPER PAIRS OPENED:", opened)
    print("NOTE: Simulated top-of-book fills are estimates, not confirmed executions.")
    return state


if __name__ == "__main__":
    print("Run through Scan_once.py so live scan results are supplied.")
