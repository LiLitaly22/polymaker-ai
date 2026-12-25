
import json
import time
import urllib.request
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

POLL_SECONDS = 15
MAX_PAIR_COST = 0.965
RUNNING = True


def get_json(url):
    req = urllib.request.Request(
        url,
        headers={"User-Agent": "PolyMakerAI/1.0"}
    )
    with urllib.request.urlopen(req, timeout=15) as response:
        return json.loads(response.read())


def parse_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return []
    return []


def best_ask(token_id):
    data = get_json(
        f"{CLOB}/book?token_id={token_id}"
    )
    asks = data.get("asks", [])

    if not asks:
        return None

    valid = [
        (float(x["price"]), float(x["size"]))
        for x in asks
        if float(x.get("size", 0)) > 0
    ]

    return min(valid) if valid else None


def scan_markets():
    markets = get_json(
        f"{GAMMA}/markets?active=true&closed=false&limit=500"
    )

    opportunities = []

    for market in markets:
        question = market.get("question", "")
        slug = market.get("slug", "")
        description = (question + " " + slug).lower()

        
        if not any(x in description for x in ["bitcoin", "btc"]):
            continue

        if not any(x in description for x in [
            "5m", "15m",
            "5-minute", "15-minute",
            "5 minute", "15 minute",
            "5 min", "15 min"
        ]):
            continue


        outcomes = parse_list(market.get("outcomes"))
        tokens = parse_list(market.get("clobTokenIds"))

        if len(outcomes) != 2 or len(tokens) != 2:
            continue

        try:
            yes_index = next(
                i for i, x in enumerate(outcomes)
                if x.lower() == "yes"
            )
            no_index = next(
                i for i, x in enumerate(outcomes)
                if x.lower() == "no"
            )

            yes = best_ask(tokens[yes_index])
            no = best_ask(tokens[no_index])

            if yes is None or no is None:
                continue

            pair_cost = yes[0] + no[0]
            edge = 1.0 - pair_cost

            if pair_cost <= MAX_PAIR_COST:
                opportunities.append({
                    "question": question,
                    "yes": yes[0],
                    "no": no[0],
                    "cost": pair_cost,
                    "edge": edge
                })

        except Exception as error:
            print("Market skipped:", error)

    return opportunities


def main():
    print("=" * 45)
    print("        POLYMAKER AI")
    print("        PAPER SCANNER")
    print("=" * 45)
    print("LIVE DATA | NO REAL ORDERS")
    print("Maximum pair cost:", MAX_PAIR_COST)

    while RUNNING:
        try:
            print("\nScanning:", datetime.now(
                timezone.utc
            ).strftime("%H:%M:%S UTC"))

            results = scan_markets()

            if not results:
                print("No qualifying opportunities found.")

            for item in results:
                print("\nOPPORTUNITY FOUND")
                print(item["question"])
                print("YES:", item["yes"])
                print("NO:", item["no"])
                print("PAIR COST:", round(item["cost"], 4))
                print("GROSS EDGE:", round(item["edge"], 4))

            print("\nScan complete.")

        except Exception as error:
            print("Scanner error:", error)

        time.sleep(POLL_SECONDS)


if __name__ == "__main__":
    main()
