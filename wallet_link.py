"""One-time, domain-bound public wallet ownership verification.

Only public addresses and verified timestamps are persisted. No private keys,
seed phrases, signatures, or transaction permissions are stored.
"""
from __future__ import annotations

import base64
import json
import os
import re
import secrets
import threading
import time
from pathlib import Path


PUBLIC_ORIGIN = "https://polymaker-ai-worker-production.up.railway.app"
SOLANA_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
EVM_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")
CHALLENGE_TTL = 300


class WalletLinkError(ValueError):
    pass


class WalletLinkManager:
    def __init__(self, path=None):
        self.path = Path(path or os.environ.get(
            "POLYMAKER_WALLET_LINKS_PATH", "/data/wallet_links.json"
        ))
        self.lock = threading.RLock()
        self.challenges = {}

    def _validate_address(self, chain, address):
        if not isinstance(address, str):
            raise WalletLinkError("A public wallet address is required.")
        if chain == "solana":
            if not SOLANA_RE.fullmatch(address):
                raise WalletLinkError("Invalid Solana public address.")
            try:
                from solders.pubkey import Pubkey
                Pubkey.from_string(address)
            except Exception as exc:
                raise WalletLinkError("Invalid Solana public address.") from exc
        elif chain == "polygon":
            if not EVM_RE.fullmatch(address):
                raise WalletLinkError("Invalid EVM public address.")
        else:
            raise WalletLinkError("Unsupported wallet network.")

    def _load(self):
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict):
                raise ValueError("wallet link file is not an object")
            return data
        except FileNotFoundError:
            return {"solana": None, "polygon": None}
        except Exception as exc:
            raise WalletLinkError("Saved wallet-link data cannot be read; verification is disabled.") from exc

    def _save(self, data):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary = self.path.with_suffix(self.path.suffix + ".tmp")
        temporary.write_text(json.dumps(data, indent=2), encoding="utf-8")
        os.chmod(temporary, 0o600)
        temporary.replace(self.path)

    def status(self):
        with self.lock:
            data = self._load()
            return {
                "solana": data.get("solana"),
                "polygon": data.get("polygon"),
                "paper_only": True,
                "live_execution_enabled": False,
            }

    def challenge(self, chain, address, now=None):
        now = time.time() if now is None else now
        self._validate_address(chain, address)
        nonce = secrets.token_urlsafe(24)
        expires = int(now + CHALLENGE_TTL)
        message = (
            "PolyMaker wallet ownership verification\n"
            f"Domain: {PUBLIC_ORIGIN}\n"
            f"Network: {chain}\n"
            f"Address: {address}\n"
            f"Nonce: {nonce}\n"
            f"Issued At: {int(now)}\n"
            f"Expires At: {expires}\n"
            "Purpose: Prove control of this public address only. "
            "This message does not authorize transactions."
        )
        with self.lock:
            self.challenges[nonce] = {
                "chain": chain, "address": address,
                "message": message, "expires": expires,
            }
            cutoff = now - CHALLENGE_TTL
            self.challenges = {
                key: value for key, value in self.challenges.items()
                if value["expires"] >= cutoff
            }
        return {"nonce": nonce, "message": message, "expires_at": expires}

    def verify(self, chain, address, nonce, signature, now=None):
        now = time.time() if now is None else now
        self._validate_address(chain, address)
        if not all(isinstance(v, str) and v for v in (nonce, signature)):
            raise WalletLinkError("Verification data is incomplete.")
        with self.lock:
            challenge = self.challenges.get(nonce)
            if not challenge:
                raise WalletLinkError("Verification expired or was already used. Start again.")
            if challenge["expires"] < now:
                self.challenges.pop(nonce, None)
                raise WalletLinkError("Verification expired. Start again.")
            if challenge["chain"] != chain or challenge["address"] != address:
                raise WalletLinkError("Wallet does not match the verification request.")
            message = challenge["message"]
            try:
                if chain == "solana":
                    from solders.pubkey import Pubkey
                    from solders.signature import Signature
                    raw_signature = base64.b64decode(signature, validate=True)
                    if len(raw_signature) != 64:
                        raise ValueError("invalid signature length")
                    valid = Signature.from_bytes(raw_signature).verify(
                        Pubkey.from_string(address), message.encode("utf-8")
                    )
                else:
                    from eth_account import Account
                    from eth_account.messages import encode_defunct
                    recovered = Account.recover_message(
                        encode_defunct(text=message), signature=signature
                    )
                    valid = recovered.lower() == address.lower()
            except Exception:
                valid = False
            if not valid:
                raise WalletLinkError("Signature did not verify for this wallet.")
            data = self._load()
            data[chain] = {"address": address, "verified_at": int(now)}
            self._save(data)
            self.challenges.pop(nonce, None)
            return self.status()
