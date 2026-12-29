"""Read-only Raydium LaunchLab bonding-curve quotes via the pinned official SDK."""
from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path


class LaunchLabQuoteError(RuntimeError):
    pass


def quote_roundtrip(mint, pool_id, buy_amount_lamports, sell_amount_raw=None):
    if not isinstance(mint, str) or not 32 <= len(mint) <= 44:
        raise LaunchLabQuoteError("Invalid LaunchLab mint")
    if not isinstance(pool_id, str) or not 32 <= len(pool_id) <= 44:
        raise LaunchLabQuoteError("Invalid LaunchLab pool id")
    try:
        buy_amount = int(buy_amount_lamports)
        sell_amount = int(sell_amount_raw) if sell_amount_raw is not None else 0
    except (TypeError, ValueError):
        raise LaunchLabQuoteError("Invalid LaunchLab quote amount")
    if buy_amount <= 0 or sell_amount < 0:
        raise LaunchLabQuoteError("LaunchLab quote amounts must be positive")
    payload = {
        "mint": mint,
        "poolId": pool_id,
        "buyAmountLamports": str(buy_amount),
        "sellAmountRaw": str(sell_amount) if sell_amount else None,
    }
    helper = Path(__file__).with_name("raydium_launchlab_quote.mjs")
    try:
        result = subprocess.run(
            [os.environ.get("NODE_BINARY", "node"), str(helper)],
            input=json.dumps(payload),
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
            env=os.environ.copy(),
        )
    except (OSError, subprocess.TimeoutExpired) as error:
        raise LaunchLabQuoteError("LaunchLab SDK quote helper unavailable") from error
    try:
        response = json.loads(result.stdout)
    except (TypeError, ValueError) as error:
        raise LaunchLabQuoteError("LaunchLab SDK returned an unreadable response") from error
    if result.returncode != 0 or not isinstance(response, dict) or response.get("ok") is not True:
        reason = response.get("error", "LaunchLab quote failed") if isinstance(response, dict) else "LaunchLab quote failed"
        raise LaunchLabQuoteError(str(reason)[:240])
    return response
