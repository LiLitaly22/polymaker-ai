"""One-time, read-only Polymarket US BTC market scan."""
import json
from datetime import datetime, timezone

from polymarket_us_scanner import fetch_btc_market_snapshots


def main():
    print("POLYMAKER AI - POLYMARKET US LIVE MARKET SNAPSHOT")
    print(datetime.now(timezone.utc).isoformat())
    snapshots = fetch_btc_market_snapshots()
    print(json.dumps({
        "source": "Polymarket US public gateway",
        "mode": "READ_ONLY",
        "market_count": len(snapshots),
        "markets": snapshots,
        "paper_orders_created": 0,
        "live_orders_created": 0,
    }, indent=2))
    print("SCAN FINISHED - no orders or paper fills were created")


if __name__ == "__main__":
    main()
