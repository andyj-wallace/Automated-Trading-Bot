"""Unit tests for flatten_positions: entry settling and closing OPEN trades."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.brokers.base import OrderResult
from app.core.execution.flatten import flatten_positions
from app.core.execution.order_close import CloseOutcome
from app.db.models.trade import TradeStatus


def _order(status: str, qty: int = 0, broker_order_id: str = "O1", trade_id=None) -> OrderResult:
    return OrderResult(
        trade_id=trade_id or uuid.uuid4(),
        broker_order_id=broker_order_id,
        status=status,
        filled_quantity=Decimal(qty),
        avg_fill_price=Decimal("100"),
        timestamp=datetime.now(UTC),
    )


def _row(symbol: str, status: TradeStatus) -> SimpleNamespace:
    return SimpleNamespace(id=uuid.uuid4(), symbol=symbol, status=status)


def _scripted(script: dict[str, list]):
    """Broker lookup that returns each ref's scripted results in order, raising exceptions."""
    queues = {ref: list(items) for ref, items in script.items()}

    async def lookup(ref: str):
        item = queues[ref].pop(0)
        if isinstance(item, Exception):
            raise item
        return item

    return lookup


@pytest.fixture
def harness():
    open_rows: list = []
    trading_state = SimpleNamespace(pause=AsyncMock(), halt_entries=AsyncMock())
    broker = AsyncMock()
    broker.cancel_order = AsyncMock(return_value=True)
    order_manager = SimpleNamespace(
        wait_for_entries_idle=AsyncMock(return_value=True),
        adopt_entry_fill=AsyncMock(return_value=True),
        sync_fills=AsyncMock(return_value={}),
        close_position=AsyncMock(return_value=CloseOutcome.CLOSED),
        cancel_order=lambda order_id: broker.cancel_order(order_id),
    )
    repo = SimpleNamespace(
        get_active_trades=AsyncMock(return_value=[]),
        get_open_trades=AsyncMock(return_value=open_rows),
    )
    broker.get_execution_summary = AsyncMock(return_value=None)
    sleep = AsyncMock()
    return SimpleNamespace(
        trading_state=trading_state,
        order_manager=order_manager,
        repo=repo,
        broker=broker,
        sleep=sleep,
        open_rows=open_rows,
    )


async def _run(h, **kwargs):
    return await flatten_positions(
        h.trading_state,
        h.order_manager,
        h.broker,
        h.repo,
        sleep=h.sleep,
        clock=lambda: 0.0,
        **kwargs,
    )


async def test_open_closed_and_working_entry_cancelled(harness):
    h = harness
    a = _row("AAPL", TradeStatus.OPEN)
    b = _row("MSFT", TradeStatus.SUBMITTED)
    h.repo.get_active_trades.return_value = [a, b]
    h.repo.get_open_trades.return_value = [a]
    h.broker.find_order_by_ref.side_effect = _scripted(
        {
            f"{b.id}:entry": [
                _order("WORKING", 0, "B1", b.id),
                _order("REJECTED", 0, "B1", b.id),
            ]
        }
    )

    results = await _run(h)

    h.trading_state.pause.assert_awaited_once_with("flatten")
    h.order_manager.close_position.assert_awaited_once_with(a.id, "MANUAL")
    h.broker.cancel_order.assert_awaited_once_with("B1")
    assert results == [
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "ENTRY_CANCELLED"},
        {"trade_id": str(a.id), "symbol": "AAPL", "outcome": "CLOSED"},
    ]


@pytest.mark.parametrize(
    "cancel_result",
    [False, RuntimeError("broker down")],
    ids=["cancel-returns-false", "cancel-raises"],
)
async def test_cancel_false_or_raises_fails_that_trade_only(harness, cancel_result):
    h = harness
    a = _row("AAPL", TradeStatus.SUBMITTED)
    b = _row("MSFT", TradeStatus.SUBMITTED)
    h.repo.get_active_trades.return_value = [a, b]
    h.broker.find_order_by_ref.side_effect = _scripted(
        {
            f"{a.id}:entry": [_order("WORKING", 0, "A1", a.id)],
            f"{b.id}:entry": [
                _order("WORKING", 0, "B1", b.id),
                _order("REJECTED", 0, "B1", b.id),
            ],
        }
    )
    h.broker.cancel_order.side_effect = [cancel_result, True]

    results = await _run(h)

    assert results == [
        {"trade_id": str(a.id), "symbol": "AAPL", "outcome": "ENTRY_CANCEL_FAILED"},
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "ENTRY_CANCELLED"},
    ]
    h.order_manager.close_position.assert_not_awaited()


