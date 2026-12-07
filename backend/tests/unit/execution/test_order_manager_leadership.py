"""Unit tests for OrderManager's leadership fence and the account-wide entry halt."""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from app.brokers.base import OrderRequest, OrderResult
from app.brokers.mock.client import MockBroker
from app.core.execution.order_close import CloseOutcome
from app.core.execution.order_manager import OrderManager
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest


def _request(**kwargs) -> TradeRequest:
    defaults = {
        "trade_id": uuid.uuid4(),
        "symbol": "AAPL",
        "direction": "BUY",
        "quantity": Decimal("10"),
        "entry_price": Decimal("200"),
        "stop_loss_price": Decimal("195"),
        "account_balance": Decimal("100000"),
    }
    defaults.update(kwargs)
    return TradeRequest(**defaults)


def _answers(*values):
    """An async callable returning each value in turn, then the last one forever."""
    queue = list(values)

    async def answer():
        return queue.pop(0) if len(queue) > 1 else queue[0]

    return answer


@pytest.fixture
async def broker() -> MockBroker:
    b = MockBroker()
    await b.connect()
    b.place_order = AsyncMock(wraps=b.place_order)
    b.cancel_order = AsyncMock(wraps=b.cancel_order)
    return b


def _manager(broker, **kwargs) -> OrderManager:
    return OrderManager(broker, RiskManager(), order_retry_attempts=1, **kwargs)


async def test_lost_lock_before_send_cancels_the_entry(broker) -> None:
    manager = _manager(broker, holds_lock=_answers(False))
    manager._session_factory = MagicMock()
    manager._validate_entry = AsyncMock()
    manager._create_pending = AsyncMock()
    manager._transition = AsyncMock()
    manager._set_entry_intent = AsyncMock()
    manager._write_pre_submission = MagicMock()
    req = _request()

    with pytest.raises(RiskRejectionError) as exc_info:
        await manager.submit_order(req)

    assert exc_info.value.reason.startswith("NOT_LEADER")
    broker.place_order.assert_not_awaited()
    assert manager._transition.await_args_list == [
        call(req.trade_id, "SUBMITTED"),
        call(req.trade_id, "CANCELLED"),
    ]
    assert manager._entries_in_flight == 0


async def test_lock_is_checked_again_before_each_retry(broker) -> None:
    manager = OrderManager(
        broker, RiskManager(), order_retry_attempts=3, order_retry_backoff_seconds=0,
        holds_lock=_answers(True, False),
    )
    broker.place_order.side_effect = ConnectionError("timeout")
    broker.find_order_by_ref = AsyncMock(return_value=None)
    order = OrderRequest(
        trade_id=uuid.uuid4(), symbol="AAPL", direction="SELL", quantity=Decimal("10"),
        order_type="MKT", order_ref="x:exit",
    )

    result, error = await manager._place_order_with_retry(order, context="exit order")

    assert result is None and isinstance(error, ConnectionError)
    assert broker.place_order.await_count == 1


async def test_close_without_the_lock_changes_nothing(broker) -> None:
    sessions = MagicMock()
    manager = _manager(
        broker, session_factory=sessions, is_market_open=lambda: True,
        holds_lock=_answers(False),
    )

    assert await manager.close_position(uuid.uuid4(), "MANUAL") == CloseOutcome.NOT_LEADER
    sessions.assert_not_called()


async def test_cancel_without_the_lock_is_refused(broker) -> None:
    manager = _manager(broker, holds_lock=_answers(False))

    assert await manager.cancel_order("B1") is False
    broker.cancel_order.assert_not_awaited()


async def test_cancel_and_wait_without_the_lock_returns_the_live_order(broker) -> None:
    ref = f"{uuid.uuid4()}:stop"
    working = OrderResult(
        trade_id=uuid.UUID(ref.split(":")[0]), broker_order_id="B1", status="WORKING",
        filled_quantity=Decimal("0"), avg_fill_price=Decimal("0"), order_ref=ref,
        timestamp=datetime.now(UTC),
    )
    broker.find_order_by_ref = AsyncMock(return_value=working)
    manager = _manager(broker, holds_lock=_answers(False))

    assert await manager._cancel_and_wait(ref) == working
    broker.cancel_order.assert_not_awaited()


async def test_holding_the_lock_keeps_todays_behavior(broker) -> None:
    manager = _manager(broker, holds_lock=_answers(True))

    _, result = await manager.submit_order(_request())

    assert result.status == "FILLED"
    await manager.cancel_order("B1")
    broker.cancel_order.assert_awaited_once_with("B1")


@pytest.mark.parametrize("strategy_id", [None, uuid.uuid4()], ids=["manual", "strategy"])
async def test_entry_halt_rejects_every_entry(broker, strategy_id) -> None:
    manager = _manager(broker, entry_halt=_answers("flatten"))

    with pytest.raises(RiskRejectionError) as exc_info:
        await manager.submit_order(_request(strategy_id=strategy_id))

    assert exc_info.value.reason == "ENTRY_NOT_READY: emergency halt: flatten"
    broker.place_order.assert_not_awaited()


async def test_entry_halt_arriving_before_send_cancels(broker) -> None:
    manager = _manager(broker, entry_halt=_answers(None, "manual halt"))
    manager._session_factory = MagicMock()
    manager._validate_entry = AsyncMock()
    manager._create_pending = AsyncMock()
    manager._transition = AsyncMock()
    manager._set_entry_intent = AsyncMock()
    manager._write_pre_submission = MagicMock()
    req = _request()

    with pytest.raises(RiskRejectionError, match="emergency halt: manual halt"):
        await manager.submit_order(req)

    broker.place_order.assert_not_awaited()
    assert manager._transition.await_args_list[-1] == call(req.trade_id, "CANCELLED")
