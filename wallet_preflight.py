"""Fail-closed validation for dedicated bot wallets.

This module only validates wallet configuration and key/address correspondence.
It never signs, submits, or broadcasts transactions.
"""
from __future__ import annotations

import os
import re


class WalletConfigurationError(ValueError):
    """Raised when a configured wallet is malformed or does not match."""


SOLANA_ADDRESS_RE = re.compile(r"^[1-9A-HJ-NP-Za-km-z]{32,44}$")
EVM_ADDRESS_RE = re.compile(r"^0x[0-9a-fA-F]{40}$")


def _solana_address_from_secret(secret: str) -> str:
    try:
        from solders.keypair import Keypair
        return str(Keypair.from_base58_string(secret).pubkey())
    except Exception as exc:
        raise WalletConfigurationError(
            "PUMP_FUN_WALLET_PRIVATE_KEY is not a valid Solana base58 key"
        ) from exc


def _evm_address_from_secret(secret: str) -> str:
    try:
        from eth_account import Account
        return Account.from_key(secret).address
    except Exception as exc:
        raise WalletConfigurationError(
            "POLYMARKET_PRIVATE_KEY is not a valid EVM private key"
        ) from exc


def validate_wallet_configuration(env=None) -> dict:
    """Return non-secret readiness status; never include key material or addresses."""
    env = os.environ if env is None else env
    if not callable(getattr(env, "get", None)):
        raise WalletConfigurationError("Wallet configuration must be a mapping")

    required = {
        "pumpfun": ("PUMP_FUN_WALLET_ADDRESS", "PUMP_FUN_WALLET_PRIVATE_KEY"),
        "polymarket": ("POLYMARKET_WALLET_ADDRESS", "POLYMARKET_PRIVATE_KEY"),
    }
    missing = [
        name for names in required.values() for name in names
        if not str(env.get(name, "")).strip()
    ]

    result = {
        "configured": False,
        "paper_only": True,
        "live_execution_enabled": False,
        "missing_variables": missing,
        "pumpfun": {"configured": False, "address_matches_key": False},
        "polymarket": {"configured": False, "address_matches_key": False},
    }

    sol_address = str(env.get("PUMP_FUN_WALLET_ADDRESS", "")).strip()
    sol_secret = str(env.get("PUMP_FUN_WALLET_PRIVATE_KEY", "")).strip()
    if sol_address and not SOLANA_ADDRESS_RE.fullmatch(sol_address):
        raise WalletConfigurationError("PUMP_FUN_WALLET_ADDRESS is not a valid Solana address")
    if sol_secret:
        if not sol_address:
            raise WalletConfigurationError("PUMP_FUN_WALLET_ADDRESS is required with the Solana key")
        derived = _solana_address_from_secret(sol_secret)
        if derived != sol_address:
            raise WalletConfigurationError("Solana private key does not match configured public address")
        result["pumpfun"] = {"configured": True, "address_matches_key": True}

    evm_address = str(env.get("POLYMARKET_WALLET_ADDRESS", "")).strip()
    evm_secret = str(env.get("POLYMARKET_PRIVATE_KEY", "")).strip()
    if evm_address and not EVM_ADDRESS_RE.fullmatch(evm_address):
        raise WalletConfigurationError("POLYMARKET_WALLET_ADDRESS is not a valid EVM address")
    if evm_secret:
        if not evm_address:
            raise WalletConfigurationError("POLYMARKET_WALLET_ADDRESS is required with the EVM key")
        derived = _evm_address_from_secret(evm_secret)
        if derived.lower() != evm_address.lower():
            raise WalletConfigurationError("Polymarket private key does not match configured public address")
        result["polymarket"] = {"configured": True, "address_matches_key": True}

    result["configured"] = (
        result["pumpfun"]["configured"] and result["polymarket"]["configured"]
    )
    return result
