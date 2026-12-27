"""Durable, fail-closed risk ledger for Polymaker live execution.

The ledger is intentionally separate from the paper account. It stores only
risk accounting and order idempotency metadata, never credentials. Callers
must reconcile actual exchange fills before recording realized P&L.
"""
from __future__ import annotations

import json
import math
import os
import tempfile
import threading
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path


class RiskLedgerError(RuntimeError):
    """Raised when durable risk accounting cannot be trusted."""


class RiskLedger:
    VERSION = 1

    def __init__(self, path=None):
        self.path = Path(path or os.environ.get(
            "POLYMARKET_RISK_LEDGER_PATH", "/data/polymarket_risk_ledger.json"
        ))
        self.lock_path = self.path.with_suffix(self.path.suffix + ".lock")
        self._thread_lock = threading.RLock()

    @contextmanager
    def _locked(self):
        with self._thread_lock:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            try:
                import fcntl
                with open(self.lock_path, "a+", encoding="utf-8") as lock_file:
                    fcntl.flock(lock_file.fileno(), fcntl.LOCK_EX)
                    try:
                        yield
                    finally:
                        fcntl.flock(lock_file.fileno(), fcntl.LOCK_UN)
            except ImportError as exc:
                raise RiskLedgerError("Cross-process file locking is unavailable") from exc
            except OSError as exc:
                raise RiskLedgerError("Risk ledger lock is unavailable") from exc

    @staticmethod
    def _today(now=None):
        value = now or datetime.now(timezone.utc)
        if value.tzinfo is None:
            raise RiskLedgerError("Ledger timestamps must be timezone-aware")
        return value.astimezone(timezone.utc).date().isoformat()

    @staticmethod
    def _amount(value, label, allow_zero=False):
        if isinstance(value, bool):
            raise RiskLedgerError(f"{label} must be a finite number")
        try:
            number = float(value)
        except (TypeError, ValueError, OverflowError) as exc:
            raise RiskLedgerError(f"{label} must be a finite number") from exc
        if not math.isfinite(number) or number < 0 or (not allow_zero and number == 0):
            raise RiskLedgerError(f"{label} must be a finite number in range")
        return round(number, 8)

    def _empty(self, day):
        return {"version": self.VERSION, "utc_day": day, "realized_loss_usd": 0.0,
                "orders": {}}

    def _read(self, day):
        if not self.path.exists():
            return self._empty(day)
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or data.get("version") != self.VERSION:
                raise ValueError("unsupported ledger schema")
            if not isinstance(data.get("orders"), dict):
                raise ValueError("orders must be an object")
            stored_day = data.get("utc_day")
            loss = self._amount(data.get("realized_loss_usd"), "Realized loss", True)
            for key, order in data["orders"].items():
                if (not isinstance(key, str) or not key or not isinstance(order, dict)
                        or order.get("status") not in ("reserved", "submitted", "filled",
                                                        "partially_filled", "closed", "failed")):
                    raise ValueError("invalid order record")
                self._amount(order.get("reserved_usd"), "Reserved amount", True)
            if not isinstance(stored_day, str):
                raise ValueError("missing ledger day")
            if stored_day != day:
                # Keep historical order IDs for duplicate protection; reset only
                # the current UTC day's realized loss counter.
                data["utc_day"] = day
                data["realized_loss_usd"] = 0.0
            else:
                data["realized_loss_usd"] = loss
            return data
        except Exception as exc:
            raise RiskLedgerError(
                "Risk ledger is missing valid structure or is corrupt; live execution blocked"
            ) from exc

    def _write(self, data):
        fd, temporary = tempfile.mkstemp(
            prefix=self.path.name + ".", suffix=".tmp", dir=str(self.path.parent)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                json.dump(data, handle, sort_keys=True, separators=(",", ":"), allow_nan=False)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, self.path)
            directory_fd = os.open(str(self.path.parent), os.O_RDONLY)
            try:
                os.fsync(directory_fd)
            finally:
                os.close(directory_fd)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)

    def snapshot(self, now=None):
        day = self._today(now)
        with self._locked():
            data = self._read(day)
            self._write(data)
            reserved = sum(
                float(item["reserved_usd"]) for item in data["orders"].values()
                if item["status"] in ("reserved", "submitted", "partially_filled")
            )
            return {"utc_day": day, "realized_loss_usd": data["realized_loss_usd"],
                    "reserved_usd": round(reserved, 8),
                    "order_count": len(data["orders"])}

    def reserve(self, signal_id, amount_usd, max_daily_loss_usd, now=None):
        if not isinstance(signal_id, str) or not signal_id.strip() or len(signal_id) > 256:
            raise RiskLedgerError("A stable signal ID is required")
        amount = self._amount(amount_usd, "Order amount")
        daily_cap = self._amount(max_daily_loss_usd, "Daily loss cap")
        day = self._today(now)
        with self._locked():
            data = self._read(day)
            existing = data["orders"].get(signal_id)
            if existing:
                if existing["status"] in ("reserved", "submitted", "partially_filled",
                                          "filled", "closed"):
                    raise RiskLedgerError("Duplicate signal/order is already recorded")
                raise RiskLedgerError("Signal was previously attempted; manual review required")
            loss = float(data["realized_loss_usd"])
            outstanding = sum(
                float(item["reserved_usd"]) for item in data["orders"].values()
                if item["status"] in ("reserved", "submitted", "partially_filled")
            )
            if loss + outstanding + amount > daily_cap + 1e-9:
                raise RiskLedgerError("Order exceeds remaining daily risk budget")
            data["orders"][signal_id] = {
                "status": "reserved", "reserved_usd": amount,
                "created_at": datetime.now(timezone.utc).isoformat(),
                "updated_at": datetime.now(timezone.utc).isoformat(),
            }
            self._write(data)
            return dict(data["orders"][signal_id])

    def mark_submitted(self, signal_id, order_id, now=None):
        if not isinstance(order_id, str) or not order_id.strip():
            raise RiskLedgerError("Exchange order ID is required")
        with self._locked():
            data = self._read(self._today(now))
            order = data["orders"].get(signal_id)
            if not order or order["status"] != "reserved":
                raise RiskLedgerError("Only a reserved order can be marked submitted")
            order.update(status="submitted", exchange_order_id=order_id,
                         updated_at=datetime.now(timezone.utc).isoformat())
            self._write(data)

    def record_reconciliation(self, signal_id, status, reserved_usd, realized_pnl_usd=0, now=None):
        if status not in ("filled", "partially_filled", "closed", "failed"):
            raise RiskLedgerError("Unsupported reconciled order status")
        reserved = self._amount(reserved_usd, "Remaining reserved amount", True)
        pnl = float(realized_pnl_usd)
        if isinstance(realized_pnl_usd, bool) or not math.isfinite(pnl):
            raise RiskLedgerError("Reconciled realized P&L must be finite")
        with self._locked():
            data = self._read(self._today(now))
            order = data["orders"].get(signal_id)
            if not order or order["status"] not in ("submitted",
                                                     "partially_filled", "filled"):
                raise RiskLedgerError("Order is not eligible for reconciliation")
            order.update(status=status, reserved_usd=reserved,
                         updated_at=datetime.now(timezone.utc).isoformat())
            if status in ("filled", "partially_filled") and reserved == 0:
                raise RiskLedgerError("Open filled orders must retain their remaining risk reserve")
            if status == "closed":
                data["realized_loss_usd"] = round(
                    float(data["realized_loss_usd"]) + max(0.0, -pnl), 8
                )
                order["realized_pnl_usd"] = round(pnl, 8)
                order["reserved_usd"] = 0.0
            elif status == "failed":
                order["reserved_usd"] = 0.0
            self._write(data)
