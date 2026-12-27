import json
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path

from live_risk_ledger import RiskLedger, RiskLedgerError


class RiskLedgerTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / "risk.json"
        self.ledger = RiskLedger(self.path)
        self.now = datetime(2026, 12, 26, 12, tzinfo=timezone.utc)

    def tearDown(self):
        self.tmp.cleanup()

    def test_reservation_is_durable_and_counts_against_daily_cap(self):
        self.ledger.reserve("signal-a", 2.50, 3.00, self.now)
        reopened = RiskLedger(self.path)
        snap = reopened.snapshot(self.now)
        self.assertEqual(snap["reserved_usd"], 2.5)
        with self.assertRaises(RiskLedgerError):
            reopened.reserve("signal-b", 0.51, 3.00, self.now)

    def test_duplicate_signal_is_rejected_after_restart(self):
        self.ledger.reserve("signal-a", 1, 3, self.now)
        with self.assertRaises(RiskLedgerError):
            RiskLedger(self.path).reserve("signal-a", 1, 3, self.now)

    def test_corrupt_ledger_fails_closed(self):
        self.path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(RiskLedgerError):
            self.ledger.reserve("signal-a", 1, 3, self.now)

    def test_order_must_be_submitted_before_exchange_reconciliation(self):
        self.ledger.reserve("signal-a", 2, 3, self.now)
        with self.assertRaises(RiskLedgerError):
            self.ledger.record_reconciliation("signal-a", "closed", 0, -1, now=self.now)
        self.ledger.mark_submitted("signal-a", "exchange-123", now=self.now)
        self.ledger.record_reconciliation("signal-a", "closed", 0, -1.25, now=self.now)
        self.assertEqual(self.ledger.snapshot(self.now)["realized_loss_usd"], 1.25)

    def test_daily_loss_resets_at_utc_day_boundary_but_order_ids_remain(self):
        self.ledger.reserve("signal-a", 1, 3, self.now)
        self.ledger.mark_submitted("signal-a", "exchange-123", now=self.now)
        self.ledger.record_reconciliation("signal-a", "closed", 0, -1, now=self.now)
        next_day = datetime(2026, 12, 27, 0, 1, tzinfo=timezone.utc)
        self.assertEqual(self.ledger.snapshot(next_day)["realized_loss_usd"], 0)
        with self.assertRaises(RiskLedgerError):
            self.ledger.reserve("signal-a", 1, 3, next_day)

    def test_invalid_reservation_inputs_fail_closed(self):
        for signal, amount, cap in (("", 1, 3), ("x", 0, 3), ("x", float("nan"), 3),
                                    ("x", 1, 0), ("x", True, 3)):
            with self.subTest(signal=signal, amount=amount, cap=cap):
                with self.assertRaises(RiskLedgerError):
                    self.ledger.reserve(signal, amount, cap, self.now)


if __name__ == "__main__":
    unittest.main()
