import json
import tempfile
import unittest
from pathlib import Path

from solana_reconcile import ReconciliationError, reconcile_position, _has_program_instruction


OWNER = "9xQ4b1rV7FdKe6zSNtxcoNyeNZCxWU9ZLMjakuQoAfnu"
MINT = "So11111111111111111111111111111111111111112"
PROGRAM_ID = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
BUY_SIG = "B" * 64
SELL_SIG = "S" * 64


class FakeResponse:
    def __init__(self, payload):
        self.payload = payload

    def raise_for_status(self):
        return None

    def json(self):
        return self.payload


class FakeSession:
    def __init__(self, responses):
        self.responses = list(responses)
        self.calls = []

    def post(self, url, json, timeout):
        self.calls.append(json)
        method = json["method"]
        value = self.responses.pop(0)
        if isinstance(value, Exception):
            raise value
        return FakeResponse({"result": value})


class ReconcileTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.strategy_path = str(Path(self.temp.name) / "strategy.json")
        self.execution_path = str(Path(self.temp.name) / "execution.json")
        self.env = {
            "SOLANA_RPC_URL": "https://rpc.invalid",
            "PUMP_FUN_WALLET_ADDRESS": OWNER,
            "PUMP_FUN_PROGRAM_ID": PROGRAM_ID,
            "PUMP_FUN_LIVE_STRATEGY_STATE_PATH": self.strategy_path,
            "PUMP_FUN_LIVE_STATE_PATH": self.execution_path,
        }
        Path(self.strategy_path).write_text(json.dumps({
            "position": {"mint": MINT, "buy_signature": BUY_SIG,
                         "entry_time": "2026-12-01T00:00:00+00:00"},
            "pending": None,
        }))
        Path(self.execution_path).write_text(json.dumps({"pending": {}}))

    def tearDown(self):
        self.temp.cleanup()

    def test_program_invocation_without_sell_instruction_is_not_a_sell(self):
        tx = {"transaction": {"message": {"instructions": [
            {"programId": PROGRAM_ID, "accounts": [MINT], "data": "An6UebxCZd"}
        ]}}}
        self.assertFalse(_has_program_instruction(tx, PROGRAM_ID, MINT))

    def test_compiled_pumpfun_sell_discriminator_is_recognized(self):
        tx = {"transaction": {"message": {"instructions": [
            {"programId": PROGRAM_ID, "accounts": [MINT], "data": "9gVynCQsA1A"}
        ]}}}
        self.assertTrue(_has_program_instruction(tx, PROGRAM_ID, MINT))

    def test_other_program_sell_like_instruction_is_not_accepted(self):
        tx = {"transaction": {"message": {"instructions": [
            {"programId": "11111111111111111111111111111111", "accounts": [MINT],
             "parsed": {"type": "sell", "info": {}}}
        ]}}}
        self.assertFalse(_has_program_instruction(tx, PROGRAM_ID, MINT))

    def test_sell_for_different_mint_is_not_accepted(self):
        tx = {"transaction": {"message": {"instructions": [
            {"programId": PROGRAM_ID, "accounts": ["EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"],
             "data": "9gVynCQsA1A"}
        ]}}}
        self.assertFalse(_has_program_instruction(tx, PROGRAM_ID, MINT))

    def test_missing_https_rpc_fails_closed_without_request(self):
        session = FakeSession([])
        env = dict(self.env, SOLANA_RPC_URL="http://rpc.invalid")
        with self.assertRaises(ReconciliationError):
            reconcile_position(session=session, env=env)
        self.assertEqual(session.calls, [])

    def test_invalid_owner_fails_closed(self):
        with self.assertRaises(ReconciliationError):
            reconcile_position(session=FakeSession([]),
                               env=dict(self.env, PUMP_FUN_WALLET_ADDRESS="bad"))

    def test_no_recorded_position_does_not_call_rpc(self):
        Path(self.strategy_path).write_text(json.dumps({"position": None}))
        session = FakeSession([])
        result = reconcile_position(session=session, env=self.env)
        self.assertFalse(result["position_recorded_open"])
        self.assertFalse(result["state_mutated"])
        self.assertEqual(session.calls, [])

    def test_nonzero_token_balance_never_reports_exit(self):
        session = FakeSession([
            {"value": [{"account": {"data": {"parsed": {"info": {
                "tokenAmount": {"amount": "10"}}}}}}]},
            [],
            None,
        ])
        result = reconcile_position(session=session, env=self.env)
        self.assertTrue(result["current_token_balance_nonzero"])
        self.assertFalse(result["confirmed_exit"])
        self.assertFalse(result["state_mutated"])

    def test_zero_balance_without_confirmed_sell_never_reports_exit(self):
        tx_buy = {"meta": {
            "err": None, "fee": 5000,
            "preTokenBalances": [],
            "postTokenBalances": [{"owner": OWNER, "mint": MINT,
                                   "uiTokenAmount": {"amount": "10"}}],
        }}
        session = FakeSession([
            {"value": []}, [], tx_buy,
            {"value": [{"err": None, "confirmationStatus": "confirmed"}]},
        ])
        result = reconcile_position(session=session, env=self.env)
        self.assertFalse(result["confirmed_exit"])
        self.assertTrue(result["on_chain_reconciliation_complete"])
        self.assertFalse(result["state_mutated"])

    def test_confirmed_sell_and_zero_balance_are_required_for_exit(self):
        tx_sell = {"transaction": {"message": {"instructions": [
            {"programId": PROGRAM_ID, "accounts": [MINT], "parsed": {"type": "sell", "info": {}}}
        ]}}, "meta": {
            "err": None, "fee": 5000,
            "preTokenBalances": [{"owner": OWNER, "mint": MINT,
                                  "uiTokenAmount": {"amount": "10"}}],
            "postTokenBalances": [{"owner": OWNER, "mint": MINT,
                                   "uiTokenAmount": {"amount": "0"}}],
        }}
        tx_buy = {"meta": {
            "err": None, "fee": 5000,
            "preTokenBalances": [],
            "postTokenBalances": [{"owner": OWNER, "mint": MINT,
                                   "uiTokenAmount": {"amount": "10"}}],
        }}
        session = FakeSession([
            {"value": []},
            [{"signature": SELL_SIG, "blockTime": None}],
            tx_sell, {"value": [{"err": None, "confirmationStatus": "finalized"}]},
            tx_buy, {"value": [{"err": None, "confirmationStatus": "confirmed"}]},
        ])
        result = reconcile_position(session=session, env=self.env)
        self.assertTrue(result["confirmed_exit"])
        self.assertEqual(result["successful_confirmed_sell_transactions"], 1)
        self.assertFalse(result["state_mutated"])
        self.assertFalse(result["position_state_cleared"])

    def test_rpc_errors_do_not_echo_url_or_secrets(self):
        session = FakeSession([RuntimeError("failed https://rpc.invalid/private-key")])
        with self.assertRaises(ReconciliationError) as caught:
            reconcile_position(session=session, env=self.env)
        self.assertNotIn("rpc.invalid", str(caught.exception))
        self.assertNotIn("private-key", str(caught.exception))


if __name__ == "__main__":
    unittest.main()
