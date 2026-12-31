"""Fail-closed Polymarket US execution coordinator.

Coordinates market scanning and authenticated read-only account reconciliation.
It will not submit orders unless a separately reviewed strategy provider emits
complete signals and the YES/NO mapping plus fill/exit lifecycle are verified.
"""
from __future__ import annotations

import os
from typing import Callable

from live_risk_ledger import RiskLedger
from polymarket_us import PolymarketUSClient, live_trading_is_armed
from polymarket_us_scanner import fetch_btc_market_snapshots


class CoordinatorBlocked(RuntimeError):
    pass


class PolymarketUSCoordinator:
    def __init__(self, client=None, ledger=None, signal_provider: Callable | None = None,
                 env=None, scanner=None):
        self.env = os.environ if env is None else env
        self.client = client
        self.ledger = ledger
        self.signal_provider = signal_provider
        self.scanner = scanner or fetch_btc_market_snapshots

    def tick(self) -> dict:
        snapshots = self.scanner(window_minutes=20, limit=500)
        result = {
            "status": "scan_complete",
            "markets_seen": len(snapshots),
            "orders_submitted": 0,
            "live_armed": live_trading_is_armed(self.env),
        }
        # No signal provider means no orders, even if Railway switches are armed.
        if self.signal_provider is None:
            result.update(
                status="strategy_not_configured",
                execution_blocked_reason=(
                    "No verified directional entry/exit strategy is connected; "
                    "public market snapshots are observational only."
                ),
            )
            return result

        # Run the read-only strategy even with live execution locked, so health
        # diagnostics can show whether the market currently qualifies.
        signals = self.signal_provider(snapshots, {}, {}, {})
        if signals is None:
            signals = []
        if not isinstance(signals, list):
            raise CoordinatorBlocked("Strategy provider must return a list of signals")
        result["qualified_signals"] = len(signals)

        if not live_trading_is_armed(self.env):
            result.update(
                status="live_execution_locked",
                execution_blocked_reason="All three Polymarket US live gates are not armed.",
            )
            return result

        client = self.client or PolymarketUSClient(self.env)
        balances = client.get_account_balances()
        positions = client.get_portfolio_positions()
        result["account_preflight"] = "read_only_ok"
        position_rows = positions.get("positions")
        result["open_positions_reported"] = (
            len(position_rows) if isinstance(position_rows, (list, dict)) else None
        )
        # Re-evaluate with freshly reconciled positions so an opposing 1m or 5m
        # signal can be surfaced as a SELL rather than another BUY.
        signals = self.signal_provider(snapshots, balances, positions, {})
        if signals is None:
            signals = []
        if not isinstance(signals, list):
            raise CoordinatorBlocked("Strategy provider must return a list of signals")
        result["qualified_signals"] = len(signals)
        result["signal_actions"] = [item.get("action") for item in signals if isinstance(item, dict)]

        ledger = self.ledger or RiskLedger()
        ledger_snapshot = ledger.snapshot()
        result["risk_ledger"] = ledger_snapshot
        if not signals:
            result["status"] = "no_qualified_signal"
            return result

        # Do not infer outcome side, stake, or order price from BBO fields.
        # The US adapter's order-side and position reconciliation lifecycle must
        # be validated before this coordinator can dispatch real orders.
        result.update(
            status="signals_blocked",
            qualified_signals=len(signals),
            execution_blocked_reason=(
                "YES/NO order mapping and fill/exit reconciliation tests are "
                "not yet complete; no orders were sent."
            ),
        )
        return result
