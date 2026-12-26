import unittest

from wallet_preflight import (
    WalletConfigurationError,
    validate_wallet_configuration,
)


class WalletPreflightTests(unittest.TestCase):
    def test_empty_configuration_is_paper_only_and_reports_missing_names(self):
        result = validate_wallet_configuration({})
        self.assertFalse(result["configured"])
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_execution_enabled"])
        self.assertIn("PUMP_FUN_WALLET_PRIVATE_KEY", result["missing_variables"])
        self.assertIn("POLYMARKET_PRIVATE_KEY", result["missing_variables"])

    def test_public_addresses_are_validated_without_private_keys(self):
        result = validate_wallet_configuration({
            "PUMP_FUN_WALLET_ADDRESS": "9xQ4b1rV7FdKe6zSNtxcoNyeNZCxWU9ZLMjakuQoAfnu",
            "POLYMARKET_WALLET_ADDRESS": "0x204ee9a0500c5a4cdce46df5049df85fa48d6044",
        })
        self.assertFalse(result["configured"])
        self.assertFalse(result["pumpfun"]["configured"])
        self.assertFalse(result["polymarket"]["configured"])

    def test_invalid_solana_address_fails_closed(self):
        with self.assertRaises(WalletConfigurationError):
            validate_wallet_configuration({"PUMP_FUN_WALLET_ADDRESS": "not-a-wallet"})

    def test_invalid_evm_address_fails_closed(self):
        with self.assertRaises(WalletConfigurationError):
            validate_wallet_configuration({"POLYMARKET_WALLET_ADDRESS": "0x1234"})

    def test_invalid_environment_container_fails_closed(self):
        for value in ([], "bad", 123):
            with self.subTest(value=value):
                with self.assertRaises(WalletConfigurationError):
                    validate_wallet_configuration(value)

    def test_private_key_error_does_not_echo_secret(self):
        secret = "not-a-real-secret"
        with self.assertRaises(WalletConfigurationError) as caught:
            validate_wallet_configuration({
                "PUMP_FUN_WALLET_PRIVATE_KEY": secret,
            })
        self.assertNotIn(secret, str(caught.exception))


if __name__ == "__main__":
    unittest.main()
