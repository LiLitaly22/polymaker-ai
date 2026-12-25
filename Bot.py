

import json
import urllib.request
from datetime import datetime, timezone

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

MAX_PAIR_COST = 0.965
MAX_EVENT_PAGES = 20


def get_json(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "PolyMakerAI/1.0"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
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


def parse_date(value):
    if not value:
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (ValueError, TypeError, AttributeError):
        return None


def best_ask(token_id):
    book = get_json(f"{CLOB}/book?token_id={token_id}")
    asks = book.get("asks", [])

    valid = [
        (float(level["price"]), float(level["size"]))
        for level in asks
        if float(level.get("size", 0)) > 0
    ]

    return min(valid, key=lambda item: item[0]) if valid else None


def scan_markets():
    now = datetime.now(timezone.utc)
    found_events = 0
    seen_markets = set()
    candidates = []
    opportunities = []

    print("Searching newest active Polymarket events...")

    for page_number in range(MAX_EVENT_PAGES):
        offset = page_number * 100

        url = (
            f"{GAMMA}/events?active=true&closed=false"
            f"&order=volume_24hr&ascending=false&limit=100&offset={offset}"
        )

        try:
            events = get_json(url)
        except Exception as error:
            print("Event page error:", offset, repr(error))
            break

        if not events:
            break

        found_events += len(events)

        for event in events:
            event_title = event.get("title", "")

            for market in event.get("markets", []) or []:
                market_id = str(
                    market.get("id") or market.get("conditionId") or ""
                )

                if market_id and market_id in seen_markets:
                    continue

                if market_id:
                    seen_markets.add(market_id)

                question = market.get("question", "") or event_title
                slug = market.get("slug", "")

                description = (
                    question + " " + slug + " " + event_title
                ).lower()

                if "bitcoin" not in description and "btc" not in description:
                    continue

                if "up or down" not in description:
                    continue

                if market.get("enableOrderBook") is not True:
                    continue

                if market.get("acceptingOrders") is False:
                    continue

                end_date = parse_date(
                    market.get("endDate") or event.get("endDate")
                )

                if end_date and end_date <= now:
                    continue

                outcomes = parse_list(market.get("outcomes"))
                tokens = parse_list(market.get("clobTokenIds"))

                if len(outcomes) != 2 or len(tokens) != 2:
                    print("Unexpected outcomes:", question)
                    continue

                candidates.append((question, outcomes, tokens))

        if len(events) < 100:
            break

    print("Active events checked:", found_events)
    print("Unique markets checked:", len(seen_markets))
    print("Open Bitcoin Up/Down candidates:", len(candidates))

    for question, outcomes, tokens in candidates:
        try:
            first = best_ask(tokens[0])
            second = best_ask(tokens[1])

            if first is None or second is None:
                print("No asks currently posted:", question)
                continue

            pair_cost = first[0] + second[0]
            edge = 1.0 - pair_cost

            print(
                "CHECKED:", question,
                "|", outcomes[0], first[0],
                "|", outcomes[1], second[0],
                "| PAIR COST:", round(pair_cost, 4)
            )

            if pair_cost <= MAX_PAIR_COST:
                opportunities.append({
                    "question": question,
                    "outcome_1": outcomes[0],
                    "price_1": first[0],
                    "outcome_2": outcomes[1],
                    "price_2": second[0],
                    "cost": pair_cost,
                    "gross_edge": edge
                })

        except Exception as error:
            print("Order book unavailable:", question, repr(error))

    print("Qualifying paper opportunities:", len(opportunities))

    return opportunities


def main():
    print("POLYMAKER AI - READ-ONLY PAPER SCANNER")
    print("No real orders will be placed.")

    results = scan_markets()

    print(json.dumps(results, indent=2))
    print("SCAN FINISHED")


if __name__ == "__main__":
    main()



