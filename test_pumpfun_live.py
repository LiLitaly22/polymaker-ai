import json
import os
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import Mock, patch

import pumpfun_live


MINT = "So11111111111111111111111111111111111111112"


class PumpFunLiveSafetyTests(unittest.TestCase):
    def test_live_buy_cap_is_two_dollars(self):
        self.assertEqual(pumpfun_live.MAX_TRADE_USD, 2.0)
        self.assertEqual(pumpfun_live.execute_trade.__kwdefaults__["max_trade_usd"], 2.0)

    def test_live_mode_is_disabled_by_default(self):
        with patch.dict(os.environ, {}, clear=True):
            self.assertFalse(pumpfun_live._enabled())

    def test_disabled_mode_never_submits(self):
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "false"}, clear=True):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "disabled"):
                pumpfun_live.execute_trade(
                    action="buy", mint=MINT, amount=0.01,
                    denominated_in_sol=True, idempotency_key="test-buy"
                )

    def test_rejects_unsupported_action_before_wallet_access(self):
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "true"}, clear=True):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "Only buy and sell"):
                pumpfun_live.execute_trade(
                    action="swap", mint=MINT, amount=0.01,
                    denominated_in_sol=True, idempotency_key="test-swap"
                )

    def test_rejects_non_full_position_sell(self):
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "true"}, clear=True):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "100%"):
                pumpfun_live.execute_trade(
                    action="sell", mint=MINT, amount="50%",
                    denominated_in_sol=False, idempotency_key="test-sell"
                )

    def _run_buy_preflight(self, *, sol_usd=100.0, balance=1.0, spent_sol=0.0,
                           pending=None):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        state_path = str(Path(temp.name) / "live-state.json")
        state = {
            "day": datetime.now(timezone.utc).date().isoformat(),
            "spent_sol": spent_sol,
            "pending": pending or {},
            "completed": [],
        }
        Path(state_path).write_text(json.dumps(state), encoding="utf-8")
        with patch.dict(os.environ, {"PUMP_FUN_LIVE_TRADING_ENABLED": "true"}, clear=True), \
             patch.object(pumpfun_live, "STATE_PATH", state_path), \
             patch.object(pumpfun_live, "_load_keypair",
                          return_value=Mock(pubkey=lambda: "test-wallet")), \
             patch.object(pumpfun_live, "_sol_usd", return_value=sol_usd), \
             patch.object(pumpfun_live, "_wallet_balance_sol", return_value=balance), \
             patch.object(pumpfun_live, "_preflight_mint", return_value=None), \
             patch.object(pumpfun_live.requests, "post") as portal_post, \
             patch.object(pumpfun_live, "_rpc") as rpc:
            with self.assertRaises(pumpfun_live.LiveTradingError):
                pumpfun_live.execute_trade(
                    action="buy", mint=MINT, amount=0.01,
                    denominated_in_sol=True, idempotency_key="test-preflight"
                )
            portal_post.assert_not_called()
            rpc.assert_not_called()

    def test_runtime_usd_cap_blocks_buy_before_any_submission(self):
        self._run_buy_preflight(sol_usd=250.0, balance=1.0)

    def test_fee_reserve_blocks_buy_before_any_submission(self):
        self._run_buy_preflight(sol_usd=100.0, balance=0.029)

    def test_daily_spend_cap_blocks_buy_before_any_submission(self):
        self._run_buy_preflight(sol_usd=100.0, balance=1.0, spent_sol=0.099)

    def test_unresolved_pending_order_blocks_buy_before_any_submission(self):
        self._run_buy_preflight(sol_usd=100.0, balance=1.0, pending={"prior": {"action": "buy"}})



    def test_preflight_rejects_missing_mint(self):
        with patch.object(pumpfun_live, "_rpc", return_value={"value": None}):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "does not exist"):
                pumpfun_live._preflight_mint(MINT)

    def test_preflight_rejects_token_2022_until_extensions_are_supported(self):
        with patch.object(pumpfun_live, "_rpc", return_value={
            "value": {"owner": "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb",
                      "data": {"parsed": {"info": {"isInitialized": True,
                                                   "freezeAuthority": None,
                                                   "decimals": 6}}}}
        }):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "Unsupported token program"):
                pumpfun_live._preflight_mint(MINT)

    def test_preflight_rejects_freeze_authority(self):
        with patch.object(pumpfun_live, "_rpc", return_value={
            "value": {"owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                      "data": {"parsed": {"info": {"isInitialized": True,
                                                   "freezeAuthority": "authority",
                                                   "decimals": 6}}}}
        }):
            with self.assertRaisesRegex(pumpfun_live.LiveTradingError, "freeze authority"):
                pumpfun_live._preflight_mint(MINT)

    def test_preflight_accepts_initialized_classic_spl_mint_without_freeze_authority(self):
        with patch.object(pumpfun_live, "_rpc", return_value={
            "value": {"owner": "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA",
                      "data": {"parsed": {"info": {"isInitialized": True,
                                                   "freezeAuthority": None,
                                                   "decimals": 6}}}}
        }):
            pumpfun_live._preflight_mint(MINT)

    def test_token_balance_reader_sums_confirmed_accounts(self):
        with patch.object(pumpfun_live, "_rpc", return_value={"value": [
            {"account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": "12"}}}}}},
            {"account": {"data": {"parsed": {"info": {"tokenAmount": {"amount": "30"}}}}}},
        ]}):
            self.assertEqual(pumpfun_live._token_amount_raw("wallet", MINT), 42)

    def test_token_balance_reader_returns_zero_when_no_accounts(self):
        with patch.object(pumpfun_live, "_rpc", return_value={"value": []}):
            self.assertEqual(pumpfun_live._token_amount_raw("wallet", MINT), 0)

if __name__ == "__main__":
    unittest.main()
