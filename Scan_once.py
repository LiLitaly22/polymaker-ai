


import json
from datetime import datetime, timezone
from Bot import scan_markets

def main():
    print("POLYMAKER AI - ONE TIME SCAN")
    print(datetime.now(timezone.utc).isoformat())

    results = scan_markets()

    print(json.dumps(results, indent=2))
    print("SCAN FINISHED")

if __name__ == "__main__":
    main()