async def test_filled_during_cancel_is_adopted(harness):
    h = harness
    b = _row("MSFT", TradeStatus.SUBMITTED)
    filled = _order("FILLED", 5, "B1", b.id)
    h.repo.get_active_trades.return_value = [b]
    h.broker.find_order_by_ref.side_effect = _scripted(
        {f"{b.id}:entry": [_order("WORKING", 0, "B1", b.id), filled]}
    )
    h.broker.get_execution_summary.return_value = None

    async def adopt(trade_id, fill):
        h.open_rows.append(b)
        return True

    h.order_manager.adopt_entry_fill.side_effect = adopt

    results = await _run(h)

    h.broker.cancel_order.assert_awaited_once_with("B1")
    h.order_manager.adopt_entry_fill.assert_awaited_once_with(b.id, filled)
    h.order_manager.close_position.assert_awaited_once_with(b.id, "MANUAL")
    assert results == [
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "ENTRY_ADOPTED"},
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "CLOSED"},
    ]


async def test_already_filled_entry_adopted_without_cancel(harness):
    h = harness
    b = _row("MSFT", TradeStatus.SUBMITTED)
    summary = _order("FILLED", 5, "B1", b.id)
    h.repo.get_active_trades.return_value = [b]
    h.broker.find_order_by_ref.side_effect = _scripted(
        {f"{b.id}:entry": [_order("FILLED", 5, "B1", b.id)]}
    )
    h.broker.get_execution_summary.return_value = summary

    async def adopt(trade_id, fill):
        h.open_rows.append(b)
        return True

    h.order_manager.adopt_entry_fill.side_effect = adopt

    results = await _run(h)

    h.broker.cancel_order.assert_not_awaited()
    h.order_manager.adopt_entry_fill.assert_awaited_once_with(b.id, summary)
    h.order_manager.close_position.assert_awaited_once_with(b.id, "MANUAL")
    assert results == [
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "ENTRY_ADOPTED"},
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "CLOSED"},
    ]


async def test_partly_filled_entry_waits_for_terminal_before_adopting(harness):
    h = harness
    b = _row("MSFT", TradeStatus.SUBMITTED)
    events: list[str] = []
    h.repo.get_active_trades.return_value = [b]
    script = _scripted(
        {
            f"{b.id}:entry": [
                _order("WORKING", 4, "B1", b.id),
                _order("WORKING", 4, "B1", b.id),
                _order("WORKING", 4, "B1", b.id),
                _order("PARTIAL", 4, "B1", b.id),
            ]
        }
    )

    async def lookup(ref: str):
        events.append("poll")
        return await script(ref)

    async def sync(trade_id):
        events.append("sync")
        return {}

    async def adopt(trade_id, fill):
        events.append("adopt")
        h.open_rows.append(b)
        return True

    h.broker.find_order_by_ref.side_effect = lookup
    h.order_manager.sync_fills.side_effect = sync
    h.order_manager.adopt_entry_fill.side_effect = adopt

    results = await _run(h)

    h.broker.cancel_order.assert_awaited_once_with("B1")
    assert events == ["poll", "poll", "poll", "poll", "sync", "adopt"]
    adopted = h.order_manager.adopt_entry_fill.await_args.args[1]
    assert adopted.status == "PARTIAL"
    assert adopted.filled_quantity == Decimal("4")
    assert results == [
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "ENTRY_ADOPTED"},
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "CLOSED"},
    ]


async def test_entry_still_error_at_timeout_fails_without_adoption(harness):
    h = harness
    b = _row("MSFT", TradeStatus.SUBMITTED)
    now = [0.0]

    async def tick(seconds: float) -> None:
        now[0] += seconds

    async def lookup(ref: str):
        return _order("ERROR", 4, "B1", b.id)

    h.repo.get_active_trades.return_value = [b]
    h.broker.find_order_by_ref.side_effect = lookup

    results = await flatten_positions(
        h.trading_state,
        h.order_manager,
        h.broker,
        h.repo,
        poll_timeout=1.0,
        poll_interval=0.25,
        sleep=tick,
        clock=lambda: now[0],
    )

    assert results == [
        {"trade_id": str(b.id), "symbol": "MSFT", "outcome": "ENTRY_CANCEL_FAILED"},
    ]
    h.order_manager.sync_fills.assert_not_awaited()
    h.order_manager.adopt_entry_fill.assert_not_awaited()
    h.order_manager.close_position.assert_not_awaited()


async def test_entry_with_unreadable_status_is_cancelled(harness):
    h = harness
    row = _row("MSFT", TradeStatus.SUBMITTED)
    h.repo.get_active_trades.return_value = [row]
    h.broker.find_order_by_ref = _scripted(
        {f"{row.id}:entry": [_order("ERROR"), _order("REJECTED")]}
    )
    results = await _run(h)
    h.broker.cancel_order.assert_awaited_once_with("O1")
    assert results == [{"trade_id": str(row.id), "symbol": "MSFT", "outcome": "ENTRY_CANCELLED"}]
