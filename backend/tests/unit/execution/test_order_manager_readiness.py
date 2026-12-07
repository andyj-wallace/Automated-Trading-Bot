"""Unit tests for OrderManager's entry-readiness gate: blocked means no new entry of any kind."""

import uuid
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, call

import pytest

from app.brokers.mock.client import MockBroker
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


class FakeReadiness:
    def __init__(self, *answers: list[str]) -> None:
        self._answers = list(answers)

    def blocked_reasons(self) -> list[str]:
        return self._answers.pop(0) if len(self._answers) > 1 else self._answers[0]


@pytest.fixture
async def broker() -> MockBroker:
    b = MockBroker()
    await b.connect()
    return b


@pytest.mark.parametrize("strategy_id", [None, uuid.uuid4()], ids=["manual", "strategy"])
async def test_blocked_readiness_rejects_every_entry(strategy_id) -> None:
    broker = AsyncMock()
    manager = OrderManager(
        broker, RiskManager(), order_retry_attempts=1,
        readiness=FakeReadiness(["reconciliation failed"]),
    )

    with pytest.raises(RiskRejectionError) as exc_info:
        await manager.submit_order(_request(strategy_id=strategy_id))

    assert exc_info.value.reason == "ENTRY_NOT_READY: reconciliation failed"
    assert broker.mock_calls == []
    assert manager._entries_in_flight == 0


async def test_ready_entry_proceeds(broker: MockBroker) -> None:
    manager = OrderManager(broker, RiskManager(), order_retry_attempts=1, readiness=FakeReadiness([]))

    _, result = await manager.submit_order(_request())

    assert result.status == "FILLED"
    assert await manager.entry_blocked_reason() is None


async def test_no_readiness_keeps_todays_behavior(broker: MockBroker) -> None:
    manager = OrderManager(broker, RiskManager(), order_retry_attempts=1)

    _, result = await manager.submit_order(_request())

    assert result.status == "FILLED"


async def test_block_arriving_before_the_broker_call_cancels(broker: MockBroker) -> None:
    manager = OrderManager(
        broker, RiskManager(), order_retry_attempts=1,
        readiness=FakeReadiness([], ["no broker stop for MSFT"]),
    )
    manager._session_factory = MagicMock()
    manager._validate_entry = AsyncMock()
    manager._create_pending = AsyncMock()
    manager._transition = AsyncMock()
    manager._set_entry_intent = AsyncMock()
    manager._write_pre_submission = MagicMock()
    broker.place_order = AsyncMock(wraps=broker.place_order)

    req = _request()
    with pytest.raises(RiskRejectionError) as exc_info:
        await manager.submit_order(req)

    assert exc_info.value.reason.startswith("ENTRY_NOT_READY: no broker stop for MSFT")
    broker.place_order.assert_not_awaited()
    assert manager._transition.await_args_list == [
        call(req.trade_id, "SUBMITTED"),
        call(req.trade_id, "CANCELLED"),
    ]
    assert manager._entries_in_flight == 0


async def test_several_reasons_are_joined() -> None:
    manager = OrderManager(
        AsyncMock(), RiskManager(), readiness=FakeReadiness(["a", "b"])
    )

    assert await manager.entry_blocked_reason() == "a; b"
