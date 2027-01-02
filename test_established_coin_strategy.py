import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from email.utils import format_datetime
from unittest.mock import Mock, patch

import established_coin_strategy as strategy


class EstablishedCoinStrategyTests(unittest.TestCase):
    def test_paper_universe_has_verified_non_pumpfun_candidates(self):
        by_symbol = {coin["symbol"]: coin["mint"] for coin in strategy.PAPER_COINS}
        self.assertEqual(
            by_symbol,
            {
                "cbBTC": "cbbtcf3aa214zXHbiAZQwf4122FBYbraNdFqgw4iMij",
                "KMNO": "KMNo3nJsBXfcpJTVhZcXLW7RmTwTt4GVFE7suUBo9sS",
                "POPCAT": "7GCihgDB8fe6KNjn2MYtkzZcRjQy3t9GHdC8uHYmW2hr",
            },
        )

    def setUp(self):
        strategy._POSITION_QUOTE_CACHE.update({"at": 0.0, "key": None, "quote": None})

    def test_sol_usd_reference_quote_is_cached_for_60_seconds(self):
        original = dict(strategy._SOL_USD_CACHE)
        try:
            strategy._SOL_USD_CACHE.update({"at": 0.0, "quote": None})
            quote = {"outAmount": "150000000", "routePlan": [{}]}
            with patch.object(strategy, "_quote", return_value=quote) as request:
                self.assertEqual(strategy._sol_usd_quote(), quote)
                self.assertEqual(strategy._sol_usd_quote(), quote)
            request.assert_called_once_with(strategy.SOL_MINT, strategy.USDC_MINT, strategy.LAMPORTS_PER_SOL)
        finally:
            strategy._SOL_USD_CACHE.update(original)

    def test_jupiter_429_sets_a_minimum_cooldown(self):
        old_last, old_until = strategy._LAST_REQUEST, strategy._RATE_LIMIT_UNTIL
        response = Mock(status_code=429, headers={"Retry-After": "0"})
        response.raise_for_status.side_effect = strategy.requests.HTTPError(response=response)
        try:
            strategy._LAST_REQUEST = 0.0
            strategy._RATE_LIMIT_UNTIL = 0.0
            with patch.object(strategy._SESSION, "get", return_value=response), \
                 patch.object(strategy, "_headers", return_value={}), \
                 patch.object(strategy.time, "monotonic", return_value=100.0), \
                 patch.object(strategy.time, "sleep") as sleep:
                with self.assertRaises(strategy.requests.HTTPError):
                    strategy._quote(strategy.SOL_MINT, strategy.USDC_MINT, strategy.LAMPORTS_PER_SOL)
                self.assertEqual(strategy._RATE_LIMIT_UNTIL, 130.0)
                sleep.assert_not_called()
        finally:
            strategy._LAST_REQUEST, strategy._RATE_LIMIT_UNTIL = old_last, old_until

    def test_jupiter_429_honors_absolute_rate_limit_reset_header(self):
        old_last, old_until = strategy._LAST_REQUEST, strategy._RATE_LIMIT_UNTIL
        response = Mock(status_code=429, headers={
            "x-ratelimit-reset": "1600", "Retry-After": "0"
        })
        response.raise_for_status.side_effect = strategy.requests.HTTPError(response=response)
        try:
            strategy._LAST_REQUEST = 0.0
            strategy._RATE_LIMIT_UNTIL = 0.0
            with patch.object(strategy._SESSION, "get", return_value=response), \\
                 patch.object(strategy, "_headers", return_value={}), \\
                 patch.object(strategy.time, "monotonic", return_value=100.0), \\
                 patch.object(strategy.time, "time", return_value=1000.0), \\
                 patch.object(strategy.time, "sleep") as sleep:
                with self.assertRaises(strategy.requests.HTTPError):
                    strategy._quote(strategy.SOL_MINT, strategy.USDC_MINT, strategy.LAMPORTS_PER_SOL)
                self.assertEqual(strategy._RATE_LIMIT_UNTIL, 700.0)
                sleep.assert_not_called()
        finally:
            strategy._LAST_REQUEST, strategy._RATE_LIMIT_UNTIL = old_last, old_until

    def test_safe_http_error_hint_classifies_jupiter_firewall_rate_limit(self):
        response = Mock(status_code=429, text="Too many requests")
        error = strategy.requests.HTTPError(response=response)
        self.assertEqual(strategy._safe_http_error_hint(error), "firewall_rate_limit")

    def test_safe_http_error_hint_classifies_api_gateway_limit(self):
        response = Mock(status_code=429, text="[API Gateway] Too many requests")
        error = strategy.requests.HTTPError(response=response)
        self.assertEqual(strategy._safe_http_error_hint(error), "api_gateway_rate_limit")

    def test_position_quote_is_cached_for_15_seconds(self):
        original = dict(strategy._POSITION_QUOTE_CACHE)
        position = {"mint": "mint", "token_amount_raw": "1000", "opened_at": "session-1"}
        quote = {"outAmount": "2000000", "routePlan": [{}]}
        try:
            strategy._POSITION_QUOTE_CACHE.update({"at": 0.0, "key": None, "quote": None})
            with patch.object(strategy, "_quote", return_value=quote) as request:
                self.assertEqual(strategy._position_quote(position), quote)
                self.assertEqual(strategy._position_quote(position), quote)
            request.assert_called_once_with("mint", strategy.SOL_MINT, 1000)
        finally:
            strategy._POSITION_QUOTE_CACHE.update(original)

    def test_allowlist_contains_only_established_swap_tokens(self):
        self.assertEqual([c["symbol"] for c in strategy.ESTABLISHED_COINS], ["cbBTC"])
        self.assertNotIn(strategy.SOL_MINT, [c["mint"] for c in strategy.ESTABLISHED_COINS])

    def test_candidate_requires_two_way_route_and_low_impact(self):
        sol_usd = {"outAmount": "1750000000", "routePlan": [{}]}
        buy = {"outAmount": "100000", "routePlan": [{}]}
        sell = {"outAmount": "2600000", "routePlan": [{}], "priceImpactPct": "0.001"}
        with patch.object(strategy, "_sol_usd_quote", return_value=sol_usd), patch.object(strategy, "_quote", side_effect=[buy, sell]) as quote:
            result = strategy._screen_coin(strategy.ESTABLISHED_COINS[0])
        self.assertIsNotNone(result)
        self.assertEqual(quote.call_count, 2)
        self.assertEqual(quote.call_args_list[0].args[2], 2_857_142)
        self.assertAlmostEqual(result["price_proxy"], 0.00005)

    def test_candidate_rejected_when_sell_route_missing(self):
        with patch.object(strategy, "_sol_usd_quote", return_value={"outAmount": "100000000", "routePlan": [{}]}), patch.object(strategy, "_quote", side_effect=[
            {"outAmount": "100000", "routePlan": [{}]},
            {"outAmount": "0", "routePlan": []},
        ]):
            self.assertIsNone(strategy._screen_coin(strategy.ESTABLISHED_COINS[0]))

    def test_live_execution_error_is_logged_as_candidate_skip(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": True, "ready": True}), \
                 patch.object(strategy.dynamic_coin_discovery, "discover_candidates", return_value=[]), \
                 patch.object(strategy, "get_live_position", return_value=None), \
                 patch.object(strategy, "_screen_coin", return_value={
                     "token_amount_raw": 1000, "entry_lamports": 10000000,
                     "roundtrip_loss_pct": 2.0, "price_proxy": 0.00001,
                 }), \
                 patch.object(strategy, "_momentum_confirmed", return_value=True), \
                 patch.object(strategy, "live_buy", side_effect=strategy.LiveExecutionError("wallet reserve check failed")):
                result = strategy.scan_once()
            self.assertFalse(result["entry"])
            self.assertFalse(result["position_open"])

    def test_paper_entry_uses_only_allowlist(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \
                 patch.object(strategy.dynamic_coin_discovery, "discover_candidates", return_value=[]), \
                 patch.object(strategy, "_rank_movement_candidates", return_value=[{**strategy.ESTABLISHED_COINS[0], "movement": {"score": 80, "decision": "WATCH"}, "chart_confirmed": True}]), \
                 patch.object(strategy, "_momentum_confirmed", return_value=True), \
                 patch.object(strategy, "_screen_coin", return_value={
                     "token_amount_raw": 1000, "entry_lamports": 1000000,
                     "roundtrip_loss_pct": 2.0, "price_proxy": 1.0,
                 }):
                result = strategy.scan_once()
            self.assertTrue(result["entry"])
            state = json.load(open(path, encoding="utf-8"))
            self.assertIn(state["position"]["mint"], [c["mint"] for c in strategy.ESTABLISHED_COINS])

    def test_fixed_take_profit_no_longer_triggers_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            mint = strategy.ESTABLISHED_COINS[0]["mint"]
            state = {
                "position": {"symbol": "cbBTC", "mint": mint,
                             "token_amount_raw": 1000, "entry_lamports": 1000000,
                             "live": False},
                "cursor": 0, "history": [],
                "chart_history": {mint: [
                    {"at": i * 5, "price": 10.0} for i in range(30)
                ]},
            }
            with open(path, "w", encoding="utf-8") as f:
                json.dump(state, f)
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \
                 patch.object(strategy, "_quote", return_value={"outAmount": "1001000", "routePlan": [{}]}), \
                 patch.object(strategy, "_sol_usd_quote", return_value={"outAmount": "100000000", "routePlan": [{}]}), \
                 patch.object(strategy, "_candle_bundle", return_value={"pool_address": "pool", "1m": {"signal": "HOLD"}, "5m": {"signal": "HOLD"}}):
                result = strategy.scan_once()
            self.assertTrue(result["position_open"])
            self.assertFalse(result["exit"])
            self.assertEqual(result["reason"], "holding")
            saved = json.load(open(path, encoding="utf-8"))
            self.assertIsNotNone(saved["position"])

    def test_fee_aware_profit_gate_includes_paper_entry_and_exit_fees(self):
        position = {"mint": "mint", "entry_lamports": 1_000_000, "live": False}
        below = strategy._net_profit_gate(position, 1_200_000, False)
        above = strategy._net_profit_gate(position, 1_202_000, False)
        self.assertFalse(below["eligible"])
        self.assertTrue(above["eligible"])
        self.assertEqual(below["entry_net_cashflow_lamports"], -1_100_000)
        self.assertEqual(below["projected_exit_net_lamports"], 1_100_000)

    def test_live_profit_gate_requires_confirmed_entry_cashflow(self):
        position = {"mint": "mint", "entry_lamports": 1_000_000, "live": True}
        with patch.object(strategy.live_adapter, "_state", return_value={
            "position": {"mint": "mint", "accounting_status": "pending"}
        }), patch.object(strategy.live_adapter, "reconcile_entry_accounting", return_value=False):
            result = strategy._net_profit_gate(position, 2_000_000, True)
        self.assertFalse(result["eligible"])
        self.assertEqual(result["reason"], "confirmed_entry_fee_accounting_unavailable")

    def test_live_profit_gate_uses_confirmed_net_entry_cashflow(self):
        position = {"mint": "mint", "entry_lamports": 1_000_000, "live": True}
        with patch.object(strategy.live_adapter, "_state", return_value={
            "position": {"mint": "mint", "accounting_status": "confirmed",
                         "entry_net_cashflow_lamports": -1_050_000}
        }):
            result = strategy._net_profit_gate(position, 1_180_000, True)
        self.assertTrue(result["eligible"])
        self.assertEqual(result["projected_net_profit_lamports"], 30_000)

    def test_chart_signal_waits_for_enough_history(self):
        result = strategy._chart_pattern_signal([1.0, 1.01, 1.02, 1.03])
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "building_chart_history")

    def test_chart_rhythm_detects_repeating_dip_and_rebound_cycle(self):
        prices = [100, 102, 105, 103, 100, 98, 100, 103, 106, 103,
                  100, 98, 101, 104, 107, 104, 101, 99, 102, 105,
                  108, 105, 102, 100, 103, 106, 109, 106, 103, 101]
        rhythm = strategy._chart_rhythm_features(prices)
        self.assertGreaterEqual(rhythm["swings"], 4)
        self.assertIsNotNone(rhythm["cycle_samples"])
        self.assertIsNotNone(rhythm["dip_pct"])
        self.assertIsNotNone(rhythm["rally_pct"])

    def test_chart_signal_includes_rhythm_context(self):
        result = strategy._chart_pattern_signal([1.0 + i * 0.001 for i in range(35)])
        self.assertIn("rhythm", result)
        self.assertIn("phase", result["rhythm"])

    def test_chart_pattern_detects_historical_upturn(self):
        import math
        returns = []
        for _ in range(10):
            returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
            returns += [0.003, 0.002, 0.002]
        returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
        prices = [1.0]
        for change in returns:
            prices.append(prices[-1] * math.exp(change))
        self.assertEqual(strategy._chart_pattern_signal(prices)["signal"], "BUY")

    def test_chart_pattern_detects_historical_downturn(self):
        import math
        returns = []
        for _ in range(10):
            returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
            returns += [-0.003, -0.002, -0.002]
        returns += [0.001, -0.001, 0.002, -0.001, 0.001, 0.001]
        prices = [1.0]
        for change in returns:
            prices.append(prices[-1] * math.exp(change))
        self.assertEqual(strategy._chart_pattern_signal(prices)["signal"], "SELL")

    def test_chart_history_samples_are_time_spaced(self):
        state = {}
        strategy._record_chart_price(state, "mint", 10.0, now=100)
        strategy._record_chart_price(state, "mint", 11.0, now=102)
        strategy._record_chart_price(state, "mint", 12.0, now=106)
        samples = state["chart_history"]["mint"]
        self.assertEqual([item["price"] for item in samples], [10.0, 12.0])


    def _mock_flow_response(self, payload, now=None, age="0"):
        now = datetime.now(timezone.utc) if now is None else datetime.fromtimestamp(now, timezone.utc)
        response = Mock()
        response.headers = {"Date": format_datetime(now, usegmt=True), "Age": age}
        response.json.return_value = payload
        response.raise_for_status.return_value = None
        return response

    def test_trade_flow_uses_actual_m5_transactions_from_liquid_cb_btc_usdc_pool(self):
        mint = strategy.ESTABLISHED_COINS[0]["mint"]
        payload = [{
            "chainId": "solana", "pairAddress": "pool-1",
            "baseToken": {"address": mint},
            "quoteToken": {"address": strategy.USDC_MINT},
            "liquidity": {"usd": 1_000_000},
            "txns": {"m5": {"buys": 8, "sells": 2}},
        }]
        now = datetime.now(timezone.utc).timestamp()
        response = self._mock_flow_response(payload, now=now)
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(mint, now=now)
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["buys_m5"], 8)
        self.assertEqual(result["sells_m5"], 2)
        self.assertEqual(result["pair_address"], "pool-1")

    def test_trade_flow_reverses_counts_when_cb_btc_is_quote_token(self):
        mint = strategy.ESTABLISHED_COINS[0]["mint"]
        payload = [{
            "chainId": "solana", "pairAddress": "pool-2",
            "baseToken": {"address": strategy.USDC_MINT},
            "quoteToken": {"address": mint},
            "liquidity": {"usd": 500_000},
            "txns": {"m5": {"buys": 1, "sells": 9}},
        }]
        now = datetime.now(timezone.utc).timestamp()
        response = self._mock_flow_response(payload, now=now)
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(mint, now=now)
        self.assertEqual(result["signal"], "BUY")
        self.assertEqual(result["buys_m5"], 9)
        self.assertEqual(result["sells_m5"], 1)

    def test_trade_flow_detects_sell_pressure(self):
        mint = strategy.ESTABLISHED_COINS[0]["mint"]
        payload = [{
            "chainId": "solana", "pairAddress": "pool-3",
            "baseToken": {"address": mint},
            "quoteToken": {"address": strategy.USDC_MINT},
            "liquidity": {"usd": 300_000},
            "txns": {"m5": {"buys": 2, "sells": 8}},
        }]
        now = datetime.now(timezone.utc).timestamp()
        response = self._mock_flow_response(payload, now=now)
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(mint, now=now)
        self.assertEqual(result["signal"], "SELL")

    def test_trade_flow_fails_closed_when_server_timestamp_is_missing(self):
        response = Mock()
        response.headers = {"Age": "0"}
        response.json.return_value = []
        response.raise_for_status.return_value = None
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(strategy.ESTABLISHED_COINS[0]["mint"])
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "market_flow_timestamp_missing")

    def test_trade_flow_fails_closed_when_response_is_stale(self):
        mint = strategy.ESTABLISHED_COINS[0]["mint"]
        now = datetime.now(timezone.utc).timestamp()
        old = datetime.fromtimestamp(now - 300, timezone.utc)
        response = self._mock_flow_response([], now=old.timestamp())
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(mint, now=now)
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "stale_market_flow_data")

    def test_trade_flow_fails_closed_for_low_liquidity_or_low_activity(self):
        mint = strategy.ESTABLISHED_COINS[0]["mint"]
        payload = [{
            "chainId": "solana", "pairAddress": "thin-pool",
            "baseToken": {"address": mint},
            "quoteToken": {"address": strategy.USDC_MINT},
            "liquidity": {"usd": 99_999},
            "txns": {"m5": {"buys": 20, "sells": 1}},
        }]
        now = datetime.now(timezone.utc).timestamp()
        response = self._mock_flow_response(payload, now=now)
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(mint, now=now)
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "no_liquid_cbbtc_usdc_pool")
        payload[0]["liquidity"]["usd"] = 500_000
        payload[0]["txns"]["m5"] = {"buys": 2, "sells": 2}
        response = self._mock_flow_response(payload, now=now)
        with patch.object(strategy._FLOW_SESSION, "get", return_value=response):
            result = strategy._trade_flow_signal(mint, now=now)
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "insufficient_recent_trade_count")

    def test_trade_flow_api_failure_fails_closed(self):
        with patch.object(strategy._FLOW_SESSION, "get", side_effect=strategy.requests.Timeout):
            result = strategy._trade_flow_signal(strategy.ESTABLISHED_COINS[0]["mint"])
        self.assertEqual(result["signal"], "HOLD")
        self.assertEqual(result["reason"], "market_flow_unavailable")



    def test_one_minute_buy_with_five_minute_hold_can_enter(self):
        state = {}
        bundle = {"pool_address": "pool", "1m": {"signal": "BUY"}, "5m": {"signal": "HOLD"},
                  "market_flow": {"signal": "BUY", "reason": "buy_transactions_dominant"},
                  "latest_1m_at": 100, "latest_5m_at": 100}
        with patch.object(strategy, "_candle_bundle", return_value=bundle), patch.object(strategy, "_save_state"):
            self.assertTrue(strategy._momentum_confirmed(state, strategy.ESTABLISHED_COINS[0]["mint"], 1.0, "pool"))

    def test_original_one_minute_buy_gate_does_not_require_market_flow(self):
        state = {}
        for flow in ({"signal": "HOLD", "reason": "market_flow_unavailable"},
                     {"signal": "SELL", "reason": "sell_transactions_dominant"},
                     {}):
            bundle = {"pool_address": "pool", "1m": {"signal": "BUY"},
                      "5m": {"signal": "HOLD"}, "market_flow": flow,
                      "latest_1m_at": 100, "latest_5m_at": 100}
            with patch.object(strategy, "_candle_bundle", return_value=bundle), patch.object(strategy, "_save_state"):
                self.assertTrue(strategy._momentum_confirmed(
                    state, strategy.ESTABLISHED_COINS[0]["mint"], 1.0, "pool"
                ))

    def test_two_of_three_independent_buy_signals_confirm_entry(self):
        for one, five, flow, expected in (
            ("BUY", "BUY", "HOLD", True),
            ("BUY", "HOLD", "BUY", True),
            ("HOLD", "BUY", "BUY", True),
            ("BUY", "HOLD", "HOLD", False),
            ("SELL", "BUY", "BUY", True),
            ("SELL", "SELL", "BUY", False),
        ):
            bundle = {"1m": {"signal": one}, "5m": {"signal": five},
                      "market_flow": {"signal": flow}}
            self.assertEqual(strategy._signal_votes(bundle)["BUY"] >= 2, expected)

    def test_single_strong_chart_buy_is_additive_entry_confirmation(self):
        strong = {"signal": "BUY", "matches": 5, "best_match_distance": 0.7,
                  "median_forward_return": 0.0035, "short_trend": 0.0005}
        regular = {"signal": "BUY", "matches": 5, "best_match_distance": 0.7,
                   "median_forward_return": 0.0018, "short_trend": 0.0005}
        bundle = {"1m": strong, "5m": {"signal": "HOLD"},
                  "market_flow": {"signal": "HOLD"}}
        confirmed, strong_timeframes, votes = strategy._buy_entry_confirmed(bundle)
        self.assertTrue(confirmed)
        self.assertEqual(strong_timeframes, ["1m"])
        self.assertEqual(votes["BUY"], 1)

        regular_only = {"1m": regular, "5m": {"signal": "HOLD"},
                        "market_flow": {"signal": "HOLD"}}
        confirmed, strong_timeframes, votes = strategy._buy_entry_confirmed(regular_only)
        # The ordinary 1m BUY still passes the original chart gate; it is
        # not classified as an additional strong-pattern confirmation.
        self.assertTrue(confirmed)
        self.assertEqual(strong_timeframes, [])
        self.assertEqual(votes["BUY"], 1)

    def test_two_regular_buy_votes_still_confirm_entry(self):
        regular = {"signal": "BUY", "matches": 5, "best_match_distance": 0.7,
                   "median_forward_return": 0.0018, "short_trend": 0.0005}
        bundle = {"1m": regular, "5m": {"signal": "BUY"},
                  "market_flow": {"signal": "HOLD"}}
        confirmed, strong_timeframes, votes = strategy._buy_entry_confirmed(bundle)
        self.assertTrue(confirmed)
        self.assertEqual(strong_timeframes, [])
        self.assertEqual(votes["BUY"], 2)

    def test_two_of_three_sell_signals_are_counted_for_exit(self):
        bundle = {"1m": {"signal": "SELL"}, "5m": {"signal": "HOLD"},
                  "market_flow": {"signal": "SELL"}}
        self.assertEqual(strategy._signal_votes(bundle)["SELL"], 2)

    def test_five_minute_sell_blocks_one_minute_buy(self):
        state = {}
        bundle = {"pool_address": "pool", "1m": {"signal": "BUY"}, "5m": {"signal": "SELL"},
                  "latest_1m_at": 100, "latest_5m_at": 100}
        with patch.object(strategy, "_candle_bundle", return_value=bundle), patch.object(strategy, "_save_state"):
            self.assertFalse(strategy._momentum_confirmed(state, strategy.ESTABLISHED_COINS[0]["mint"], 1.0, "pool"))

    def test_normal_exit_requires_bearish_one_and_five_minute_candles(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            mint = strategy.ESTABLISHED_COINS[0]["mint"]
            state = {"position": {"symbol": "cbBTC", "mint": mint, "token_amount_raw": 1000,
                                  "entry_lamports": 1_000_000, "live": False, "opened_at": 1,
                                  "pool_address": "pool"}, "cursor": 0, "history": []}
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            bundle = {"pool_address": "pool", "1m": {"signal": "SELL"}, "5m": {"signal": "SELL"},
                      "latest_1m_at": 100, "latest_5m_at": 100}
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), patch.object(strategy, "live_readiness", return_value={"enabled": False}), patch.object(strategy, "_quote", return_value={"outAmount": "1200000", "routePlan": [{}]}), patch.object(strategy, "_sol_usd_quote", return_value={"outAmount": "100000000", "routePlan": [{}]}), patch.object(strategy, "_candle_bundle", return_value=bundle), patch.object(strategy, "_net_profit_gate", return_value={"eligible": True, "projected_net_profit_lamports": 100_000}):
                result = strategy.scan_once()
            self.assertTrue(result["exit"])
            self.assertEqual(result["reason"], "1m_5m_bearish_reversal_net_profit")
    def test_emergency_stop_loss_overrides_missing_market_flow_and_profit_gate(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "state.json")
            mint = strategy.ESTABLISHED_COINS[0]["mint"]
            state = {
                "position": {"symbol": "cbBTC", "mint": mint,
                             "token_amount_raw": 1000, "entry_lamports": 1_000_000,
                             "live": False, "opened_at": 1},
                "cursor": 0, "history": [],
                "chart_history": {mint: [
                    {"at": i * 5, "price": 10.0} for i in range(30)
                ]},
            }
            with open(path, "w", encoding="utf-8") as handle:
                json.dump(state, handle)
            with patch.dict(os.environ, {"ESTABLISHED_COIN_STATE_PATH": path}), \
                 patch.object(strategy, "live_readiness", return_value={"enabled": False}), \
                 patch.object(strategy, "_quote", side_effect=[
                     {"outAmount": "800000", "routePlan": [{}]},
                     {"outAmount": "100000000", "routePlan": [{}]},
                 ]), \
                 patch.object(strategy, "_trade_flow_signal",
                              return_value={"signal": "HOLD", "reason": "market_flow_unavailable"}), \
                 patch.object(strategy, "_net_profit_gate",
                              return_value={"eligible": False, "reason": "fees_not_covered"}):
                result = strategy.scan_once()
            self.assertTrue(result["exit"])
            self.assertEqual(result["reason"], "emergency_stop_loss_15_percent")



    def test_trade_flow_snapshots_are_timestamped_and_rate_spaced(self):
        state = {}
        first = {"signal": "BUY", "reason": "buy_transactions_dominant",
                 "buys_m5": 8, "sells_m5": 2, "buy_ratio": 0.8}
        strategy._record_trade_flow(state, "mint", first, now=100)
        strategy._record_trade_flow(state, "mint", {"signal": "SELL"}, now=105)
        strategy._record_trade_flow(state, "mint", {"signal": "SELL"}, now=111)
        rows = state["trade_flow_history"]["mint"]
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[0]["signal"], "BUY")
        self.assertEqual(rows[0]["buys_m5"], 8)
        self.assertEqual(rows[1]["signal"], "SELL")
        self.assertEqual([row["at"] for row in rows], [100, 111])




if __name__ == "__main__":
    unittest.main()