"""One-time read-only market discovery. This script never paper-trades or submits orders."""
import json
from datetime import datetime, timezone

from Bot import scan_markets


def main():
    print("POLYMAKER AI - READ-ONLY MARKET SCAN")
    print(datetime.now(timezone.utc).isoformat())
    results = scan_markets()
    print(json.dumps(results, indent=2))
    print("READ-ONLY SCAN FINISHED; NO PAPER OR LIVE ORDERS SUBMITTED")


if __name__ == "__main__":
    main()
