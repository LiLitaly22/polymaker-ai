"""Run two isolated historical-profile paper accounts from one shared market snapshot.

Paper only: this module never imports or calls a live-order adapter.
"""
import json
import os
from pathlib import Path

import Bot
import paper_trader

PROFILES = (
    {"name": "dec25_profile", "state_path": "paper_state_dec25_profile.json", "max_trade_usd": 5.0},
    {"name": "dec30_profile", "state_path": "paper_state_dec30_profile.json", "max_trade_usd": 5.0},
)


def run_profiles(opportunities, state_paths=None):
    """Process identical opportunities against independent ledgers."""
    paths = state_paths or {p["name"]: p["state_path"] for p in PROFILES}
    results = {}
    original_path = paper_trader.STATE_PATH
    original_budget = paper_trader.MAX_TRADE_BUDGET
    try:
        for profile in PROFILES:
            name = profile["name"]
            path = str(paths[name])
            paper_trader.STATE_PATH = path
            paper_trader.MAX_TRADE_BUDGET = float(profile["max_trade_usd"])
            print("\n=== PAPER PROFILE:", name, "===")
            print("LEDGER:", path)
            print("MAX TRADE USD:", paper_trader.MAX_TRADE_BUDGET)
            results[name] = paper_trader.process_opportunities(opportunities)
            summary = paper_trader.paper_performance_summary(results[name])
            print("PROFILE SUMMARY:", json.dumps(summary, sort_keys=True))
            for trade in results[name]["trades"]:
                if float(trade.get("cost", 0)) > profile["max_trade_usd"] + 1e-8:
                    raise RuntimeError(f"{name} exceeded its $5 trade cap")
    finally:
        paper_trader.STATE_PATH = original_path
        paper_trader.MAX_TRADE_BUDGET = original_budget
    return results


def main():
    print("POLYMAKER TWO-PROFILE PAPER RUN")
    print("READ-ONLY MARKET DISCOVERY; PAPER LEDGERS ONLY; NO LIVE ORDERS")
    opportunities = Bot.scan_markets()
    run_profiles(opportunities)


if __name__ == "__main__":
    main()
