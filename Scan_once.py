


import json
from datetime import datetime, timezone
from Bot import scan_markets
from paper_trader import process_opportunities

def main():
    print("POLYMAKER AI - ONE TIME SCAN")
    print(datetime.now(timezone.utc).isoformat())

    results = scan_markets()

    print(json.dumps(results, indent=2))
    process_opportunities(results)
    print("SCAN FINISHED")

if __name__ == "__main__":
    main()



