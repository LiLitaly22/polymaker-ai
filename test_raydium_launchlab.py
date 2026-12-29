import json
import subprocess
import unittest
from unittest.mock import patch

import raydium_launchlab


class LaunchLabQuoteAdapterTests(unittest.TestCase):
    # Read-only quote adapter regression coverage; no transaction signing.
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
        with patch.object(raydium_launchlab.subprocess, "run", return_value=completed):
            with self.assertRaisesRegex(raydium_launchlab.LaunchLabQuoteError, "curve unavailable"):
                raydium_launchlab.quote_roundtrip("A" * 32, "P" * 32, 1000000)


if __name__ == "__main__":
    unittest.main()
