import json
import os
import tempfile
import time
import unittest
from unittest.mock import patch

from solders.keypair import Keypair

import raydium_live


class RaydiumLiveSafetyTests(unittest.TestCase):
    def test_live_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            status = raydium_live.readiness()
        self.assertFalse(status["enabled"])
        self.assertFalse(status["ready"])
        self.assertEqual(status["mode"], "paper")

    def test_disabled_buy_never_loads_wallet_or_submits(self):
        with patch.dict(os.environ, {"RAYDIUM_LIVE_TRADING_ENABLED": "false"}, clear=True), \
             patch.object(raydium_live, "_wallet_keypair") as wallet, \
             patch.object(raydium_live.requests, "post") as post:
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "disabled"):
                raydium_live.buy("A" * 32, "buy:test")
        wallet.assert_not_called()
        post.assert_not_called()

    def test_live_readiness_requires_wallet_rpc_and_jupiter_key(self):
        with patch.dict(os.environ, {"RAYDIUM_LIVE_TRADING_ENABLED": "true"}, clear=True):
            status = raydium_live.readiness()
        self.assertFalse(status["ready"])
        self.assertIn("credentials", status["reason"].lower())

    def test_wallet_key_must_match_public_address(self):
        key = Keypair()
        with patch.dict(os.environ, {
            "RAYDIUM_WALLET_PRIVATE_KEY": str(key),
            "RAYDIUM_WALLET_ADDRESS": str(Keypair().pubkey()),
        }, clear=True):
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "does not match"):
                raydium_live._wallet_keypair()

    def test_wallet_key_alias_supports_existing_dedicated_wallet(self):
        key = Keypair()
        with patch.dict(os.environ, {
            "PUMP_FUN_WALLET_PRIVATE_KEY": str(key),
            "PUMP_FUN_WALLET_ADDRESS": str(key.pubkey()),
        }, clear=True):
            self.assertEqual(str(raydium_live._wallet_keypair().pubkey()), str(key.pubkey()))

    def test_native_launchlab_buy_uses_sdk_executor_only_when_enabled(self):
        with patch.dict(os.environ, {
            "RAYDIUM_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_CONFIRMATION": "I_UNDERSTAND_REAL_MONEY",
        }, clear=True), \
             patch.object(raydium_live, "launchlab_buy", return_value={
                 "status": "confirmed", "signature": "native-buy-signature",
             }) as native_buy:
            result = raydium_live.buy("A" * 32, "buy:test", pool_id="P" * 32)
        self.assertEqual(result["signature"], "native-buy-signature")
        native_buy.assert_called_once_with("A" * 32, "P" * 32, "buy:test")

    def test_native_launchlab_sell_uses_sdk_executor_only_when_enabled(self):
        with patch.dict(os.environ, {
            "RAYDIUM_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
        }, clear=True), \
             patch.object(raydium_live, "launchlab_sell", return_value={
                 "status": "confirmed", "signature": "native-sell-signature",
             }) as native_sell:
            result = raydium_live.sell("A" * 32, "sell:test", pool_id="P" * 32)
        self.assertEqual(result["signature"], "native-sell-signature")
        native_sell.assert_called_once_with("A" * 32, "P" * 32, "sell:test")

    def test_native_launchlab_live_requires_exact_confirmation_phrase(self):
        with patch.dict(os.environ, {
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_CONFIRMATION": "true",
        }, clear=True):
            self.assertFalse(raydium_live.launchlab_live_enabled())
        with patch.dict(os.environ, {
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_CONFIRMATION": "I_UNDERSTAND_REAL_MONEY",
        }, clear=True):
            self.assertTrue(raydium_live.launchlab_live_enabled())

    def test_native_launchlab_sell_remains_available_when_entry_switch_is_off(self):
        with patch.dict(os.environ, {
            "RAYDIUM_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "false",
        }, clear=True), \
             patch.object(raydium_live, "launchlab_sell", return_value={
                 "status": "confirmed", "signature": "native-exit-signature",
             }) as native_sell:
            result = raydium_live.sell("A" * 32, "sell:test", pool_id="P" * 32)
        self.assertEqual(result["signature"], "native-exit-signature")
        native_sell.assert_called_once_with("A" * 32, "P" * 32, "sell:test")

    def test_native_launchlab_execution_requires_separate_enable_flag(self):
        with patch.dict(os.environ, {
            "RAYDIUM_LIVE_TRADING_ENABLED": "true",
            "RAYDIUM_LAUNCHLAB_LIVE_ENABLED": "false",
        }, clear=True), \
             patch.object(raydium_live, "launchlab_buy") as native_buy:
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "not permitted"):
                raydium_live.buy("A" * 32, "buy:test", pool_id="P" * 32)
        native_buy.assert_not_called()

    def test_pending_transaction_blocks_future_live_trading(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "live.json")
            with open(path, "w", encoding="utf-8") as file:
                json.dump({"pending": {"signature": "pending"}}, file)
            with patch.object(raydium_live, "STATE_PATH", path):
                with self.assertRaisesRegex(raydium_live.LiveExecutionError, "unresolved"):
                    raydium_live._state()

    def test_rpc_429_sets_shared_cooldown_and_honors_retry_after(self):
        response = unittest.mock.Mock(status_code=429, headers={"Retry-After": "45"})
        response.raise_for_status.side_effect = raydium_live.requests.HTTPError(response=response)
        with patch.dict(os.environ, {"SOLANA_RPC_URL": "https://rpc.example"}), \
             patch.object(raydium_live, "_RPC_RATE_LIMIT_UNTIL", 0.0), \
             patch.object(raydium_live, "_RPC_RATE_LIMIT_BACKOFF_SECONDS", 30.0), \
             patch.object(raydium_live.requests, "post", return_value=response), \
             patch.object(raydium_live.time, "monotonic", return_value=100.0):
            with self.assertRaises(raydium_live.requests.HTTPError):
                raydium_live._rpc("getBalance", ["wallet"])
            self.assertEqual(raydium_live._RPC_RATE_LIMIT_UNTIL, 145.0)
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "cooldown"):
                raydium_live._rpc("getBalance", ["wallet"])
            raydium_live.requests.post.assert_called_once()

    def test_rpc_honors_configured_minimum_request_interval(self):
        response = unittest.mock.Mock(status_code=200)
        response.json.return_value = {"result": {"value": 1}}
        with patch.dict(os.environ, {
            "SOLANA_RPC_URL": "https://rpc.example",
            "RAYDIUM_RPC_MIN_INTERVAL_MS": "250",
        }), \
             patch.object(raydium_live, "_RPC_LAST_REQUEST_AT", 0.0), \
             patch.object(raydium_live, "_RPC_RATE_LIMIT_UNTIL", 0.0), \
             patch.object(raydium_live.time, "monotonic",
                          side_effect=[100.0, 100.0, 100.25]), \
             patch.object(raydium_live.time, "sleep") as sleep, \
             patch.object(raydium_live.requests, "post", return_value=response) as post:
            raydium_live._rpc("getBalance", ["wallet"])
            raydium_live._rpc("getBalance", ["wallet"])
        sleep.assert_called_once_with(0.25)
        self.assertEqual(post.call_count, 2)

    def test_rpc_cooldown_suppresses_requests_until_window_expires(self):
        with patch.dict(os.environ, {"SOLANA_RPC_URL": "https://rpc.example"}), \
             patch.object(raydium_live, "_RPC_RATE_LIMIT_UNTIL", 200.0), \
             patch.object(raydium_live.time, "monotonic", return_value=150.0), \
             patch.object(raydium_live.requests, "post") as post:
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "cooldown"):
                raydium_live._rpc("getTokenAccountsByOwner", ["wallet", {}, {}])
            post.assert_not_called()

    def test_hard_caps_are_preserved(self):
        self.assertEqual(raydium_live.MAX_TRADE_USD, 3.00)
        self.assertEqual(raydium_live.MAX_DAILY_SPEND_SOL, 0.10)
        self.assertEqual(raydium_live.SOL_FEE_RESERVE, 0.02)


    def test_dynamic_established_mint_requires_fresh_metrics_verified_allowlist(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "allowlist.json")
            payload = {"observed_at": time.time(), "candidates": [{
                "mint": "A" * 32, "pair_address": "P" * 32, "pool_age_days": 45,
                "market_cap_usd": 1_000_000, "liquidity_usd": 200_000,
                "volume_1h_usd": 50_000,
            }]}
            with open(path, "w", encoding="utf-8") as file:
                json.dump(payload, file)
            with patch.object(raydium_live, "DYNAMIC_ALLOWLIST_PATH", path):
                self.assertTrue(raydium_live._is_tradable_mint("A" * 32))
                self.assertTrue(raydium_live._is_jupiter_mint("A" * 32))

    def test_dynamic_established_mint_fails_closed_when_allowlist_is_stale(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "allowlist.json")
            payload = {"observed_at": time.time() - 600, "candidates": [{
                "mint": "A" * 32, "pair_address": "P" * 32, "pool_age_days": 45,
                "market_cap_usd": 1_000_000, "liquidity_usd": 200_000,
                "volume_1h_usd": 50_000,
            }]}
            with open(path, "w", encoding="utf-8") as file:
                json.dump(payload, file)
            with patch.object(raydium_live, "DYNAMIC_ALLOWLIST_PATH", path):
                self.assertFalse(raydium_live._is_tradable_mint("A" * 32))

    def test_dynamic_established_mint_fails_closed_below_market_thresholds(self):
        with tempfile.TemporaryDirectory() as folder:
            path = os.path.join(folder, "allowlist.json")
            payload = {"observed_at": time.time(), "candidates": [{
                "mint": "A" * 32, "pair_address": "P" * 32, "pool_age_days": 45,
                "market_cap_usd": 100_000, "liquidity_usd": 200_000,
                "volume_1h_usd": 50_000,
            }]}
            with open(path, "w", encoding="utf-8") as file:
                json.dump(payload, file)
            with patch.object(raydium_live, "DYNAMIC_ALLOWLIST_PATH", path):
                self.assertFalse(raydium_live._is_tradable_mint("A" * 32))

    def test_transaction_accounting_uses_actual_wallet_delta_and_fee(self):
        tx = {
            "slot": 123, "blockTime": 456,
            "transaction": {"message": {"accountKeys": ["wallet", "token"]}},
            "meta": {
                "err": None, "fee": 5000,
                "preBalances": [1_000_000_000, 0],
                "postBalances": [799_995_000, 1],
                "preTokenBalances": [],
                "postTokenBalances": [{
                    "owner": "wallet", "mint": "mint",
                    "uiTokenAmount": {"amount": "2500"},
                }],
            },
        }
        with patch.object(raydium_live, "_rpc", return_value=tx):
            row = raydium_live._transaction_accounting("sig", "wallet", "mint", "buy")
        self.assertEqual(row["wallet_sol_delta_lamports"], -200_005_000)
        self.assertEqual(row["network_fee_lamports"], 5000)
        self.assertEqual(row["token_delta_raw"], "2500")
        self.assertEqual(row["net_cashflow_lamports"], -200_005_000)

    def test_sell_accounting_records_net_proceeds_after_fee(self):
        tx = {
            "transaction": {"message": {"accountKeys": ["wallet"]}},
            "meta": {
                "err": None, "fee": 7000,
                "preBalances": [700_000_000], "postBalances": [899_993_000],
                "preTokenBalances": [{
                    "owner": "wallet", "mint": "mint",
                    "uiTokenAmount": {"amount": "500"},
                }],
                "postTokenBalances": [],
            },
        }
        with patch.object(raydium_live, "_rpc", return_value=tx):
            row = raydium_live._transaction_accounting("sell-sig", "wallet", "mint", "sell")
        self.assertEqual(row["wallet_sol_delta_lamports"], 199_993_000)
        self.assertEqual(row["network_fee_lamports"], 7000)
        self.assertEqual(row["token_delta_raw"], "-500")

    def test_missing_transaction_metadata_fails_closed(self):
        with patch.object(raydium_live, "_rpc", return_value=None):
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "metadata unavailable"):
                raydium_live._transaction_accounting("sig", "wallet", "mint", "buy")

    def test_failed_transaction_is_not_counted_as_trade(self):
        tx = {
            "transaction": {"message": {"accountKeys": ["wallet"]}},
            "meta": {"err": {"InstructionError": [0, "Custom"]}, "fee": 5000,
                     "preBalances": [100], "postBalances": [95],
                     "preTokenBalances": [], "postTokenBalances": []},
        }
        with patch.object(raydium_live, "_rpc", return_value=tx):
            with self.assertRaisesRegex(raydium_live.LiveExecutionError, "on-chain failure"):
                raydium_live._transaction_accounting("failed", "wallet", "mint", "buy")

    def test_existing_ledger_buy_is_reverified_and_attached_to_matching_position(self):
        signature = "confirmed-buy-signature"
        position = {"mint": "mint", "entry_signature": signature,
                    "accounting_status": "pending"}
        state = {"position": position, "transaction_ledger": [{
            "signature": signature, "side": "buy", "accounting_status": "confirmed",
            "net_cashflow_lamports": -200_005_000, "network_fee_lamports": 5000,
            "token_delta_raw": "2500",
        }]}
        verified = dict(state["transaction_ledger"][0])
        with patch.object(raydium_live, "_transaction_accounting", return_value=verified) as rpc:
            raydium_live.record_confirmed_transaction(state, signature, "wallet", "mint", "buy")
        rpc.assert_called_once_with(signature, "wallet", "mint", "buy")
        self.assertEqual(position["entry_net_cashflow_lamports"], -200_005_000)
        self.assertEqual(position["entry_network_fee_lamports"], 5000)
        self.assertEqual(position["accounting_status"], "confirmed")
        self.assertEqual(len(state["transaction_ledger"]), 1)

    def test_buy_accounting_never_attaches_to_different_entry_signature(self):
        state = {"position": {"mint": "mint", "entry_signature": "other-buy",
                              "accounting_status": "pending"}}
        verified = {"signature": "buy", "side": "buy", "accounting_status": "confirmed",
                    "net_cashflow_lamports": -100, "network_fee_lamports": 5,
                    "token_delta_raw": "10"}
        with patch.object(raydium_live, "_transaction_accounting", return_value=verified):
            raydium_live.record_confirmed_transaction(state, "buy", "wallet", "mint", "buy")
        self.assertNotIn("entry_net_cashflow_lamports", state["position"])
        self.assertEqual(state["position"]["accounting_status"], "pending")

    def test_round_trip_profit_uses_net_wallet_cashflows_without_double_counting_fee(self):
        state = {"position": {"mint": "mint"}}
        buy_row = {
            "signature": "buy", "side": "buy", "net_cashflow_lamports": -200_005_000,
            "wallet_sol_delta_lamports": -200_005_000, "network_fee_lamports": 5000,
        }
        sell_row = {
            "signature": "sell", "side": "sell", "net_cashflow_lamports": 240_000_000,
            "wallet_sol_delta_lamports": 240_000_000, "network_fee_lamports": 7000,
        }
        state["transaction_ledger"] = [buy_row]
        state["position"].update({
            "entry_net_cashflow_lamports": buy_row["net_cashflow_lamports"],
            "entry_network_fee_lamports": buy_row["network_fee_lamports"],
        })
        with patch.object(raydium_live, "_transaction_accounting", return_value=sell_row):
            raydium_live.record_confirmed_transaction(state, "sell", "wallet", "mint", "sell")
        self.assertEqual(state["position"]["net_profit_lamports"], 39_995_000)
        self.assertEqual(state["realized_trades"][-1]["net_profit_lamports"], 39_995_000)
        self.assertEqual(state["realized_trades"][-1]["buy_network_fee_lamports"], 5000)
        self.assertEqual(state["realized_trades"][-1]["sell_network_fee_lamports"], 7000)


if __name__ == "__main__":
    unittest.main()
