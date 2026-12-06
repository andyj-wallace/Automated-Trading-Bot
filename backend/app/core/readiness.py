"""EntryReadiness: faults that forbid new entries until recovery is confirmed. Exits never ask it."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Protocol

from app.core import market_calendar
from app.monitoring.logger import risk_logger

CIRCUIT_BREAKER = "circuit_breaker"
LEADERSHIP = "leadership"
RECONCILE = "reconcile"
MISMATCH = "reconcile_mismatch"
_STOP = "protective_stop:"

# Reconciler findings that mean the bot's records and the broker disagree, or a stop is missing.
_MISMATCH_FINDINGS = ("quantity_mismatch", "close_manual_needed", "exit_fills_missing", "stop_missing")


class _Report(Protocol):
    counts: dict[str, int]
    skipped: str | None


def _is_mismatch(key: str) -> bool:
    return key in _MISMATCH_FINDINGS or (key.startswith("finalize_") and key.endswith("_live"))


class EntryReadiness:
    """Shared record of what currently forbids new risk."""

    def __init__(
        self,
        max_reconcile_age: timedelta,
        clock: Callable[[], datetime] = market_calendar.now_et,
    ) -> None:
        self._max_reconcile_age = max_reconcile_age
        self._clock = clock
        self._faults: dict[str, str] = {}
        self._last_reconciled: datetime | None = None

    def block(self, key: str, reason: str) -> None:
        """Refuse new entries until `key` is cleared."""
        if self._faults.get(key) != reason:
            risk_logger.warning("Entries blocked", extra={"fault": key, "detail": reason})
        self._faults[key] = reason

    def clear(self, key: str) -> None:
        """Remove one fault; entries resume once nothing else blocks them."""
        if self._faults.pop(key, None) is not None:
            risk_logger.info("Entry block cleared", extra={"fault": key})

    def has(self, key: str) -> bool:
        return key in self._faults

    def stop_failed(self, trade_id: object, symbol: str) -> None:
        """A required broker stop could not be placed for this trade."""
        self.block(f"{_STOP}{trade_id}", f"no broker stop for {symbol}")

    def stop_ok(self, trade_id: object) -> None:
        """The trade has a broker stop again, or has closed."""
        self.clear(f"{_STOP}{trade_id}")

    def clear_stop_faults(self) -> None:
        """Drop every per-trade stop fault; the next reconciliation re-checks every stop."""
        for key in [k for k in self._faults if k.startswith(_STOP)]:
            self.clear(key)

    def record_reconcile(self, report: _Report) -> None:
        """Apply one reconciler run: a skipped run blocks; a full run sets the mismatch state."""
        if report.skipped:
            self.block(RECONCILE, f"reconciliation skipped: {report.skipped}")
            return
        self.clear(RECONCILE)
        self._last_reconciled = self._clock()
        found = sorted(k for k in report.counts if _is_mismatch(k))
        if found:
            self.block(MISMATCH, "unresolved reconciliation findings: " + ", ".join(found))
        else:
            self.clear(MISMATCH)

    def blocked_reasons(self) -> list[str]:
        """Why new entries are refused right now; empty when they are allowed."""
        reasons = list(self._faults.values())
        if self._last_reconciled is None:
            reasons.append("not reconciled with the broker yet")
        elif self._clock() - self._last_reconciled > self._max_reconcile_age:
            reasons.append("last reconciliation is out of date")
        return reasons
