"""Unit tests for EntryReadiness: which faults block new entries and what clears them."""

from collections import Counter
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

from app.core.readiness import CIRCUIT_BREAKER, EntryReadiness

T0 = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)


class Clock:
    def __init__(self) -> None:
        self.now = T0

    def __call__(self) -> datetime:
        return self.now


def _report(*findings: str, skipped: str | None = None):
    return SimpleNamespace(counts=Counter(findings), skipped=skipped)


def _ready() -> tuple[EntryReadiness, Clock]:
    clock = Clock()
    readiness = EntryReadiness(timedelta(minutes=6), clock=clock)
    readiness.record_reconcile(_report())
    return readiness, clock


def test_blocked_until_the_first_reconciliation():
    readiness = EntryReadiness(timedelta(minutes=6), clock=Clock())

    assert readiness.blocked_reasons() == ["not reconciled with the broker yet"]
    readiness.record_reconcile(_report())
    assert readiness.blocked_reasons() == []


def test_out_of_date_reconciliation_blocks_until_a_new_one():
    readiness, clock = _ready()

    clock.now = T0 + timedelta(minutes=6)
    assert readiness.blocked_reasons() == []
    clock.now = T0 + timedelta(minutes=6, seconds=1)
    assert readiness.blocked_reasons() == ["last reconciliation is out of date"]
    readiness.record_reconcile(_report())
    assert readiness.blocked_reasons() == []


def test_skipped_reconciliation_blocks_until_a_full_one():
    readiness, _ = _ready()

    readiness.record_reconcile(_report(skipped="positions unavailable"))
    assert readiness.blocked_reasons() == ["reconciliation skipped: positions unavailable"]
    readiness.record_reconcile(_report())
    assert readiness.blocked_reasons() == []


@pytest.mark.parametrize(
    "finding",
    ["quantity_mismatch", "close_manual_needed", "exit_fills_missing", "stop_missing",
     "finalize_stop_live"],
)
def test_unresolved_findings_block_until_a_clean_run(finding):
    readiness, _ = _ready()

    readiness.record_reconcile(_report(finding))
    assert readiness.blocked_reasons() == [f"unresolved reconciliation findings: {finding}"]
    readiness.record_reconcile(_report())
    assert readiness.blocked_reasons() == []


@pytest.mark.parametrize(
    "finding", ["unmanaged_position", "stop_replaced", "stop_placed", "late_entry_fill"]
)
def test_informational_findings_do_not_block(finding):
    readiness, _ = _ready()

    readiness.record_reconcile(_report(finding))
    assert readiness.blocked_reasons() == []


def test_failed_stop_blocks_until_that_trade_has_a_stop():
    readiness, _ = _ready()

    readiness.stop_failed("t1", "AAPL")
    readiness.stop_failed("t2", "MSFT")
    readiness.record_reconcile(_report())  # a clean run alone does not clear a failed stop
    readiness.stop_ok("t1")
    assert readiness.blocked_reasons() == ["no broker stop for MSFT"]
    readiness.stop_ok("t2")
    assert readiness.blocked_reasons() == []


def test_clear_stop_faults_keeps_other_faults():
    readiness, _ = _ready()

    readiness.stop_failed("t1", "AAPL")
    readiness.block(CIRCUIT_BREAKER, "circuit breaker state not restored")
    readiness.clear_stop_faults()
    assert readiness.blocked_reasons() == ["circuit breaker state not restored"]


def test_named_fault_blocks_until_cleared():
    readiness, _ = _ready()

    readiness.block(CIRCUIT_BREAKER, "circuit breaker state not restored")
    assert readiness.has(CIRCUIT_BREAKER)
    assert readiness.blocked_reasons() == ["circuit breaker state not restored"]
    readiness.clear(CIRCUIT_BREAKER)
    assert readiness.blocked_reasons() == []
