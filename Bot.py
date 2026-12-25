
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
    markets = []

    for offset in range(0, 2000, 100):
        page = get_json(
            f"{GAMMA}/markets?active=true&closed=false&limit=100&offset={offset}"
        )
        markets.extend(page)

        if len(page) < 100:
            break

    print("Total markets scanned:", len(markets))

    opportunities = []
    bitcoin_candidates = 0
    valid_binary_markets = 0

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
                    if market.get("enableOrderBook") is not True:
            continue

                if market.get("enableOrderBook") is not True:
            continue

        bitcoin_candidates += 1

        outcomes = parse_list(market.get("outcomes"))
        tokens = parse_list(market.get("clobTokenIds"))

        if len(outcomes) != 2 or len(tokens) != 2:
            print("Skipped invalid binary market:", question)
            continue

        valid_binary_markets += 1

        try:
            first = best_ask(tokens[0])
            second = best_ask(tokens[1])

            if first is None or second is None:
                print("No available asks:", question)
                continue

            pair_cost = first[0] + second[0]
            edge = 1.0 - pair_cost

            print(
                "CHECKED:", question,
                "|", outcomes[0], first[0],
                "|", outcomes[1], second[0],
                "| COST:", round(pair_cost, 4)
            )

            if pair_cost <= MAX_PAIR_COST:
                opportunities.append({
                    "question": question,
                    "outcome_1": outcomes[0],
                    "price_1": first[0],
                    "outcome_2": outcomes[1],
                    "price_2": second[0],
                    "cost": pair_cost,
                    "edge": edge
                })

        except Exception as error:
            print("MARKET:", question)
            print("OUTCOMES:", outcomes)
            print("TOKEN IDS:", [str(t)[:25] for t in tokens])
            print("ACTIVE:", market.get("active"))
            print("CLOSED:", market.get("closed"))
            print("ORDER BOOK ENABLED:", market.get("enableOrderBook"))
            print("ACCEPTING ORDERS:", market.get("acceptingOrders"))
            print("ERROR:", repr(error))

    print("Bitcoin short-term candidates:", bitcoin_candidates)
    print("Valid binary markets:", valid_binary_markets)

    return opportunities



