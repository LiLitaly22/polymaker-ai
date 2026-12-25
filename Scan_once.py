

import json
import urllib.request
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"

def get_markets(offset):
    url = (
        f"{GAMMA}/markets"
        f"?active=true&closed=false&limit=100&offset={offset}"
    )

    request = urllib.request.Request(
        url,
        headers={"User-Agent": "PolyMakerAI/1.0"}
    )

    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())

def main():
    print("POLYMAKER AI - PAGINATION DIAGNOSTIC")
    print(datetime.now(timezone.utc).isoformat())

    all_btc = []
    total = 0

    for offset in range(0, 2000, 100):
        try:
            markets = get_markets(offset)
            total += len(markets)

            print("PAGE", offset // 100 + 1, "MARKETS:", len(markets))

            for market in markets:
                question = market.get("question", "")
                slug = market.get("slug", "")
                description = (question + " " + slug).lower()

                if "bitcoin" in description or "btc" in description:
                    all_btc.append(market)

            if len(markets) < 100:
                break

        except Exception as error:
            print("PAGE ERROR:", offset, error)
            break

    print("\nTOTAL MARKETS CHECKED:", total)
    print("BITCOIN/BTC MARKETS FOUND:", len(all_btc))

    time_words = [
        "5m", "15m",
        "5-minute", "15-minute",
        "5 minute", "15 minute",
        "5 min", "15 min"
    ]

    matches = [
        m for m in all_btc
        if any(word in (
            m.get("question", "") + " " + m.get("slug", "")
        ).lower() for word in time_words)
    ]

    print("MATCHING OLD TIME FILTER:", len(matches))

    print("\n--- BITCOIN MARKET RESULTS ---")

    for market in all_btc[:50]:
        print("\nQUESTION:", market.get("question"))
        print("SLUG:", market.get("slug"))
        print("OUTCOMES:", market.get("outcomes"))
        print("TOKEN IDS:", market.get("clobTokenIds"))

    print("\nPAGINATION DIAGNOSTIC FINISHED")

if __name__ == "__main__":
    main()


