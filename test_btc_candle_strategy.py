import unittest
from unittest.mock import Mock

from btc_candle_strategy import StrategyDataError, build_btc_signals, evaluate_btc_strategy, fetch_btc_candles


def trend_candles(direction, count=40, interval=60):
    increments = [1.0, -0.5, 1.0, -0.5, -0.5] * 7 + [1.0, -0.5, 1.0, -0.5]
    if direction == "short":
        increments = [-value for value in increments]
    close = 100.0 if direction == "long" else 120.0
    rows = []
    for index in range(count):
        if index:
            close += increments[index - 1]
        rows.append({
            "timestamp": 1_900_000_000.0 + index * interval,
            "open": close - 0.1 if direction == "long" else close + 0.1,
            "high": close + 0.2, "low": close - 0.2,
            "close": close, "volume": 10.0,
        })
    return rows


def neutral_candles(count=40, interval=60):
    return [{
        "timestamp": 1_900_000_000.0 + index * interval,
        "open": 100.0, "high": 100.2, "low": 99.8,
        "close": 100.0, "volume": 10.0,
    } for index in range(count)]


class BTCCandleStrategyTests(unittest.TestCase):
    def test_only_completed_candles_are_returned_and_sorted(self):
        now = 1_900_000_000.0 + 60 * 50
        rows = [[now, 99, 101, 100, 100.5, 10]]
        rows += [[now - 60 * i, 99, 101, 100, 100.5, 10] for i in range(1, 41)]
        response = Mock()
        response.json.return_value = rows
        response.raise_for_status.return_value = None
        session = Mock()
        session.get.return_value = response
        candles = fetch_btc_candles("1m", now=now, session=session)
        self.assertEqual(candles, sorted(candles, key=lambda item: item["timestamp"]))
        self.assertNotEqual(candles[-1]["timestamp"], now)

    def test_rejects_insufficient_history(self):
        response = Mock()
        response.json.return_value = [[1_900_000_000 - 60 * i, 99, 101, 100, 100.5, 10] for i in range(5)]
        response.raise_for_status.return_value = None
        with self.assertRaises(StrategyDataError):
            fetch_btc_candles("1m", now=1_900_000_000, session=Mock(get=Mock(return_value=response)))

    def test_either_timeframe_can_trigger_buy(self):
        result_1m = evaluate_btc_strategy(trend_candles("long"), trend_candles("short", interval=300))
        result_5m = evaluate_btc_strategy(neutral_candles(), trend_candles("long", interval=300))
        self.assertEqual(result_1m["action"], "BUY")
        self.assertEqual(result_1m["trigger_timeframes"], ["1m"])
        self.assertEqual(result_5m["action"], "BUY")
        self.assertEqual(result_5m["trigger_timeframes"], ["5m"])

    def test_either_timeframe_opposing_signal_triggers_sell(self):
        result_1m = evaluate_btc_strategy(
            trend_candles("short"), trend_candles("long", interval=300), held_direction="long")
        result_5m = evaluate_btc_strategy(
            trend_candles("long"), trend_candles("short", interval=300), held_direction="long")
        self.assertEqual(result_1m["action"], "SELL")
        self.assertEqual(result_1m["trigger_timeframes"], ["1m"])
        self.assertEqual(result_5m["action"], "SELL")
        self.assertEqual(result_5m["trigger_timeframes"], ["5m"])

    def test_1m_entry_signal_wins_when_5m_disagrees(self):
        result = evaluate_btc_strategy(
            trend_candles("long"), trend_candles("short", interval=300))
        self.assertEqual(result["action"], "BUY")
        self.assertEqual(result["direction"], "long")
        self.assertEqual(result["trigger_timeframes"], ["1m"])

    def test_same_direction_signal_does_not_add_to_existing_position(self):
        result = evaluate_btc_strategy(
            trend_candles("long"), neutral_candles(interval=300),
            held_direction="long")
        self.assertEqual(result["action"], "HOLD")
        self.assertEqual(result["direction"], "long")
        self.assertIn("no pyramiding", result["reason"])

    def test_market_side_mapping_is_explicit_and_signal_is_capped(self):
        snapshots = [{
            "slug": "btc-window", "state": "MARKET_STATE_OPEN",
            "market_sides": [
                {"identifier": "long-id", "long": True},
                {"identifier": "short-id", "long": False},
            ],
        }]
        fetcher = lambda interval: trend_candles("short", interval=60 if interval == "1m" else 300)
        signals = build_btc_signals(snapshots, candle_fetcher=fetcher)
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["action"], "BUY")
        self.assertEqual(signals[0]["direction"], "short")
        self.assertEqual(signals[0]["side_identifier"], "short-id")
        self.assertEqual(signals[0]["amount_usd"], 3.0)

    def test_market_slug_keyed_positions_prevent_duplicate_buy_and_trigger_exit(self):
        snapshots = [{
            "slug": "btc-window", "state": "MARKET_STATE_OPEN",
            "market_sides": [
                {"identifier": "long-id", "long": True},
                {"identifier": "short-id", "long": False},
            ],
        }]
        same_direction = lambda interval: trend_candles(
            "long", interval=60 if interval == "1m" else 300)
        positions = {"positions": {
            "btc-window": {"netPositionDecimal": "2.5"}
        }, "eof": True}
        signals = build_btc_signals(
            snapshots, positions=positions, candle_fetcher=same_direction)
        self.assertEqual(signals, [])

        opposing = lambda interval: trend_candles(
            "short", interval=60 if interval == "1m" else 300)
        signals = build_btc_signals(
            snapshots, positions=positions, candle_fetcher=opposing)
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["action"], "SELL")
        self.assertEqual(signals[0]["direction"], "long")

    def test_negative_market_slug_keyed_position_is_short(self):
        snapshots = [{
            "slug": "btc-window", "state": "MARKET_STATE_OPEN",
            "market_sides": [
                {"identifier": "long-id", "long": True},
                {"identifier": "short-id", "long": False},
            ],
        }]
        fetcher = lambda interval: trend_candles(
            "short", interval=60 if interval == "1m" else 300)
        positions = {"positions": {
            "btc-window": {"netPositionDecimal": "-1.25"}
        }, "eof": True}
        signals = build_btc_signals(
            snapshots, positions=positions, candle_fetcher=fetcher)
        self.assertEqual(signals, [])

    def test_open_position_gets_sell_signal_when_either_timeframe_flips(self):
        snapshots = [{
            "slug": "btc-window", "state": "MARKET_STATE_OPEN",
            "market_sides": [
                {"identifier": "long-id", "long": True},
                {"identifier": "short-id", "long": False},
            ],
        }]
        fetcher = lambda interval: trend_candles(
            "short" if interval == "1m" else "long",
            interval=60 if interval == "1m" else 300)
        positions = {"positions": {"btc-window": {"netPositionDecimal": "2.5"}}, "eof": True}
        signals = build_btc_signals(snapshots, positions=positions, candle_fetcher=fetcher)
        self.assertEqual(len(signals), 1)
        self.assertEqual(signals[0]["action"], "SELL")
        self.assertEqual(signals[0]["direction"], "long")
        self.assertNotIn("amount_usd", signals[0])


    def test_incomplete_positions_snapshot_fails_closed(self):
        snapshots = [{
            "slug": "btc-window", "state": "MARKET_STATE_OPEN",
            "market_sides": [
                {"identifier": "long-id", "long": True},
                {"identifier": "short-id", "long": False},
            ],
        }]
        fetcher = lambda interval: trend_candles(
            "long", interval=60 if interval == "1m" else 300)
        with self.assertRaises(StrategyDataError):
            build_btc_signals(
                snapshots, positions={"positions": {}, "eof": False},
                candle_fetcher=fetcher)

    def test_position_without_exact_decimal_quantity_fails_closed(self):
        snapshots = [{
            "slug": "btc-window", "state": "MARKET_STATE_OPEN",
            "market_sides": [
                {"identifier": "long-id", "long": True},
                {"identifier": "short-id", "long": False},
            ],
        }]
        fetcher = lambda interval: trend_candles(
            "long", interval=60 if interval == "1m" else 300)
        with self.assertRaises(StrategyDataError):
            build_btc_signals(
                snapshots,
                positions={"positions": {"btc-window": {"netPosition": "2"}},
                           "eof": True},
                candle_fetcher=fetcher)

    def test_open_market_without_unambiguous_sides_is_skipped(self):
        snapshots = [{"slug": "bad", "state": "MARKET_STATE_OPEN",
                      "market_sides": [{"identifier": "x", "long": True}]}]
        fetcher = lambda interval: trend_candles("long", interval=60 if interval == "1m" else 300)
        self.assertEqual(build_btc_signals(snapshots, candle_fetcher=fetcher), [])


if __name__ == "__main__":
    unittest.main()
