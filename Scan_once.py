
import json
import urllib.request
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"

def main():
    print("POLYMAKER AI - MARKET DIAGNOSTIC")
    print(datetime.now(timezone.utc).isoformat())

    url = f"{GAMMA}/markets?active=true&closed=false&limit=500"

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "PolyMakerAI/1.0"}
    )

    with urllib.request.urlopen(request, timeout=20) as response:
        markets = json.loads(response.read())

    print("\nTOTAL MARKETS RECEIVED:", len(markets))

    btc_markets = []

    for market in markets:
        question = market.get("question", "")
        slug = market.get("slug", "")
        description = (question + " " + slug).lower()

        if "bitcoin" in description or "btc" in description:
            btc_markets.append(market)

    print("BITCOIN/BTC MARKETS:", len(btc_markets))

    time_words = [
        "5m", "15m",
        "5-minute", "15-minute",
        "5 minute", "15 minute",
        "5 min", "15 min"
    ]

    time_matches = [
        m for m in btc_markets
        if any(word in (
            m.get("question", "") + " " + m.get("slug", "")
        ).lower() for word in time_words)
    ]

    print("BITCOIN MARKETS MATCHING OLD TIME FILTER:", len(time_matches))

    print("\n--- FIRST 30 BITCOIN MARKETS ---")

    for market in btc_markets[:30]:
        print("\nQUESTION:", market.get("question"))
        print("SLUG:", market.get("slug"))
        print("OUTCOMES:", market.get("outcomes"))
        print("TOKEN IDS:", market.get("clobTokenIds"))

    print("\nDIAGNOSTIC FINISHED")

if __name__ == "__main__":
    main()

