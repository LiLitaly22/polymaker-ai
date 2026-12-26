import base64
import tempfile
import unittest
from pathlib import Path

from eth_account import Account
from eth_account.messages import encode_defunct
from solders.keypair import Keypair

from wallet_link import WalletLinkError, WalletLinkManager


class WalletLinkTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.manager = WalletLinkManager(Path(self.temp.name) / "links.json")

    def tearDown(self):
        self.temp.cleanup()

    def test_solana_message_signature_links_public_address(self):
        keypair = Keypair()
        address = str(keypair.pubkey())
        challenge = self.manager.challenge("solana", address)
        signature = base64.b64encode(
            bytes(keypair.sign_message(challenge["message"].encode("utf-8")))
        ).decode("ascii")
        result = self.manager.verify(
            "solana", address, challenge["nonce"], signature
        )
        self.assertEqual(result["solana"]["address"], address)
        self.assertTrue(result["paper_only"])
        self.assertFalse(result["live_execution_enabled"])

    def test_evm_personal_sign_links_public_address(self):
        account = Account.create()
        challenge = self.manager.challenge("polygon", account.address)
        signed = Account.sign_message(
            encode_defunct(text=challenge["message"]), account.key
        )
        result = self.manager.verify(
            "polygon", account.address, challenge["nonce"], signed.signature.hex()
        )
        self.assertEqual(result["polygon"]["address"], account.address)

    def test_challenge_is_one_time_and_expires(self):
        account = Account.create()
        challenge = self.manager.challenge("polygon", account.address, now=1000)
        signed = Account.sign_message(
            encode_defunct(text=challenge["message"]), account.key
        )
        with self.assertRaises(WalletLinkError):
            self.manager.verify(
                "polygon", account.address, challenge["nonce"],
                signed.signature.hex(), now=1301
            )

    def test_wrong_address_and_bad_signature_fail_closed(self):
        account = Account.create()
        other = Account.create()
        challenge = self.manager.challenge("polygon", account.address)
        with self.assertRaises(WalletLinkError):
            self.manager.verify(
                "polygon", other.address, challenge["nonce"], "0x00"
            )
        with self.assertRaises(WalletLinkError):
            self.manager.verify(
                "polygon", account.address, challenge["nonce"], "0x00"
            )

    def test_verified_addresses_persist_without_secrets(self):
        account = Account.create()
        challenge = self.manager.challenge("polygon", account.address)
        signed = Account.sign_message(
            encode_defunct(text=challenge["message"]), account.key
        )
        self.manager.verify(
            "polygon", account.address, challenge["nonce"], signed.signature.hex()
        )
        saved = Path(self.temp.name, "links.json").read_text(encoding="utf-8")
        self.assertIn(account.address, saved)
        self.assertNotIn(account.key.hex(), saved)


if __name__ == "__main__":
    unittest.main()
