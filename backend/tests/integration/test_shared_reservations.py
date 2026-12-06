"""Two OrderManagers, as in two backend processes, must not both reserve the same exposure."""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from app.brokers.mock.client import MockBroker
from app.core.execution.order_manager import OrderManager
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest
from app.db.models.trade import TradeDirection
from app.db.repositories.trade_repo import TradeRepo


@pytest_asyncio.fixture
async def session_factory():
    engine = create_async_engine(os.environ["DATABASE_URL"])
    async with engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE trades RESTART IDENTITY CASCADE"))
    factory = async_sessionmaker(engine, class_=AsyncSession, expire_on_commit=False)

    @asynccontextmanager
    async def _factory():
        async with factory() as session:
            yield session

    yield _factory
    await engine.dispose()


@pytest_asyncio.fixture
async def broker():
    b = MockBroker()
    await b.connect()
    yield b
    await b.disconnect()


def _process(broker, session_factory, *, shared: bool) -> OrderManager:
    """One OrderManager with its own in-process lock, slowed between its read and its insert."""
    manager = OrderManager(
        broker, RiskManager(), session_factory, order_retry_attempts=1,
        is_market_open=lambda: True, shared_reservations=shared,
    )
    load = manager._load_active_trades

    async def slow_load():
        trades = await load()
        await asyncio.sleep(0.3)
        return trades

    manager._load_active_trades = slow_load
    return manager


def _request(symbol: str) -> TradeRequest:
    return TradeRequest(
        trade_id=uuid.uuid4(), symbol=symbol, direction="BUY", quantity=Decimal("10"),
        entry_price=Decimal("200"), stop_loss_price=Decimal("195"),
        account_balance=Decimal("100000"),
    )


async def _both(broker, session_factory, symbols, *, shared: bool):
    first = _process(broker, session_factory, shared=shared)
    second = _process(broker, session_factory, shared=shared)
    return await asyncio.gather(
        first.submit_order(_request(symbols[0])),
        second.submit_order(_request(symbols[1])),
        return_exceptions=True,
    )


async def _active(session_factory) -> list:
    async with session_factory() as session:
        return await TradeRepo(session).get_active_trades()


async def test_two_processes_cannot_open_the_same_symbol_twice(broker, session_factory):
    results = await _both(broker, session_factory, ("AAPL", "AAPL"), shared=True)

    rejected = [r for r in results if isinstance(r, RiskRejectionError)]
    assert len(rejected) == 1
    assert rejected[0].reason.startswith("SYMBOL_ALREADY_ACTIVE")
    assert len(await _active(session_factory)) == 1


async def test_without_shared_reservations_both_processes_pass(broker, session_factory):
    """Shows the race the shared reservation closes."""
    results = await _both(broker, session_factory, ("AAPL", "AAPL"), shared=False)

    assert not any(isinstance(r, Exception) for r in results)
    assert len(await _active(session_factory)) == 2


async def test_two_processes_cannot_both_fill_the_portfolio_cap(broker, session_factory):
    async with session_factory() as session:
        await TradeRepo(session).create(
            symbol="MSFT", direction=TradeDirection.BUY, quantity=Decimal("1"),
            entry_price=Decimal("100"), stop_loss_price=Decimal("100") - Decimal("4920"),
            take_profit_price=Decimal("110"), reward_to_risk_ratio=Decimal("2.0"),
            risk_amount=Decimal("4920"), account_balance_at_entry=Decimal("100000"),
        )
        await session.commit()

    results = await _both(broker, session_factory, ("AAPL", "NVDA"), shared=True)

    rejected = [r for r in results if isinstance(r, RiskRejectionError)]
    assert len(rejected) == 1
    assert rejected[0].reason.startswith("PORTFOLIO_RISK_LIMIT_EXCEEDED")


@pytest.mark.parametrize("shared", [True, False])
async def test_a_single_entry_still_goes_through(broker, session_factory, shared):
    _, result = await _process(broker, session_factory, shared=shared).submit_order(
        _request("AAPL")
    )
    assert result.status == "FILLED"
