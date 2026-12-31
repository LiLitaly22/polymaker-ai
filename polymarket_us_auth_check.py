"""Read-only Polymarket US production credential preflight.

Run inside Railway with the production variables present:
  python polymarket_us_auth_check.py

This checks Ed25519 signing by calling authenticated balance and positions
endpoints. It never creates, changes, or cancels orders and never prints secrets
or account balances.
"""
from __future__ import annotations

import json
import sys

from polymarket_us import PolymarketUSClient, PolymarketUSError


def _count_items(payload: dict, keys: tuple[str, ...]) -> int | None:
    for key in keys:
        value = payload.get(key)
        if isinstance(value, list):
            return len(value)
    return None


def run_check(client: PolymarketUSClient) -> dict:
    balances = client.get_account_balances()
    positions = client.get_portfolio_positions()
    if not isinstance(balances, dict) or not isinstance(positions, dict):
        raise PolymarketUSError("Authenticated account response was malformed")
    return {
        "authenticated": True,
        "balance_endpoint": "passed",
        "positions_endpoint": "passed",
        "balance_fields_present": sorted(str(k) for k in balances.keys()),
        "positions_count": _count_items(positions, ("positions", "data", "items")),
        "orders_submitted": 0,
        "account_values_printed": False,
    }


def main() -> int:
    try:
        result = run_check(PolymarketUSClient())
    except PolymarketUSError as exc:
        # PolymarketUSClient deliberately sanitizes request errors. Never print
        # environment values, request headers, or the signing key.
        print(json.dumps({
            "authenticated": False,
            "error": str(exc),
            "orders_submitted": 0,
        }, indent=2))
        return 1
    print(json.dumps(result, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
