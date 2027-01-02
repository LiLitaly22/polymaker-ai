import json
import tempfile
import io
from datetime import datetime, timezone, timedelta
from contextlib import redirect_stdout
import unittest
import urllib.error
import math
from pathlib import Path
from unittest.mock import patch

import paper_trader
import Bot


class PaperTraderTests(unittest.TestCase):
    def test_migrates_committed_state_to_empty_persistent_volume_once(self):
        with tempfile.TemporaryDirectory() as directory:
            legacy_path = Path(directory) / "legacy.json"
            persistent_path = Path(directory) / "volume" / "paper_state.json"
            legacy = {
                "cash": 987.65,
                "positions": {},
                "trades": [],
                "seen_markets": ["previous-market"],
                "settled_positions": []
            }
            legacy_path.write_text(json.dumps(legacy), encoding="utf-8")
            with patch.object(paper_trader, "STATE_PATH", str(persistent_path)):
                with patch.dict("os.environ", {"POLYMAKER_LEGACY_STATE_PATH": str(legacy_path)}):
                    migrated = paper_trader.load_state()
                    self.assertEqual(migrated["cash"], 987.65)
                    self.assertEqual(migrated["seen_markets"], ["previous-market"])
                    self.assertTrue(persistent_path.exists())
                    legacy_path.write_text(json.dumps({"cash": 1}), encoding="utf-8")
                    again = paper_trader.load_state()
                    self.assertEqual(again["cash"], 987.65)

    def test_dec25_total_open_exposure_is_capped_at_100_dollars(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunities = [
                {"market_id": "btc-window-1", "price_1": 0.49, "price_2": 0.50,
                 "size_1": 500, "size_2": 500},
                {"market_id": "btc-window-2", "price_1": 0.49, "price_2": 0.50,
                 "size_1": 500, "size_2": 500},
            ]
            with patch.object(paper_trader, "STATE_PATH", str(state_path)), \
                 patch.object(paper_trader, "MAX_TRADE_BUDGET", 100.0), \
                 patch.object(paper_trader, "MAX_TOTAL_EXPOSURE", 100.0):
                state = paper_trader.process_opportunities(
                    opportunities, market_fetcher=lambda _: {"closed": False}
                )
            self.assertEqual(len(state["positions"]), 1)
            exposure = sum(item["cost"] for item in state["positions"].values())
            self.assertLessEqual(exposure, 100.0 + 1e-8)
            self.assertAlmostEqual(exposure, 100.0, places=6)

    def test_dec25_baseline_does_not_enable_later_early_exit_rule(self):
        self.assertFalse(paper_trader.EARLY_EXIT_ENABLED)

    def test_opportunity_opens_pair_and_persists_state(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-1",
                "question": "Will BTC go up?",
                "token_id_1": "yes-token",
                "token_id_2": "no-token",
                "outcome_1": "Up",
                "outcome_2": "Down",
                "price_1": 0.47,
                "price_2": 0.48,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
                self.assertEqual(len(state["trades"]), 1)
                self.assertEqual(len(state["positions"]), 1)
                self.assertLess(state["cash"], paper_trader.STARTING_CASH)
                persisted = json.loads(state_path.read_text(encoding="utf-8"))
                self.assertEqual(len(persisted["trades"]), 1)
                self.assertAlmostEqual(persisted["cash"], state["cash"])

                repeated = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
                self.assertEqual(len(repeated["trades"]), 1)
                self.assertEqual(len(repeated["positions"]), 1)
                self.assertAlmostEqual(repeated["cash"], state["cash"])

    def test_paper_trader_deduplicates_normalized_market_ids(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            first = {
                "market_id": " market-whitespace ",
                "price_1": 0.47,
                "price_2": 0.48,
                "size_1": 100,
                "size_2": 100
            }
            second = dict(first, market_id="market-whitespace")
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([first, second])
                self.assertEqual(len(state["trades"]), 1)
                self.assertEqual(list(state["positions"]), ["market-whitespace"])
                self.assertEqual(state["seen_markets"], ["market-whitespace"])


    def test_paper_trader_skips_whitespace_only_market_id(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "   ",
                "price_1": 0.47,
                "price_2": 0.48,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([opportunity])
                self.assertEqual(state["trades"], [])
                self.assertEqual(state["positions"], {})
                self.assertEqual(state["seen_markets"], [])
                self.assertEqual(state["cash"], paper_trader.STARTING_CASH)


    def test_paper_trader_rejects_nonfinite_pair_cost_without_spending_cash(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-overflow-pair",
                "price_1": 1.0e308,
                "price_2": 1.0e308,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([opportunity])
                self.assertEqual(state["trades"], [])
                self.assertEqual(state["positions"], {})
                self.assertEqual(state["seen_markets"], [])
                self.assertEqual(state["cash"], paper_trader.STARTING_CASH)


    def test_paper_trade_never_leaves_negative_cash_from_float_rounding(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-rounding-cash",
                "price_1": 0.47,
                "price_2": 0.48,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [opportunity],
                    market_fetcher=lambda _: {"closed": False}
                )
                self.assertGreaterEqual(state["cash"], 0.0)
                self.assertTrue(math.isfinite(state["cash"]))
                self.assertEqual(len(state["positions"]), 1)


    def test_accepts_pair_with_minimum_one_percent_gross_edge(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-minimum-edge-accepted",
                "price_1": 0.49,
                "price_2": 0.50,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
            self.assertEqual(len(state["trades"]), 1)
            self.assertGreater(state["trades"][0]["max_gross_profit_if_both_legs_fill"], 0.0)
            self.assertEqual(paper_trader.MIN_GROSS_EDGE, 0.01)

    def test_rejects_pair_above_one_dollar_cost_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-new-limit-rejected",
                "price_1": 0.51,
                "price_2": 0.50,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([opportunity])
            self.assertEqual(state["trades"], [])
            self.assertEqual(state["cash"], paper_trader.STARTING_CASH)

    def test_rejects_pair_above_cost_limit(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-2",
                "price_1": 0.52,
                "price_2": 0.49,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities([opportunity])
                self.assertEqual(state["trades"], [])
                self.assertEqual(state["cash"], paper_trader.STARTING_CASH)

    def test_settles_only_closed_market_with_final_prices(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "market-3",
                "question": "Will BTC go up?",
                "outcome_1": "Up",
                "outcome_2": "Down",
                "price_1": 0.45,
                "price_2": 0.50,
                "size_1": 100,
                "size_2": 100
            }
            resolved = {
                "closed": True,
                "outcomes": '["Up", "Down"]',
                "outcomePrices": '["1", "0"]',
                "resolutionSource": "official"
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                opened = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
                cash_after_open = opened["cash"]
                expected_payout = opened["positions"]["market-3"]["shares_each"]
                settled = paper_trader.process_opportunities(
                    [], market_fetcher=lambda _: resolved
                )
                self.assertEqual(len(settled["positions"]), 0)
                self.assertEqual(len(settled["settled_positions"]), 1)
                self.assertEqual(settled["trades"][0]["status"], "paper_settled")
                self.assertAlmostEqual(
                    settled["trades"][0]["realized_pnl"],
                    settled["settled_positions"][0]["realized_pnl"]
                )
                self.assertAlmostEqual(settled["cash"], cash_after_open + expected_payout)
                self.assertAlmostEqual(
                    settled["settled_positions"][0]["realized_pnl"], 0.26315789, places=6
                )
                again = paper_trader.process_opportunities(
                    [], market_fetcher=lambda _: resolved
                )
                self.assertEqual(len(again["settled_positions"]), 1)
                self.assertAlmostEqual(again["cash"], settled["cash"])

    def test_does_not_settle_market_without_final_binary_prices(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-4": {
                    "shares_each": 50,
                    "cost": 47.5,
                    "outcome_1": "Up",
                    "outcome_2": "Down"
                }
            },
            "trades": [],
            "seen_markets": []
        }
        unsettled = {
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["0.5", "0.5"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: unsettled
        )
        self.assertEqual(count, 0)
        self.assertIn("market-4", state["positions"])
        self.assertEqual(state["cash"], 950.0)

    def test_does_not_settle_when_closed_flag_is_not_boolean_true(self):
        for closed_value in (1, "true", "True", "yes"):
            with self.subTest(closed=closed_value):
                state = {
                    "cash": 950.0,
                    "positions": {
                        "market-nonboolean-closed": {
                            "shares_each": 50.0,
                            "cost": 47.5,
                            "outcome_1": "Up",
                            "outcome_2": "Down"
                        }
                    },
                    "trades": [],
                    "seen_markets": []
                }
                market = {
                    "closed": closed_value,
                    "outcomes": '["Up", "Down"]',
                    "outcomePrices": '["1", "0"]'
                }
                count = paper_trader.settle_resolved_positions(
                    state, market_fetcher=lambda _: market
                )
                self.assertEqual(count, 0)
                self.assertIn("market-nonboolean-closed", state["positions"])
                self.assertEqual(state["cash"], 950.0)
                self.assertEqual(state.get("settled_positions", []), [])


    def test_settles_when_api_outcome_order_is_reversed(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-reversed": {
                    "shares_each": 50.0,
                    "cost": 47.5,
                    "outcome_1": "Up",
                    "outcome_2": "Down"
                }
            },
            "trades": [],
            "seen_markets": []
        }
        resolved = {
            "closed": True,
            "outcomes": '["Down", "Up"]',
            "outcomePrices": '["0", "1"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 1)
        settled = state["settled_positions"][0]
        self.assertEqual(settled["final_outcome_prices"], [1.0, 0.0])
        self.assertEqual(state["cash"], 1000.0)

    def test_does_not_settle_when_outcome_labels_do_not_match(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-mismatch": {
                    "shares_each": 50.0,
                    "cost": 47.5,
                    "outcome_1": "Up",
                    "outcome_2": "Down"
                }
            },
            "trades": [],
            "seen_markets": []
        }
        resolved = {
            "closed": True,
            "outcomes": '["Yes", "No"]',
            "outcomePrices": '["1", "0"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 0)
        self.assertIn("market-mismatch", state["positions"])
        self.assertEqual(state["cash"], 950.0)

    def test_settlement_api_error_keeps_position_open(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-api-error": {
                    "shares_each": 50.0,
                    "cost": 47.5,
                    "outcome_1": "Up",
                    "outcome_2": "Down"
                }
            },
            "trades": [],
            "seen_markets": []
        }
        def fail_fetch(_):
            raise TimeoutError("simulated API timeout")
        count = paper_trader.settle_resolved_positions(state, market_fetcher=fail_fetch)
        self.assertEqual(count, 0)
        self.assertIn("market-api-error", state["positions"])
        self.assertEqual(state["cash"], 950.0)

    def test_rejects_zero_or_negative_available_liquidity(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for index, size in enumerate((0, -1)):
                    opportunity = {
                        "market_id": f"no-liquidity-{index}",
                        "price_1": 0.4,
                        "price_2": 0.5,
                        "size_1": size,
                        "size_2": 100
                    }
                    state = paper_trader.process_opportunities(
                        [opportunity], market_fetcher=lambda _: {"closed": False}
                    )
                    self.assertNotIn(opportunity["market_id"], state["positions"])
                self.assertEqual(state["trades"], [])
                self.assertEqual(state["cash"], paper_trader.STARTING_CASH)

    def test_rejects_non_finite_and_out_of_range_market_values(self):
        invalid_values = [
            {"price_1": float("nan"), "price_2": 0.4},
            {"price_1": float("inf"), "price_2": 0.4},
            {"price_1": 1.2, "price_2": 0.4},
            {"price_1": 0.4, "price_2": 0.4, "size_1": float("nan")},
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for index, values in enumerate(invalid_values):
                    opportunity = {
                        "market_id": f"invalid-{index}",
                        "price_1": values.get("price_1", 0.4),
                        "price_2": values.get("price_2", 0.4),
                        "size_1": values.get("size_1", 100),
                        "size_2": 100
                    }
                    state = paper_trader.process_opportunities(
                        [opportunity], market_fetcher=lambda _: {"closed": False}
                    )
                    self.assertNotIn(opportunity["market_id"], state["positions"])
                self.assertEqual(state["trades"], [])
                self.assertEqual(state["cash"], paper_trader.STARTING_CASH)


    def test_does_not_settle_with_malformed_final_price_data(self):
        invalid_markets = [
            {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": 'not-json'},
            {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["1"]'},
            {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "NaN"]'},
            {"closed": True, "outcomes": '["Up", "Down"]', "outcomePrices": '["1", "2"]'}
        ]
        for market in invalid_markets:
            state = {
                "cash": 950.0,
                "positions": {"market-invalid": {
                    "shares_each": 50.0, "cost": 47.5,
                    "outcome_1": "Up", "outcome_2": "Down"
                }},
                "trades": [], "seen_markets": []
            }
            count = paper_trader.settle_resolved_positions(
                state, market_fetcher=lambda _, value=market: value
            )
            self.assertEqual(count, 0)
            self.assertIn("market-invalid", state["positions"])
            self.assertEqual(state["cash"], 950.0)

    def test_does_not_settle_duplicate_outcome_labels(self):
        state = {
            "cash": 950.0,
            "positions": {"market-duplicate": {
                "shares_each": 50.0, "cost": 47.5,
                "outcome_1": "Up", "outcome_2": "Down"
            }},
            "trades": [], "seen_markets": []
        }
        resolved = {
            "closed": True,
            "outcomes": '["Up", "Up"]',
            "outcomePrices": '["1", "0"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 0)
        self.assertIn("market-duplicate", state["positions"])
        self.assertEqual(state["cash"], 950.0)

    def test_does_not_settle_market_that_is_not_closed(self):
        state = {
            "cash": 950.0,
            "positions": {"market-open": {
                "shares_each": 50.0, "cost": 47.5,
                "outcome_1": "Up", "outcome_2": "Down"
            }},
            "trades": [], "seen_markets": []
        }
        resolved = {
            "closed": False,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["1", "0"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 0)
        self.assertIn("market-open", state["positions"])
        self.assertEqual(state["cash"], 950.0)


    def test_best_ask_ignores_invalid_order_book_levels(self):
        book = {
            "asks": [
                {"price": "NaN", "size": "10"},
                {"price": "1.2", "size": "10"},
                {"price": "0.4", "size": "0"},
                {"price": "bad", "size": "10"},
                {"price": "0.52", "size": "8"},
                {"price": "0.48", "size": "5"}
            ]
        }
        with patch.object(Bot, "get_json", return_value=book):
            self.assertEqual(Bot.best_ask("token"), (0.48, 5.0))

    def test_best_ask_returns_none_when_no_valid_levels(self):
        book = {
            "asks": [
                {"price": "0", "size": "10"},
                {"price": "0.5", "size": "-1"},
                {"price": "Infinity", "size": "10"}
            ]
        }
        with patch.object(Bot, "get_json", return_value=book):
            self.assertIsNone(Bot.best_ask("token"))


    def test_best_ask_ignores_levels_missing_price_or_size(self):
        book = {
            "asks": [
                {"price": "0.3"},
                {"size": "10"},
                {"price": None, "size": "10"},
                {"price": "0.44", "size": "6"}
            ]
        }
        with patch.object(Bot, "get_json", return_value=book):
            self.assertEqual(Bot.best_ask("token"), (0.44, 6.0))


    def test_scanner_handles_market_page_timeout_without_crashing(self):
        output = io.StringIO()
        with patch.object(Bot, "get_json", side_effect=TimeoutError("simulated page timeout")):
            with redirect_stdout(output):
                opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        self.assertIn("MARKET PAGE ERROR", output.getvalue())
        self.assertIn("SCAN FINISHED", output.getvalue())


    def test_scanner_fetches_next_page_when_first_page_is_full(self):
        first_page = [{"id": f"other-{index}", "question": "Other event",
                       "slug": "other-event"} for index in range(Bot.PAGE_SIZE)]
        second_page = [{"id": "last-market", "question": "Other event",
                        "slug": "other-event"}]
        with patch.object(Bot, "get_json", side_effect=[first_page, second_page]) as fetch, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("offset=100", fetch.call_args_list[1].args[0])


    def test_best_ask_ignores_non_dictionary_order_book_levels(self):
        book = {
            "asks": [
                None, "bad-level", 42, ["0.3", "10"],
                {"price": "0.51", "size": "4"}
            ]
        }
        with patch.object(Bot, "get_json", return_value=book):
            self.assertEqual(Bot.best_ask("token"), (0.51, 4.0))

    def test_best_ask_handles_non_list_asks(self):
        for asks in (None, "invalid", {"price": "0.4", "size": "5"}):
            with self.subTest(asks=asks):
                with patch.object(Bot, "get_json", return_value={"asks": asks}):
                    self.assertIsNone(Bot.best_ask("token"))


    def test_best_ask_handles_non_dictionary_book_response(self):
        for response in (None, [], "invalid", 12):
            with self.subTest(response=response):
                with patch.object(Bot, "get_json", return_value=response):
                    self.assertIsNone(Bot.best_ask("token"))

    def test_scanner_skips_non_dictionary_market_entries(self):
        now = datetime.now(timezone.utc)
        market = {
            "id": "btc-market",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        output = io.StringIO()
        with patch.object(Bot, "get_json", return_value=[None, "bad", 7, market]), \
             patch.object(Bot, "best_ask", side_effect=[(0.49, 10), (0.50, 10)]), \
             redirect_stdout(output):
            opportunities = Bot.scan_markets()
        self.assertEqual(len(opportunities), 1)
        self.assertEqual(opportunities[0]["market_id"], "btc-market")

    def test_scanner_skips_market_with_non_string_description_fields(self):
        market = {
            "id": "bad-description",
            "question": {"unexpected": "object"},
            "slug": ["unexpected"],
            "endDate": "2099-01-01T00:00:00Z"
        }
        with patch.object(Bot, "get_json", return_value=[market]):
            self.assertEqual(Bot.scan_markets(), [])


    def test_parse_date_assigns_utc_to_timezone_naive_values(self):
        parsed = Bot.parse_date("2099-01-01T12:00:00")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed.tzinfo, timezone.utc)

    def test_scanner_skips_duplicate_or_malformed_binary_identifiers(self):
        now = datetime.now(timezone.utc)
        base = {
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "clobTokenIds": '["up-token", "down-token"]'
        }
        duplicate_outcomes = dict(base, id="duplicate", outcomes='["Up", "Up"]')
        malformed_tokens = dict(base, id="malformed", outcomes='["Up", "Down"]',
                                clobTokenIds='{"unexpected": "object"}')
        with patch.object(Bot, "get_json", return_value=[duplicate_outcomes, malformed_tokens]), \
             patch.object(Bot, "best_ask") as ask:
            self.assertEqual(Bot.scan_markets(), [])
            ask.assert_not_called()

    def test_scanner_accepts_timezone_naive_end_date_as_utc(self):
        now = datetime.now(timezone.utc)
        naive_end = (now + timedelta(minutes=5)).replace(tzinfo=None).isoformat()
        market = {
            "id": "naive-date",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": naive_end,
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        with patch.object(Bot, "get_json", return_value=[market]), \
             patch.object(Bot, "best_ask", side_effect=[(0.4, 10), (0.5, 10)]):
            opportunities = Bot.scan_markets()
        self.assertEqual(len(opportunities), 1)
        self.assertEqual(opportunities[0]["market_id"], "naive-date")


    def test_paper_trade_never_exceeds_cash_or_trade_budget(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "budget-cap",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 10000,
                "size_2": 10000
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
            position = state["positions"]["budget-cap"]
            self.assertLessEqual(position["cost"], paper_trader.MAX_TRADE_BUDGET)
            self.assertLessEqual(position["cost"], paper_trader.STARTING_CASH)
            self.assertGreaterEqual(state["cash"], 0)

    def test_paper_trade_is_limited_by_available_order_book_size(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "small-book",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 3,
                "size_2": 8
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
            position = state["positions"]["small-book"]
            self.assertEqual(position["shares_each"], 3)
            self.assertAlmostEqual(position["cost"], 2.7)

    def test_paper_trader_does_not_open_trade_with_zero_cash(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            initial = {
                "cash": 0.0, "positions": {}, "trades": [], "seen_markets": []
            }
            state_path.write_text(json.dumps(initial), encoding="utf-8")
            opportunity = {
                "market_id": "no-cash",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [opportunity], market_fetcher=lambda _: {"closed": False}
                )
            self.assertEqual(state["trades"], [])
            self.assertEqual(state["positions"], {})
            self.assertEqual(state["cash"], 0.0)


    def test_scanner_continues_after_one_market_order_book_error(self):
        now = datetime.now(timezone.utc)
        def market(market_id):
            return {
                "id": market_id,
                "question": "Bitcoin Up or Down?",
                "slug": "bitcoin-up-or-down",
                "endDate": (now + timedelta(minutes=5)).isoformat(),
                "enableOrderBook": True,
                "acceptingOrders": True,
                "outcomes": '["Up", "Down"]',
                "clobTokenIds": [market_id + "-up", market_id + "-down"]
            }
        def asks(token_id):
            if token_id.startswith("broken"):
                raise TimeoutError("simulated CLOB timeout")
            return (0.4, 10) if token_id.endswith("-up") else (0.5, 10)
        with patch.object(Bot, "get_json", return_value=[market("broken"), market("healthy")]), \
             patch.object(Bot, "best_ask", side_effect=asks), \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual([item["market_id"] for item in opportunities], ["healthy"])


    def test_scanner_includes_eligible_market_found_on_second_page(self):
        now = datetime.now(timezone.utc)
        first_page = [
            {"id": f"other-{index}", "question": "Other event",
             "slug": "other-event"}
            for index in range(Bot.PAGE_SIZE)
        ]
        second_page = [{
            "id": "second-page-btc",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }]
        with patch.object(Bot, "get_json", side_effect=[first_page, second_page]), \
             patch.object(Bot, "best_ask", side_effect=[(0.4, 10), (0.5, 10)]), \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual([item["market_id"] for item in opportunities],
                         ["second-page-btc"])


    def test_scanner_deduplicates_market_repeated_on_later_page(self):
        now = datetime.now(timezone.utc)
        eligible = {
            "id": "repeated-btc-market",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        first_page = [eligible] + [
            {"id": f"other-{index}", "question": "Other event",
             "slug": "other-event"}
            for index in range(Bot.PAGE_SIZE - 1)
        ]
        second_page = [eligible]
        with patch.object(Bot, "get_json", side_effect=[first_page, second_page]), \
             patch.object(Bot, "best_ask", side_effect=[(0.4, 10), (0.5, 10)]) as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual([item["market_id"] for item in opportunities],
                         ["repeated-btc-market"])
        self.assertEqual(ask.call_count, 2)


    def test_scanner_stops_at_configured_maximum_page_count(self):
        full_page = [
            {"id": f"other-{index}", "question": "Other event",
             "slug": "other-event"}
            for index in range(Bot.PAGE_SIZE)
        ]
        with patch.object(Bot, "get_json", return_value=full_page) as fetch, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        self.assertEqual(fetch.call_count, Bot.MAX_PAGES)
        self.assertIn(f"offset={(Bot.MAX_PAGES - 1) * Bot.PAGE_SIZE}",
                      fetch.call_args_list[-1].args[0])


    def test_scanner_stops_cleanly_on_malformed_market_page_response(self):
        for response in (None, {"markets": []}, "invalid"):
            with self.subTest(response=response):
                output = io.StringIO()
                with patch.object(Bot, "get_json", return_value=response) as fetch, \
                     redirect_stdout(output):
                    opportunities = Bot.scan_markets()
                self.assertEqual(opportunities, [])
                fetch.assert_called_once()
                self.assertIn("TOTAL MARKETS SCANNED: 0", output.getvalue())
                self.assertIn("SCAN FINISHED", output.getvalue())


    def test_scanner_stops_after_malformed_later_page(self):
        first_page = [
            {"id": f"other-{index}", "question": "Other event",
             "slug": "other-event"}
            for index in range(Bot.PAGE_SIZE)
        ]
        output = io.StringIO()
        with patch.object(Bot, "get_json", side_effect=[first_page, {"bad": "payload"}]) as fetch, \
             redirect_stdout(output):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        self.assertEqual(fetch.call_count, 2)
        self.assertIn("PAGE 1 MARKETS: 100", output.getvalue())
        self.assertIn("TOTAL MARKETS SCANNED: 100", output.getvalue())
        self.assertIn("SCAN FINISHED", output.getvalue())


    def test_scanner_skips_market_without_identifier_before_order_book_requests(self):
        now = datetime.now(timezone.utc)
        market = {
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        with patch.object(Bot, "get_json", return_value=[market]), \
             patch.object(Bot, "best_ask") as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        ask.assert_not_called()


    def test_scanner_deduplicates_market_ids_after_whitespace_normalization(self):
        now = datetime.now(timezone.utc)
        base = {
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        markets = [dict(base, id=" market-duplicate "),
                   dict(base, id="market-duplicate")]
        with patch.object(Bot, "get_json", return_value=markets), \
             patch.object(Bot, "best_ask", side_effect=[(0.4, 10), (0.5, 10)]) as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual([item["market_id"] for item in opportunities],
                         ["market-duplicate"])
        self.assertEqual(ask.call_count, 2)


    def test_scanner_skips_blank_or_whitespace_market_identifiers(self):
        now = datetime.now(timezone.utc)
        base = {
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        markets = [dict(base, id=""), dict(base, id="   ")]
        with patch.object(Bot, "get_json", return_value=markets), \
             patch.object(Bot, "best_ask") as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        ask.assert_not_called()


    def test_scanner_skips_market_when_order_acceptance_is_not_explicit(self):
        now = datetime.now(timezone.utc)
        market = {
            "id": "unknown-order-acceptance",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        with patch.object(Bot, "get_json", return_value=[market]), \
             patch.object(Bot, "best_ask") as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        ask.assert_not_called()


    def test_scanner_skips_markets_without_active_order_book_access(self):
        now = datetime.now(timezone.utc)
        base = {
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        no_book = dict(base, id="no-book", enableOrderBook=False)
        not_accepting = dict(base, id="not-accepting", enableOrderBook=True,
                             acceptingOrders=False)
        with patch.object(Bot, "get_json", return_value=[no_book, not_accepting]), \
             patch.object(Bot, "best_ask") as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        ask.assert_not_called()


    def test_scanner_skips_market_ending_outside_requested_window(self):
        now = datetime.now(timezone.utc)
        base = {
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        too_soon = dict(base, id="too-soon",
                        endDate=(now - timedelta(seconds=1)).isoformat())
        too_late = dict(base, id="too-late",
                        endDate=(now + timedelta(minutes=21)).isoformat())
        with patch.object(Bot, "get_json", return_value=[too_soon, too_late]), \
             patch.object(Bot, "best_ask") as ask, \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        ask.assert_not_called()


    def test_scanner_accepts_market_ending_at_twenty_minute_boundary(self):
        now = datetime.now(timezone.utc)
        market = {
            "id": "boundary-btc",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=19)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        with patch.object(Bot, "get_json", return_value=[market]), \
             patch.object(Bot, "best_ask", side_effect=[(0.4, 10), (0.5, 10)]), \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual([item["market_id"] for item in opportunities],
                         ["boundary-btc"])


    def test_scanner_rejects_pair_cost_above_configured_threshold(self):
        now = datetime.now(timezone.utc)
        market = {
            "id": "overpriced-btc",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        with patch.object(Bot, "get_json", return_value=[market]), \
             patch.object(Bot, "best_ask", side_effect=[(0.51, 10), (0.50, 10)]), \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])
        self.assertGreater(0.51 + 0.50, Bot.MAX_PAIR_COST)


    def test_scanner_rejects_pair_with_no_gross_edge(self):
        now = datetime.now(timezone.utc)
        market = {
            "id": "zero-edge-btc",
            "question": "Bitcoin Up or Down?",
            "slug": "bitcoin-up-or-down",
            "endDate": (now + timedelta(minutes=5)).isoformat(),
            "enableOrderBook": True,
            "acceptingOrders": True,
            "outcomes": '["Up", "Down"]',
            "clobTokenIds": '["up-token", "down-token"]'
        }
        with patch.object(Bot, "get_json", return_value=[market]), \
             patch.object(Bot, "best_ask", side_effect=[(0.50, 10), (0.50, 10)]), \
             redirect_stdout(io.StringIO()):
            opportunities = Bot.scan_markets()
        self.assertEqual(opportunities, [])

    def test_corrupt_paper_state_fails_closed_without_overwriting_file(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            corrupt_contents = '{"cash": 1000, "positions": '
            state_path.write_text(corrupt_contents, encoding="utf-8")
            opportunity = {
                "market_id": "must-not-open",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(json.JSONDecodeError):
                    paper_trader.process_opportunities([opportunity])
            self.assertEqual(
                state_path.read_text(encoding="utf-8"), corrupt_contents
            )


    def test_invalid_paper_account_cash_fails_closed_without_trade(self):
        invalid_cash_values = ["not-a-number", -1, float("nan"), float("inf")]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "invalid-account-cash",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for value in invalid_cash_values:
                    state_path.write_text(
                        json.dumps({
                            "cash": value,
                            "positions": {},
                            "trades": [],
                            "seen_markets": []
                        }),
                        encoding="utf-8"
                    )
                    with self.subTest(cash=value):
                        with self.assertRaises(ValueError):
                            paper_trader.process_opportunities([opportunity])
                        saved = json.loads(state_path.read_text(encoding="utf-8"))
                        self.assertEqual(saved["trades"], [])
                        self.assertEqual(saved["positions"], {})


    def test_invalid_paper_account_collections_fail_closed(self):
        invalid_states = [
            {"cash": 1000, "positions": [], "trades": [], "seen_markets": []},
            {"cash": 1000, "positions": {}, "trades": {}, "seen_markets": []},
            {"cash": 1000, "positions": {}, "trades": [], "seen_markets": "market-x"}
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "invalid-account-structure",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for invalid_state in invalid_states:
                    state_path.write_text(
                        json.dumps(invalid_state), encoding="utf-8"
                    )
                    with self.subTest(state=invalid_state):
                        with self.assertRaises(ValueError):
                            paper_trader.process_opportunities([opportunity])
                        self.assertEqual(
                            json.loads(state_path.read_text(encoding="utf-8")),
                            invalid_state
                        )


    def test_rejects_duplicate_market_ids_within_one_opportunity_batch(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            first = {
                "market_id": "duplicate-in-batch",
                "price_1": 0.4, "price_2": 0.5,
                "size_1": 100, "size_2": 100
            }
            second = dict(first, price_1=0.3, price_2=0.6)
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(
                    [first, second], market_fetcher=lambda _: {"closed": False}
                )
            self.assertEqual(len(state["trades"]), 1)
            self.assertEqual(len(state["positions"]), 1)
            self.assertEqual(state["positions"]["duplicate-in-batch"]["price_1"], 0.4)
            self.assertEqual(state["seen_markets"], ["duplicate-in-batch"])


    def test_whitespace_only_seen_market_id_fails_closed_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": 950.0,
                "positions": {},
                "trades": [],
                "seen_markets": ["   "]
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_whitespace_only_open_position_id_fails_closed_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": 950.0,
                "positions": {
                    "   ": {
                        "shares_each": 50.0,
                        "cost": 47.5,
                        "outcome_1": "Up",
                        "outcome_2": "Down"
                    }
                },
                "trades": [],
                "seen_markets": ["   "]
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_open_position_missing_from_seen_markets_fails_closed(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": 950.0,
                "positions": {
                    "market-not-seen": {
                        "shares_each": 50.0,
                        "cost": 47.5,
                        "outcome_1": "Up",
                        "outcome_2": "Down"
                    }
                },
                "trades": [],
                "seen_markets": []
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            opportunity = {
                "market_id": "market-not-seen",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([opportunity])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_market_cannot_be_both_open_and_settled(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": 900.0,
                "positions": {
                    "market-overlap": {
                        "shares_each": 50.0,
                        "cost": 47.5,
                        "outcome_1": "Up",
                        "outcome_2": "Down"
                    }
                },
                "trades": [],
                "seen_markets": ["market-overlap"],
                "settled_positions": [{"market_id": "market-overlap"}]
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_settled_history_requires_unique_seen_market_ids(self):
        invalid_states = [
            {
                "cash": 1000.0,
                "positions": {},
                "trades": [],
                "seen_markets": [],
                "settled_positions": [{"market_id": "not-seen"}]
            },
            {
                "cash": 1000.0,
                "positions": {},
                "trades": [],
                "seen_markets": ["market-duplicate"],
                "settled_positions": [
                    {"market_id": "market-duplicate"},
                    {"market_id": "market-duplicate"}
                ]
            },
            {
                "cash": 1000.0,
                "positions": {},
                "trades": [],
                "seen_markets": ["   "],
                "settled_positions": [{"market_id": "   "}]
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for invalid_state in invalid_states:
                    original = json.dumps(invalid_state)
                    state_path.write_text(original, encoding="utf-8")
                    with self.subTest(state=invalid_state):
                        with self.assertRaises(ValueError):
                            paper_trader.process_opportunities([])
                        self.assertEqual(
                            state_path.read_text(encoding="utf-8"), original
                        )


    def test_invalid_trade_history_entries_fail_closed_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": 950.0,
                "positions": {},
                "trades": ["not-a-trade-object"],
                "seen_markets": []
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            opportunity = {
                "market_id": "should-not-open",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([opportunity])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_invalid_paper_account_market_ids_and_positions_fail_closed(self):
        invalid_states = [
            {"cash": 1000, "positions": {}, "trades": [], "seen_markets": ["", "market-a"]},
            {"cash": 1000, "positions": {}, "trades": [], "seen_markets": ["market-a", "market-a"]},
            {"cash": 1000, "positions": {"": {}}, "trades": [], "seen_markets": []},
            {"cash": 1000, "positions": {"market-a": "not-an-object"}, "trades": [], "seen_markets": []}
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            opportunity = {
                "market_id": "should-not-open",
                "price_1": 0.4, "price_2": 0.5,
                "size_1": 100, "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for invalid_state in invalid_states:
                    state_path.write_text(json.dumps(invalid_state), encoding="utf-8")
                    with self.subTest(state=invalid_state):
                        with self.assertRaises(ValueError):
                            paper_trader.process_opportunities([opportunity])
                        self.assertEqual(
                            json.loads(state_path.read_text(encoding="utf-8")),
                            invalid_state
                        )


    def test_malformed_open_position_is_not_settled_or_paid_out(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-bad-position": {
                    "outcome_1": "Up",
                    "outcome_2": "Down",
                    "cost": 47.5
                }
            },
            "trades": [],
            "seen_markets": ["market-bad-position"]
        }
        resolved = {
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["1", "0"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 0)
        self.assertIn("market-bad-position", state["positions"])
        self.assertEqual(state["cash"], 950.0)
        self.assertEqual(state.get("settled_positions", []), [])


    def test_settlement_skips_cash_overflow_without_mutating_position(self):
        market_id = "market-cash-overflow"
        position = {
            "shares_each": 1.7e308,
            "cost": 1.0,
            "outcome_1": "Up",
            "outcome_2": "Down"
        }
        state = {
            "cash": 1.7e308,
            "positions": {market_id: position},
            "trades": [],
            "seen_markets": [market_id]
        }
        resolved = {
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["1", "0"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 0)
        self.assertEqual(state["cash"], 1.7e308)
        self.assertIs(state["positions"][market_id], position)
        self.assertEqual(state.get("settled_positions", []), [])


    def test_zero_share_or_zero_cost_position_is_not_settled(self):
        for shares, cost in ((0, 0), (50, 0), (0, 10)):
            state = {
                "cash": 950.0,
                "positions": {
                    "market-zero-accounting": {
                        "shares_each": shares,
                        "cost": cost,
                        "outcome_1": "Up",
                        "outcome_2": "Down"
                    }
                },
                "trades": [],
                "seen_markets": ["market-zero-accounting"]
            }
            resolved = {
                "closed": True,
                "outcomes": '["Up", "Down"]',
                "outcomePrices": '["1", "0"]'
            }
            with self.subTest(shares=shares, cost=cost):
                count = paper_trader.settle_resolved_positions(
                    state, market_fetcher=lambda _: resolved
                )
                self.assertEqual(count, 0)
                self.assertIn("market-zero-accounting", state["positions"])
                self.assertEqual(state["cash"], 950.0)
                self.assertEqual(state.get("settled_positions", []), [])


    def test_near_final_prices_are_not_treated_as_resolved(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-near-final": {
                    "shares_each": 50.0,
                    "cost": 47.5,
                    "outcome_1": "Up",
                    "outcome_2": "Down"
                }
            },
            "trades": [],
            "seen_markets": ["market-near-final"]
        }
        near_final = {
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": '["0.9999996", "0.0000004"]'
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: near_final
        )
        self.assertEqual(count, 0)
        self.assertIn("market-near-final", state["positions"])
        self.assertEqual(state["cash"], 950.0)
        self.assertEqual(state.get("settled_positions", []), [])


    def test_malformed_opportunities_are_skipped_without_crashing_or_spending_cash(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            valid = {
                "market_id": "valid-after-malformed",
                "price_1": 0.4,
                "price_2": 0.5,
                "size_1": 100,
                "size_2": 100
            }
            with patch.object(paper_trader, "STATE_PATH", str(state_path)), \
                 redirect_stdout(io.StringIO()):
                state = paper_trader.process_opportunities(
                    [None, "bad-entry", [], valid],
                    market_fetcher=lambda _: {"closed": False}
                )
            self.assertEqual(len(state["trades"]), 1)
            self.assertEqual(list(state["positions"]), ["valid-after-malformed"])
            self.assertAlmostEqual(state["cash"], 995.0)


    def test_invalid_settled_position_history_fails_closed_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": 950.0,
                "positions": {},
                "trades": [],
                "seen_markets": [],
                "settled_positions": "corrupt-history"
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_padded_market_ids_in_account_state_fail_closed(self):
        invalid_states = [
            {
                "cash": 1000.0,
                "positions": {" market-a ": {}},
                "trades": [],
                "seen_markets": [" market-a "]
            },
            {
                "cash": 1000.0,
                "positions": {},
                "trades": [],
                "seen_markets": [" market-a "]
            },
            {
                "cash": 1000.0,
                "positions": {},
                "trades": [],
                "seen_markets": ["market-a"],
                "settled_positions": [{"market_id": " market-a "}]
            }
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                for invalid_state in invalid_states:
                    original = json.dumps(invalid_state)
                    state_path.write_text(original, encoding="utf-8")
                    with self.subTest(state=invalid_state):
                        with self.assertRaises(ValueError):
                            paper_trader.process_opportunities([])
                        self.assertEqual(
                            state_path.read_text(encoding="utf-8"), original
                        )


    def test_boolean_paper_account_cash_is_rejected_without_overwriting(self):
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            invalid_state = {
                "cash": True,
                "positions": {},
                "trades": [],
                "seen_markets": []
            }
            original = json.dumps(invalid_state)
            state_path.write_text(original, encoding="utf-8")
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                with self.assertRaises(ValueError):
                    paper_trader.process_opportunities([])
            self.assertEqual(state_path.read_text(encoding="utf-8"), original)


    def test_boolean_market_prices_and_sizes_are_skipped(self):
        invalid_opportunities = [
            {"market_id": "bool-price", "price_1": True, "price_2": 0.4,
             "size_1": 100, "size_2": 100},
            {"market_id": "bool-size", "price_1": 0.4, "price_2": 0.5,
             "size_1": True, "size_2": 100}
        ]
        with tempfile.TemporaryDirectory() as directory:
            state_path = Path(directory) / "paper_state.json"
            with patch.object(paper_trader, "STATE_PATH", str(state_path)):
                state = paper_trader.process_opportunities(invalid_opportunities)
            self.assertEqual(state["trades"], [])
            self.assertEqual(state["positions"], {})
            self.assertEqual(state["seen_markets"], [])
            self.assertEqual(state["cash"], paper_trader.STARTING_CASH)


    def test_boolean_settlement_values_are_not_paid_out(self):
        resolved = {
            "closed": True,
            "outcomes": '["Up", "Down"]',
            "outcomePrices": [True, False]
        }
        state = {
            "cash": 950.0,
            "positions": {
                "boolean-final-price": {
                    "shares_each": 50.0,
                    "cost": 47.5,
                    "outcome_1": "Up",
                    "outcome_2": "Down"
                }
            },
            "trades": [],
            "seen_markets": ["boolean-final-price"]
        }
        count = paper_trader.settle_resolved_positions(
            state, market_fetcher=lambda _: resolved
        )
        self.assertEqual(count, 0)
        self.assertEqual(state["cash"], 950.0)
        self.assertIn("boolean-final-price", state["positions"])

        for field in ("shares_each", "cost"):
            bad_position = {
                "shares_each": 50.0,
                "cost": 47.5,
                "outcome_1": "Up",
                "outcome_2": "Down"
            }
            bad_position[field] = True
            bad_state = {
                "cash": 950.0,
                "positions": {"boolean-accounting": bad_position},
                "trades": [],
                "seen_markets": ["boolean-accounting"]
            }
            valid_resolution = {
                "closed": True,
                "outcomes": '["Up", "Down"]',
                "outcomePrices": '["1", "0"]'
            }
            with self.subTest(field=field):
                count = paper_trader.settle_resolved_positions(
                    bad_state, market_fetcher=lambda _: valid_resolution
                )
                self.assertEqual(count, 0)
                self.assertEqual(bad_state["cash"], 950.0)
                self.assertIn("boolean-accounting", bad_state["positions"])


    def test_performance_summary_counts_only_realized_settlements(self):
        state = {
            "cash": 975.0,
            "positions": {"open-market": {"cost": 25.0}},
            "settled_positions": [
                {"realized_pnl": 3.25},
                {"realized_pnl": -1.00},
            ],
        }
        summary = paper_trader.paper_performance_summary(state)
        self.assertEqual(summary, {
            "realized_pnl": 2.25,
            "settled_trades": 2,
            "winning_trades": 1,
            "losing_trades": 1,
            "breakeven_trades": 0,
            "win_rate_percent": 50.0,
            "open_positions": 1,
            "cash": 975.0,
        })

    def test_performance_summary_does_not_count_open_trade_as_profit(self):
        state = {
            "cash": 950.0,
            "positions": {"open-market": {"cost": 50.0}},
            "settled_positions": [],
        }
        summary = paper_trader.paper_performance_summary(state)
        self.assertEqual(summary["realized_pnl"], 0.0)
        self.assertEqual(summary["settled_trades"], 0)
        self.assertEqual(summary["open_positions"], 1)

    def test_performance_summary_counts_breakeven_and_zero_trade_rate(self):
        state = {
            "cash": 1000.0,
            "positions": {},
            "settled_positions": [
                {"realized_pnl": 0.0},
                {"realized_pnl": 0.0},
            ],
        }
        summary = paper_trader.paper_performance_summary(state)
        self.assertEqual(summary["breakeven_trades"], 2)
        self.assertEqual(summary["winning_trades"], 0)
        self.assertEqual(summary["losing_trades"], 0)
        self.assertEqual(summary["win_rate_percent"], 0.0)

    def test_performance_summary_has_zero_rate_when_no_trades_settle(self):
        summary = paper_trader.paper_performance_summary({
            "cash": 1000.0,
            "positions": {},
            "settled_positions": [],
        })
        self.assertEqual(summary["settled_trades"], 0)
        self.assertEqual(summary["win_rate_percent"], 0.0)

    def test_performance_summary_rejects_invalid_account_cash(self):
        for cash in (True, -1, float("nan"), float("inf"), "bad", None):
            with self.subTest(cash=cash):
                with self.assertRaises(ValueError):
                    paper_trader.paper_performance_summary({
                        "cash": cash, "positions": {}, "settled_positions": [],
                    })

    def test_performance_summary_rejects_malformed_position_collections(self):
        for field, value in (("positions", []), ("settled_positions", {})):
            with self.subTest(field=field):
                state = {"cash": 1000.0, "positions": {}, "settled_positions": []}
                state[field] = value
                with self.assertRaises(ValueError):
                    paper_trader.paper_performance_summary(state)

    def test_performance_summary_rejects_non_object_state(self):
        for state in (None, [], "bad"):
            with self.subTest(state=state):
                with self.assertRaises(ValueError):
                    paper_trader.paper_performance_summary(state)

    def test_performance_summary_rejects_invalid_settlement_profit(self):
        for value in (True, float("nan"), float("inf"), "bad", None):
            with self.subTest(value=value):
                state = {
                    "cash": 1000.0,
                    "positions": {},
                    "settled_positions": [{"realized_pnl": value}],
                }
                with self.assertRaises(ValueError):
                    paper_trader.paper_performance_summary(state)


    def test_profitable_exit_sells_both_legs_and_records_realized_profit(self):
        state = {
            "cash": 950.0,
            "positions": {
                "market-exit": {
                    "market_id": "market-exit",
                    "token_id_1": "up-token",
                    "token_id_2": "down-token",
                    "outcome_1": "Up",
                    "outcome_2": "Down",
                    "shares_each": 50.0,
                    "cost": 47.5,
                }
            },
            "seen_markets": ["market-exit"],
            "trades": [],
            "settled_positions": [],
        }
        books = {
            "up-token": {"bids": [{"price": "0.52", "size": "60"}]},
            "down-token": {"bids": [{"price": "0.50", "size": "60"}]},
        }
        exited = paper_trader.exit_profitable_positions(state, books.get)
        self.assertEqual(exited, 1)
        self.assertEqual(state["positions"], {})
        self.assertAlmostEqual(state["cash"], 1001.0)
        self.assertAlmostEqual(state["settled_positions"][0]["realized_pnl"], 3.5)
        self.assertEqual(state["settled_positions"][0]["status"], "paper_sold")

    def test_profitable_exit_requires_full_liquidity_on_both_legs(self):
        state = {
            "cash": 950.0,
            "positions": {"market-thin": {
                "token_id_1": "up", "token_id_2": "down",
                "shares_each": 50.0, "cost": 47.5,
            }},
            "settled_positions": [],
        }
        books = {
            "up": {"bids": [{"price": 0.60, "size": 100}]},
            "down": {"bids": [{"price": 0.50, "size": 20}]},
        }
        self.assertEqual(
            paper_trader.exit_profitable_positions(state, books.get), 0
        )
        self.assertIn("market-thin", state["positions"])
        self.assertEqual(state["cash"], 950.0)

    def test_profitable_exit_does_not_sell_below_gross_profit_target(self):
        state = {
            "cash": 950.0,
            "positions": {"market-no-profit": {
                "token_id_1": "up", "token_id_2": "down",
                "shares_each": 50.0, "cost": 47.5,
            }},
            "settled_positions": [],
        }
        books = {
            "up": {"bids": [{"price": 0.47, "size": 100}]},
            "down": {"bids": [{"price": 0.48, "size": 100}]},
        }
        self.assertEqual(
            paper_trader.exit_profitable_positions(state, books.get), 0
        )
        self.assertIn("market-no-profit", state["positions"])
        self.assertEqual(state["cash"], 950.0)


    def test_fetch_order_book_treats_404_as_unavailable_liquidity(self):
        error = urllib.error.HTTPError(
            "https://clob.polymarket.com/book?token_id=missing",
            404, "Not Found", None, None
        )
        with patch("paper_trader.urllib.request.urlopen", side_effect=error):
            book = paper_trader.fetch_order_book("missing")
        self.assertEqual(book, {"bids": [], "asks": []})
        self.assertIsNone(paper_trader.best_bid(book))


if __name__ == "__main__":
    unittest.main()
