import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

import requests
import raydium_jupiter


class RaydiumJupiterTests(unittest.TestCase):
    def test_launch_feed_uses_documented_newest_query(self):
        with patch.object(raydium_jupiter._SESSION, "get") as get:
            response = get.return_value
            response.json.return_value = {
                "success": True,
                "data": {"rows": [{"mint": "A" * 32, "createAt": int(time.time())}]},
            }
            rows = raydium_jupiter.fetch_latest_launches(limit=25)
        self.assertEqual(len(rows), 1)
        params = get.call_args.kwargs["params"]
        self.assertEqual(params["platformId"], "PlatformWhiteList")
        self.assertEqual(params["sort"], "new")
        self.assertEqual(params["size"], 25)
        self.assertEqual(params["mintType"], "default")
        self.assertEqual(params["includeNsfw"], "false")

    def test_quote_request_is_quote_only_without_taker(self):
        with patch.dict(os.environ, {"JUPITER_API_KEY": "test-key"}), \
             patch.object(raydium_jupiter._SESSION, "get") as get:
            response = get.return_value
            response.json.return_value = {
                "outAmount": "12345",
                "routePlan": [{"swapInfo": {"label": "Raydium"}}],
            }
            quote = raydium_jupiter.jupiter_quote(
                raydium_jupiter.SOL_MINT, "A" * 32, 1000000
            )
            self.assertEqual(quote["outAmount"], "12345")
            params = get.call_args.kwargs["params"]
            self.assertNotIn("taker", params)
            self.assertEqual(get.call_args.args[0], raydium_jupiter.JUPITER_ORDER_URL)

    def test_sellability_requires_both_buy_and_sell_quotes(self):
        buy = {"outAmount": "500000", "routePlan": [{"swapInfo": {}}]}
        sell = {"outAmount": "900000", "routePlan": [{"swapInfo": {}}],
                "priceImpactPct": "0.002"}
        with patch.dict(os.environ, {"JUPITER_API_KEY": "test-key"}), \
             patch.object(raydium_jupiter, "jupiter_quote", side_effect=[buy, sell]) as quote:
            result = raydium_jupiter.screen_sellability("A" * 32, 0.001)
        self.assertTrue(result["sellable"])
        self.assertEqual(quote.call_count, 2)
        self.assertEqual(quote.call_args_list[1].args[0], "A" * 32)
        self.assertEqual(quote.call_args_list[1].args[1], raydium_jupiter.SOL_MINT)

    def test_missing_sell_route_rejects_candidate(self):
        buy = {"outAmount": "500000", "routePlan": [{"swapInfo": {}}]}
        sell = {"outAmount": "0", "routePlan": []}
        with patch.dict(os.environ, {"JUPITER_API_KEY": "test-key"}), \
             patch.object(raydium_jupiter, "jupiter_quote", side_effect=[buy, sell]):
            result = raydium_jupiter.screen_sellability("A" * 32)
        self.assertFalse(result["sellable"])
        self.assertEqual(result["reason"], "no_sell_route")

    def test_quote_failure_fails_closed(self):
        with patch.dict(os.environ, {"JUPITER_API_KEY": "test-key"}), \
             patch.object(raydium_jupiter, "jupiter_quote", side_effect=requests.ConnectionError("no route")):
            result = raydium_jupiter.screen_sellability("A" * 32)
        self.assertFalse(result["sellable"])
        self.assertEqual(result["reason"], "quote_unavailable")

    def test_jupiter_quote_allows_keyless_mode(self):
        with patch.dict(os.environ, {}, clear=True), \
             patch.object(raydium_jupiter._SESSION, "get") as get:
            response = get.return_value
            response.json.return_value = {
                "outAmount": "12345",
                "routePlan": [{"swapInfo": {}}],
            }
            result = raydium_jupiter.jupiter_quote(
                raydium_jupiter.SOL_MINT, "A" * 32, 1000000
            )
        self.assertEqual(result["outAmount"], "12345")
        self.assertNotIn("x-api-key", get.call_args.kwargs["headers"])
        self.assertNotIn("taker", get.call_args.kwargs["params"])

    def test_invalid_mint_is_rejected_without_api_call(self):
        with patch.object(raydium_jupiter, "jupiter_quote") as quote:
            result = raydium_jupiter.screen_sellability("bad")
        self.assertFalse(result["sellable"])
        quote.assert_not_called()

    def test_new_launch_opens_one_paper_position(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "paper.json")
            with patch.dict(os.environ, {"RAYDIUM_PAPER_STATE_PATH": path}):
                with patch.object(raydium_jupiter, "fetch_latest_launches", return_value=[{
                    "mint": "A" * 32, "creator": "creator-wallet", "poolId": "pool-1",
                    "symbol": "TEST", "createAt": int(time.time()),
                }]), patch.object(raydium_jupiter, "screen_sellability", return_value={
                    "sellable": True, "expected_token_amount": 1234,
                    "buy_amount_lamports": 1000000,
                }):
                    result = raydium_jupiter.scan_once()
                self.assertTrue(result["position_open"])
                state = json.loads(open(path, encoding="utf-8").read())
                self.assertEqual(state["position"]["mint"], "A" * 32)
                self.assertEqual(state["position"]["token_amount_raw"], 1234)

    def test_live_entry_records_confirmed_live_fill_values(self):
        import raydium_live
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "paper.json")
            env = {"RAYDIUM_PAPER_STATE_PATH": path}
            with patch.dict(os.environ, env), \
                 patch.object(raydium_jupiter, "fetch_latest_launches", return_value=[{
                     "mint": "B" * 32, "creator": "creator-wallet", "poolId": "pool-live",
                     "symbol": "LIVE", "createAt": int(time.time()),
                 }]), \
                 patch.object(raydium_jupiter, "screen_sellability", return_value={
                     "sellable": True, "expected_token_amount": 123,
                     "buy_amount_lamports": 1000000,
                 }), \
                 patch.object(raydium_live, "readiness", return_value={"enabled": True, "ready": True}), \
                 patch.object(raydium_live, "get_position", return_value=None), \
                 patch.object(raydium_live, "buy", return_value={
                     "entry_sol": 0.01, "token_amount_raw": "9876", "signature": "live-buy-signature",
                 }) as live_buy:
                result = raydium_jupiter.scan_once()
            self.assertTrue(result["entry"])
            live_buy.assert_called_once_with("B" * 32, "buy:" + "B" * 32)
            with open(path, encoding="utf-8") as file:
                state = json.load(file)
            self.assertTrue(state["position"]["live"])
            self.assertEqual(state["position"]["entry_lamports"], 10000000)
            self.assertEqual(state["position"]["token_amount_raw"], 9876)
            self.assertEqual(state["position"]["live_entry_signature"], "live-buy-signature")

    def test_native_launchlab_live_entry_uses_pool_id_when_separate_flag_enabled(self):
        import raydium_live
        with patch.dict(os.environ, {
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_CONFIRMATION": "I_UNDERSTAND_REAL_MONEY",
        }), \
             patch.object(raydium_live, "readiness", return_value={"enabled": True, "ready": True}), \
             patch.object(raydium_live, "get_position", return_value=None), \
             patch.object(raydium_jupiter, "fetch_latest_launches", return_value=[{
                 "mint": "B" * 32, "creator": "creator-wallet", "poolId": "P" * 32,
                 "symbol": "LIVE", "createAt": int(time.time()),
             }]), \
             patch.object(raydium_jupiter, "screen_sellability", return_value={
                 "sellable": True, "expected_token_amount": 123,
                 "buy_amount_lamports": 1000000,
                 "execution_route": "raydium_launchlab_quote_only",
             }), \
             patch.object(raydium_live, "buy", return_value={
                 "entry_sol": 0.01, "token_amount_raw": "9876",
                 "signature": "native-buy-signature",
             }) as live_buy, \
             patch.object(raydium_jupiter, "_save_state"):
            result = raydium_jupiter.scan_once()
        self.assertTrue(result["entry"])
        live_buy.assert_called_once_with("B" * 32, "buy:" + "B" * 32, pool_id="P" * 32)

    def test_native_launchlab_live_entry_stays_blocked_when_separate_flag_off(self):
        import raydium_live
        with patch.dict(os.environ, {"RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "false"}), \
             patch.object(raydium_live, "readiness", return_value={"enabled": True, "ready": True}), \
             patch.object(raydium_live, "get_position", return_value=None), \
             patch.object(raydium_jupiter, "fetch_latest_launches", return_value=[{
                 "mint": "C" * 32, "creator": "creator-wallet", "poolId": "Q" * 32,
                 "symbol": "BLOCK", "createAt": int(time.time()),
             }]), \
             patch.object(raydium_jupiter, "screen_sellability", return_value={
                 "sellable": True, "expected_token_amount": 123,
                 "buy_amount_lamports": 1000000,
                 "execution_route": "raydium_launchlab_quote_only",
             }), \
             patch.object(raydium_live, "buy") as live_buy:
            result = raydium_jupiter.scan_once()
        self.assertTrue(result["live_blocked"])
        self.assertEqual(result["reason"], "launchlab_live_executor_disabled")
        live_buy.assert_not_called()

    def _write_position(self, path, opened_at):
        state = {
            "seen_mints": [],
            "position": {
                "mint": "A" * 32, "pool_id": "pool-1", "creator": "creator-wallet",
                "symbol": "TEST", "token_amount_raw": 1234,
                "entry_lamports": 1000000, "opened_at": opened_at,
            },
            "history": [],
        }
        with open(path, "w", encoding="utf-8") as file:
            json.dump(state, file)

    def test_creator_sell_triggers_full_paper_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "paper.json")
            self._write_position(path, int(time.time()) - 30)
            with patch.dict(os.environ, {"RAYDIUM_PAPER_STATE_PATH": path}), \
                 patch.object(raydium_jupiter, "fetch_trade_history", return_value=[{
                     "owner": "creator-wallet", "side": "sell", "blockTime": int(time.time()),
                 }]), patch.object(raydium_jupiter, "jupiter_quote", return_value={
                     "outAmount": "950000", "routePlan": [{"swapInfo": {}}],
                 }):
                result = raydium_jupiter.scan_once()
            self.assertEqual(result["reason"], "creator_sell")
            state = json.loads(open(path, encoding="utf-8").read())
            self.assertIsNone(state["position"])
            self.assertEqual(state["history"][-1]["exit_reason"], "creator_sell")
            self.assertEqual(state["history"][-1]["pnl_lamports"], -50000)

    def test_one_percent_profit_triggers_full_paper_exit(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "paper.json")
            self._write_position(path, int(time.time()) - 30)
            with patch.dict(os.environ, {"RAYDIUM_PAPER_STATE_PATH": path}), \
                 patch.object(raydium_jupiter, "fetch_trade_history", return_value=[]), \
                 patch.object(raydium_jupiter, "jupiter_quote", return_value={
                     "outAmount": "1500000", "routePlan": [{"swapInfo": {}}],
                 }):
                result = raydium_jupiter.scan_once()
            self.assertEqual(result["reason"], "take_profit_1_percent")
            state = json.loads(open(path, encoding="utf-8").read())
            self.assertIsNone(state["position"])
            self.assertEqual(state["history"][-1]["exit_reason"], "take_profit_1_percent")

    def test_open_position_blocks_new_entries_when_sell_quote_missing(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "paper.json")
            self._write_position(path, int(time.time()) - 30)
            import raydium_live
            with patch.dict(os.environ, {"RAYDIUM_PAPER_STATE_PATH": path}), \
                 patch.object(raydium_live, "_sol_usd", return_value=150.0), \
                 patch.object(raydium_jupiter, "fetch_trade_history", return_value=[]), \
                 patch.object(raydium_jupiter, "jupiter_quote", return_value={
                     "outAmount": "0", "routePlan": [],
                 }), patch.object(raydium_jupiter, "fetch_latest_launches") as launches:
                result = raydium_jupiter.scan_once()
            self.assertTrue(result["position_open"])
            self.assertFalse(result["exit"])
            launches.assert_not_called()


if __name__ == "__main__":
    unittest.main()
