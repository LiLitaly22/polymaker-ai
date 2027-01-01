import json
import subprocess
import unittest
from unittest.mock import patch

import raydium_launchlab


class LaunchLabQuoteAdapterTests(unittest.TestCase):
    def test_quote_helper_passes_only_read_only_amounts_to_sdk_process(self):
        response = {
            "ok": True,
            "venue": "raydium_launchlab_bonding_curve",
            "buyOutRaw": "12345",
            "sellOutLamports": "900000",
        }
        completed = subprocess.CompletedProcess(
            args=["node"], returncode=0, stdout=json.dumps(response), stderr=""
        )
        with patch.object(raydium_launchlab.subprocess, "run", return_value=completed) as run:
            result = raydium_launchlab.quote_roundtrip(
                "A" * 32, "P" * 32, 1000000, 12345
            )
        self.assertEqual(result["venue"], "raydium_launchlab_bonding_curve")
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload["buyAmountLamports"], "1000000")
        self.assertEqual(payload["sellAmountRaw"], "12345")
        self.assertNotIn("privateKey", payload)
        self.assertNotIn("action", payload)

    def test_quote_helper_passes_sol_price_for_stable_quote_mints(self):
        response = {
            "ok": True, "venue": "raydium_launchlab_bonding_curve",
            "buyOutRaw": "12345", "sellOutLamports": "900000",
        }
        completed = subprocess.CompletedProcess(
            args=["node"], returncode=0, stdout=json.dumps(response), stderr=""
        )
        raydium_launchlab._CACHE.clear()
        with patch.object(raydium_launchlab, "_LAST_CALL", 0.0), \
             patch.object(raydium_launchlab, "_COOLDOWN_UNTIL", 0.0), \
             patch.object(raydium_launchlab, "_FAILURES", 0), \
             patch.object(raydium_launchlab.subprocess, "run", return_value=completed) as run:
            raydium_launchlab.quote_roundtrip(
                "D" * 32, "S" * 32, 1000000, sol_price_usd=150.0
            )
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload["solPriceUsd"], "150.0")

    def test_non_sol_quote_exit_returns_jupiter_converted_sol_value(self):
        response = {
            "ok": True, "venue": "raydium_launchlab_bonding_curve",
            "quoteMint": "S" * 32, "sellOutQuoteRaw": "123456789",
            "sellOutLamports": "987654321", "buyOutRaw": "0",
        }
        completed = subprocess.CompletedProcess(
            args=["node"], returncode=0, stdout=json.dumps(response), stderr=""
        )
        raydium_launchlab._CACHE.clear()
        with patch.object(raydium_launchlab, "_LAST_CALL", 0.0), \
             patch.object(raydium_launchlab, "_COOLDOWN_UNTIL", 0.0), \
             patch.object(raydium_launchlab, "_FAILURES", 0), \
             patch.object(raydium_launchlab.subprocess, "run", return_value=completed) as run:
            result = raydium_launchlab.quote_roundtrip(
                "D" * 32, "S" * 32, 1000000, sell_amount_raw=5000000
            )
        self.assertEqual(result["sellOutLamports"], "987654321")
        payload = json.loads(run.call_args.kwargs["input"])
        self.assertEqual(payload["sellAmountRaw"], "5000000")

    def test_successful_curve_quote_is_cached_to_reduce_rpc_pressure(self):
        response = {
            "ok": True, "venue": "raydium_launchlab_bonding_curve",
            "buyOutRaw": "12345", "sellOutLamports": "900000",
        }
        completed = subprocess.CompletedProcess(
            args=["node"], returncode=0, stdout=json.dumps(response), stderr=""
        )
        raydium_launchlab._CACHE.clear()
        with patch.dict("os.environ", {
            "SOLANA_RPC_URL": "https://primary.example",
            "SOLANA_RPC_FALLBACK_URL": "https://primary.example",
        }, clear=True), \
             patch.object(raydium_launchlab, "_LAST_CALL", 0.0), \
             patch.object(raydium_launchlab, "_COOLDOWN_UNTIL", 0.0), \
             patch.object(raydium_launchlab, "_FAILURES", 0), \
             patch.object(raydium_launchlab.subprocess, "run", return_value=completed) as run:
            first = raydium_launchlab.quote_roundtrip("A" * 32, "P" * 32, 1000000)
            second = raydium_launchlab.quote_roundtrip("A" * 32, "P" * 32, 1000000)
        self.assertEqual(first, second)
        run.assert_called_once()

    def test_rpc_429_enters_cooldown_instead_of_repeatedly_calling_provider(self):
        completed = subprocess.CompletedProcess(
            args=["node"], returncode=2,
            stdout=json.dumps({"ok": False, "error": "429 Too Many Requests"}),
            stderr="",
        )
        raydium_launchlab._CACHE.clear()
        with patch.dict("os.environ", {
            "SOLANA_RPC_URL": "https://primary.example",
            "SOLANA_RPC_FALLBACK_URL": "https://primary.example",
        }, clear=True), \
             patch.object(raydium_launchlab, "_LAST_CALL", 0.0), \
             patch.object(raydium_launchlab, "_COOLDOWN_UNTIL", 0.0), \
             patch.object(raydium_launchlab, "_FAILURES", 0), \
             patch.object(raydium_launchlab.subprocess, "run", return_value=completed) as run:
            with self.assertRaisesRegex(raydium_launchlab.LaunchLabQuoteError, "429"):
                raydium_launchlab.quote_roundtrip("B" * 32, "Q" * 32, 1000000)
            with self.assertRaisesRegex(raydium_launchlab.LaunchLabQuoteError, "cooldown"):
                raydium_launchlab.quote_roundtrip("B" * 32, "Q" * 32, 1000000)
        run.assert_called_once()

    def test_primary_rpc_429_retries_read_only_quote_on_public_fallback(self):
        failed = subprocess.CompletedProcess(
            args=["node"], returncode=2,
            stdout=json.dumps({"ok": False, "error": "429 Too Many Requests"}),
            stderr="",
        )
        succeeded = subprocess.CompletedProcess(
            args=["node"], returncode=0,
            stdout=json.dumps({
                "ok": True, "venue": "raydium_launchlab_bonding_curve",
                "buyOutRaw": "12345", "sellOutLamports": "900000",
            }),
            stderr="",
        )
        raydium_launchlab._CACHE.clear()
        with patch.dict("os.environ", {"SOLANA_RPC_URL": "https://primary.example"}, clear=True), \
             patch.object(raydium_launchlab, "_LAST_CALL", 0.0), \
             patch.object(raydium_launchlab, "_COOLDOWN_UNTIL", 0.0), \
             patch.object(raydium_launchlab, "_FAILURES", 0), \
             patch.object(raydium_launchlab.subprocess, "run", side_effect=[failed, succeeded]) as run:
            result = raydium_launchlab.quote_roundtrip("C" * 32, "R" * 32, 1000000)
        self.assertTrue(result["rpcFallbackUsed"])
        self.assertEqual(run.call_count, 2)
        self.assertEqual(run.call_args_list[1].kwargs["env"]["SOLANA_RPC_URL"],
                         "https://api.mainnet-beta.solana.com")

    def test_invalid_amount_is_rejected_before_subprocess(self):
        with patch.object(raydium_launchlab.subprocess, "run") as run:
            with self.assertRaises(raydium_launchlab.LaunchLabQuoteError):
                raydium_launchlab.quote_roundtrip("A" * 32, "P" * 32, 0)
        run.assert_not_called()

    def test_sdk_failure_is_reported_without_leaking_stderr(self):
        completed = subprocess.CompletedProcess(
            args=["node"], returncode=2,
            stdout=json.dumps({"ok": False, "error": "curve unavailable"}),
            stderr="private diagnostic data",
        )
        raydium_launchlab._CACHE.clear()
        with patch.object(raydium_launchlab, "_LAST_CALL", 0.0), \
             patch.object(raydium_launchlab, "_COOLDOWN_UNTIL", 0.0), \
             patch.object(raydium_launchlab, "_FAILURES", 0), \
             patch.object(raydium_launchlab.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(raydium_launchlab.LaunchLabQuoteError, "curve unavailable"):
                raydium_launchlab.quote_roundtrip("A" * 32, "P" * 32, 1000000)


if __name__ == "__main__":
    unittest.main()
