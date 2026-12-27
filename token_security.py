"""Fail-closed Solana mint and Token-2022 security inspection."""
from __future__ import annotations

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022_PROGRAM = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"

# Extensions that can materially restrict, redirect, tax, or alter holder tokens.
RISKY_EXTENSIONS = {
    "transferfeeconfig", "transferhook", "permanentdelegate",
    "pausableconfig", "defaultaccountstate", "nontransferable",
    "confidentialtransfermint", "confidentialtransferfeeconfig",
    "permissionedburn", "mintcloseauthority",
}
KNOWN_BENIGN_EXTENSIONS = {
    "metadata", "metadatapointer", "groupmemberpointer",
    "tokenmetadata", "token group", "tokengroup", "tokengroupmember",
    "scaleduia m ount".replace(" ", ""), "interestbearingconfig",
}
def inspect_token_security(rpc, mint: str, creator: str) -> dict:
    """Inspect authoritative mint controls; unknown/incomplete data fails closed."""
    if not isinstance(mint, str) or not (32 <= len(mint) <= 44):
        return {"ok": False, "reason": "invalid_mint"}
    if not isinstance(creator, str) or not (32 <= len(creator) <= 44):
        return {"ok": False, "reason": "creator_wallet_missing"}
    try:
        result = rpc("getAccountInfo", [mint, {
            "encoding": "jsonParsed", "commitment": "confirmed"
        }])
        value = (result or {}).get("value")
        if not isinstance(value, dict):
            return {"ok": False, "reason": "mint_account_unavailable"}
        owner = value.get("owner")
        if owner not in (TOKEN_PROGRAM, TOKEN_2022_PROGRAM):
            return {"ok": False, "reason": "unrecognized_token_program"}
        parsed = ((value.get("data") or {}).get("parsed") or {})
        if parsed.get("type") != "mint":
            return {"ok": False, "reason": "mint_not_json_parsed"}
        info = parsed.get("info")
        if not isinstance(info, dict) or "mintAuthority" not in info or "freezeAuthority" not in info:
            return {"ok": False, "reason": "mint_authorities_unavailable"}
        mint_authority = info.get("mintAuthority")
        freeze_authority = info.get("freezeAuthority")
        if owner == TOKEN_2022_PROGRAM and "extensions" not in info:
            return {"ok": False, "reason": "token2022_extensions_unavailable"}
        extensions = info.get("extensions", [])
        if owner == TOKEN_2022_PROGRAM and not isinstance(extensions, list):
            return {"ok": False, "reason": "token2022_extensions_unavailable"}
        if not isinstance(extensions, list):
            return {"ok": False, "reason": "invalid_extension_data"}
        extension_names = []
        blocked_extensions = []
        unknown_extensions = []
        for item in extensions:
            if not isinstance(item, dict):
                return {"ok": False, "reason": "invalid_extension_entry"}
            name = item.get("extension") or item.get("type")
            if not isinstance(name, str) or not name.strip():
                return {"ok": False, "reason": "unnamed_extension"}
            normalized = "".join(ch for ch in name.lower() if ch.isalnum())
            extension_names.append(name)
            if normalized in RISKY_EXTENSIONS:
                blocked_extensions.append(name)
            elif normalized not in KNOWN_BENIGN_EXTENSIONS:
                unknown_extensions.append(name)
        # Confirm the creator's current token balance, but never infer safety from zero.
        creator_accounts = rpc("getTokenAccountsByOwner", [
            creator, {"mint": mint},
            {"encoding": "jsonParsed", "commitment": "confirmed"}
        ])
        rows = (creator_accounts or {}).get("value")
        if not isinstance(rows, list):
            return {"ok": False, "reason": "creator_holdings_unavailable"}
        creator_raw = 0
        for row in rows:
            amount = (((row.get("account") or {}).get("data") or {})
                      .get("parsed", {}).get("info", {}).get("tokenAmount", {}).get("amount"))
            try:
                creator_raw += int(amount or "0")
            except (TypeError, ValueError):
                return {"ok": False, "reason": "creator_holdings_unreadable"}
        reasons = []
        if mint_authority is not None:
            reasons.append("mint_authority_active")
        if freeze_authority is not None:
            reasons.append("freeze_authority_active")
        if blocked_extensions:
            reasons.append("risky_token2022_extension")
        if unknown_extensions:
            reasons.append("unknown_token2022_extension")
        return {
            "ok": not reasons,
            "reason": ",".join(reasons) if reasons else "verified",
            "token_program": owner,
            "mint_authority_active": mint_authority is not None,
            "freeze_authority_active": freeze_authority is not None,
            "extensions": extension_names,
            "blocked_extensions": blocked_extensions,
            "unknown_extensions": unknown_extensions,
            "creator_token_raw": str(creator_raw),
        }
    except Exception:
        return {"ok": False, "reason": "security_rpc_check_failed"}
