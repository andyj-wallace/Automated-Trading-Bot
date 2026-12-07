"""The audit log handler raises when a record can't be written, and intent outcomes map broker results."""

import logging
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest

from app.brokers.base import OrderResult
from app.core.execution.order_journal import intent_outcome
from app.monitoring.logger import CheckedFileHandler


def _record(msg: str = "PRE_SUBMISSION") -> logging.LogRecord:
    return logging.LogRecord("audit", logging.INFO, __file__, 1, msg, None, None)


def test_checked_handler_writes_and_syncs_each_record(tmp_path):
    handler = CheckedFileHandler(tmp_path / "audit.log", mode="a", encoding="utf-8")
    try:
        handler.handle(_record("one"))
        handler.handle(_record("two"))
    finally:
        handler.close()
    assert (tmp_path / "audit.log").read_text().splitlines() == ["one", "two"]


def test_checked_handler_raises_when_the_file_cannot_be_written(tmp_path):
    handler = CheckedFileHandler(tmp_path / "audit.log", mode="a", encoding="utf-8")
    handler.stream.close()
    with open(handler.baseFilename, encoding="utf-8") as read_only:  # every write fails
        handler.stream = read_only
        with pytest.raises(OSError):
            handler.handle(_record())
    handler.stream = None


def _result(status: str, broker_id: str = "7") -> OrderResult:
    return OrderResult(
        trade_id=uuid.uuid4(), broker_order_id=broker_id, status=status,
        filled_quantity=Decimal("0"), avg_fill_price=Decimal("0"), timestamp=datetime.now(UTC),
    )


@pytest.mark.parametrize(
    ("result", "error", "unknown", "expected"),
    [
        (None, ConnectionError("down"), False, "FAILED"),
        (None, ConnectionError("lost"), True, "UNKNOWN"),
        (_result("FILLED"), None, False, "SENT"),
        (_result("REJECTED"), None, False, "REJECTED"),
        (_result("ERROR", ""), None, False, "FAILED"),
        (_result("ERROR"), None, False, "SENT"),
        (_result("FILLED"), None, True, "UNKNOWN"),
    ],
)
def test_intent_outcome(result, error, unknown, expected):
    status, fields = intent_outcome(result, error, unknown)
    assert status == expected
    if result is not None:
        assert fields["broker_order_id"] == (result.broker_order_id or None)
