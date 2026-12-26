


import json
import math
import urllib.request
from datetime import datetime, timezone, timedelta

GAMMA = "https://gamma-api.polymarket.com"
CLOB = "https://clob.polymarket.com"

MAX_PAIR_COST = 1.0
MIN_GROSS_EDGE = 0.01
PAGE_SIZE = 100
MAX_PAGES = 20


def get_json(url):
    request = urllib.request.Request(
        url,
        headers={"User-Agent": "Mozilla/5.0 PolyMakerAI/1.0",
                 "Accept": "application/json"}
    )
    with urllib.request.urlopen(request, timeout=20) as response:
        return json.loads(response.read())


def parse_list(value):
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        try:
            return json.loads(value)
        except Exception:
            return []
    return []


def parse_date(value):
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            parsed = parsed.replace(tzinfo=timezone.utc)
        return parsed
    except Exception:
        return None


def best_ask(token_id):
    book = get_json(
        f"{CLOB}/book?token_id={token_id}"
    )
    if not isinstance(book, dict):
        return None
    asks = book.get("asks", [])

    valid = []
    if not isinstance(asks, list):
        return None

    for level in asks:
        if not isinstance(level, dict):
            continue
        if isinstance(level.get("price"), bool) or isinstance(level.get("size"), bool):
            continue
        try:
            price = float(level["price"])
            size = float(level["size"])
        except (KeyError, TypeError, ValueError):
            continue
        if (math.isfinite(price) and math.isfinite(size)
                and 0 < price <= 1 and size > 0):
            valid.append((price, size))

    return min(valid, key=lambda x: x[0]) if valid else None


def scan_markets():
    now = datetime.now(timezone.utc)
    cutoff = now + timedelta(minutes=20)

    markets_checked = 0
    bitcoin_markets = 0
    upcoming_markets = 0
    tradable_markets = 0
    opportunities = []
    seen = set()

    print("POLYMAKER AI - MARKETS SCANNER")
    print("Using Gamma /markets endpoint")

    for page in range(MAX_PAGES):
        offset = page * PAGE_SIZE

        start_time = now.strftime("%Y-%m-%dT%H:%M:%SZ")
        end_time = cutoff.strftime("%Y-%m-%dT%H:%M:%SZ")

        url = (
        f"{GAMMA}/markets?active=true&closed=false"
        f"&end_date_min={start_time}&end_date_max={end_time}"
        f"&limit=100&offset={offset}"
        )

        try:
            markets = get_json(url)
        except Exception as error:
            print("MARKET PAGE ERROR:", offset, repr(error))
            break

        if not isinstance(markets, list) or not markets:
            break

        markets_checked += len(markets)
        print("PAGE", page + 1, "MARKETS:", len(markets))

        for market in markets:
            if not isinstance(market, dict):
                continue

            market_id = str(
                market.get("id") or market.get("conditionId") or ""
            ).strip()
            if not market_id:
                continue
            if market_id in seen:
                continue
            seen.add(market_id)

            question = market.get("question") or ""
            slug = market.get("slug") or ""
            if not isinstance(question, str) or not isinstance(slug, str):
                continue
            description = (question + " " + slug).lower()

            if "bitcoin" not in description and "btc" not in description:
                continue

            if "up or down" not in description:
                continue

            bitcoin_markets += 1

            end_date = parse_date(market.get("endDate"))

            if not end_date or not (now < end_date <= cutoff):
                continue

            upcoming_markets += 1

            if market.get("enableOrderBook") is not True:
                continue

            if market.get("acceptingOrders") is not True:
                continue

            outcomes = parse_list(market.get("outcomes"))
            tokens = parse_list(market.get("clobTokenIds"))

            if (not isinstance(outcomes, list) or not isinstance(tokens, list)
                    or len(outcomes) != 2 or len(tokens) != 2
                    or not all(isinstance(value, str) and value.strip() for value in outcomes)
                    or not all(isinstance(value, str) and value.strip() for value in tokens)
                    or len(set(outcomes)) != 2 or len(set(tokens)) != 2):
                continue

            tradable_markets += 1

            try:
                first = best_ask(tokens[0])
                second = best_ask(tokens[1])

                if first is None or second is None:
                    print("EMPTY ORDER BOOK:", question)
                    continue

                pair_cost = first[0] + second[0]
                edge = 1.0 - pair_cost

                print(
                    "MARKET:", question,
                    "|", outcomes[0], first[0],
                    "|", outcomes[1], second[0],
                    "| COST:", round(pair_cost, 4)
                )

                if pair_cost <= MAX_PAIR_COST and edge >= MIN_GROSS_EDGE:
                    opportunities.append({
                        "question": question,
                        "outcome_1": outcomes[0],
                        "price_1": first[0],
                        "outcome_2": outcomes[1],
                        "price_2": second[0],
                        "pair_cost": pair_cost,
                        "gross_edge": edge,
                        "market_id": market_id,
                        "token_id_1": tokens[0],
                        "token_id_2": tokens[1],
                        "size_1": first[1],
                        "size_2": second[1],
                        "end_date": end_date.isoformat()
                    })

            except Exception as error:
                print("ORDER BOOK ERROR:", repr(error))

        if len(markets) < PAGE_SIZE:
            break

    print("TOTAL MARKETS SCANNED:", markets_checked)
    print("BITCOIN UP/DOWN MARKETS:", bitcoin_markets)
    print("ENDING WITHIN 20 MINUTES:", upcoming_markets)
    print("ORDER-BOOK ENABLED:", tradable_markets)
    print("PAPER OPPORTUNITIES:", len(opportunities))
    print(json.dumps(opportunities, indent=2))
    print("SCAN FINISHED")

    return opportunities


def main():
    print("READ-ONLY MODE - NO REAL ORDERS")
    scan_markets()


if __name__ == "__main__":
    main()




