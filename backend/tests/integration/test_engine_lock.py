"""C8: the Redis engine lock keeps a second backend process from running the trading loops."""

from __future__ import annotations

import asyncio
import os
import uuid
from contextlib import asynccontextmanager
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from sqlalchemy import text

from app.config import Settings
from app.core.engine_lock import LOCK_KEY, EngineLock
from app.core.execution.order_close import CloseOutcome
from app.core.risk.manager import RiskRejectionError, TradeRequest
from app.core.trading_state import HALT_KEY, PAUSED_KEY
from app.data.cache import RedisCache
from app.db.models.trade import TradeStatus
from app.db.repositories.trade_repo import TradeRepo
from app.dependencies import _build_broker, _build_cache, _build_circuit_breaker
from tests.integration.entry_data import seed_entry_data


@pytest_asyncio.fixture
async def cache():
    c = RedisCache(os.environ["REDIS_URL"])
    for key in (LOCK_KEY, "test:lock", HALT_KEY, PAUSED_KEY):
        await c.delete(key)
    yield c
    await c.delete(LOCK_KEY)
    await c.delete("test:lock")
    await c.close()


async def test_second_lock_cannot_acquire_until_first_releases(cache):
    first = EngineLock(cache, key="test:lock")
    second = EngineLock(cache, key="test:lock")

    assert await first.acquire() is True
    assert await second.acquire() is False
    assert await second.release() is False  # not the owner: leaves the lease alone
    assert await second.acquire() is False

    assert await first.release() is True
    assert await second.acquire() is True


async def test_renew_with_wrong_token_fails(cache):
    first = EngineLock(cache, key="test:lock")
    intruder = EngineLock(cache, key="test:lock")
    await first.acquire()

    assert await intruder.renew() is False
    assert await first.renew() is True


async def test_lease_expires_without_renewal(cache):
    first = EngineLock(cache, ttl_seconds=1, key="test:lock")
    await first.acquire()
    await asyncio.sleep(1.3)
    assert await EngineLock(cache, key="test:lock").acquire() is True
    assert await first.renew() is False


def _build_engine(**kw):
    from app.core.engine import TradingEngine

    settings = Settings()
    settings.scheduler_interval_seconds = 3600
    settings.alpha_vantage_api_key = ""  # a key in .env must not make real Alpha Vantage calls
    eng = TradingEngine(
        settings,
        is_market_open=lambda: True,
        feed_sync_interval=3600,
        bar_refresh_interval=3600,
        monitor_resync_interval=3600,
        **{"lock_renew_interval": 0.1, "lock_retry_interval": 0.1, **kw},
    )
    eng.bar_refresh._startup_done = True
    return eng


async def test_only_one_engine_runs_the_scheduler_and_takeover_works(cache):
    from app.db.session import engine as db_engine

    for builder in (_build_broker, _build_cache, _build_circuit_breaker):
        builder.cache_clear()
    async with db_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE trades RESTART IDENTITY CASCADE"))

    first, second = _build_engine(), _build_engine()
    try:
        await first.start()
        await second.start()
        assert first.is_leader and not second.is_leader
        assert first.scheduler._running and not second.scheduler._running

        await first.stop()
        for _ in range(30):
            if second.is_leader and second.scheduler._running:
                break
            await asyncio.sleep(0.1)
        assert second.is_leader and second.scheduler._running
    finally:
        await second.stop()
        await db_engine.dispose()
        for builder in (_build_broker, _build_cache, _build_circuit_breaker):
            builder.cache_clear()


async def test_losing_the_lock_stops_trading_loops(cache):
    from app.db.session import engine as db_engine

    for builder in (_build_broker, _build_cache, _build_circuit_breaker):
        builder.cache_clear()
    eng = _build_engine()
    try:
        await eng.start()
        assert eng.is_leader and eng.scheduler._running

        await cache.set(LOCK_KEY, "someone-else", ttl=30)
        for _ in range(30):
            if not eng.is_leader:
                break
            await asyncio.sleep(0.1)

        assert not eng.is_leader
        assert not eng.scheduler._running
        assert eng.position_monitor._running is False
    finally:
        await eng.stop()
        await db_engine.dispose()
        for builder in (_build_broker, _build_cache, _build_circuit_breaker):
            builder.cache_clear()


async def test_is_held_follows_the_token_in_redis(cache):
    lock = EngineLock(cache, key="test:lock")
    assert await lock.is_held() is False
    await lock.acquire()
    assert await lock.is_held() is True
    await cache.set("test:lock", "someone-else", ttl=30)
    assert await lock.is_held() is False


@asynccontextmanager
async def _started(count: int = 1, **kw):
    from app.db.session import engine as db_engine

    for builder in (_build_broker, _build_cache, _build_circuit_breaker):
        builder.cache_clear()
    async with db_engine.begin() as conn:
        await conn.execute(text("TRUNCATE TABLE trades RESTART IDENTITY CASCADE"))
    engines = [_build_engine(**kw) for _ in range(count)]
    try:
        for eng in engines:
            await eng.start()
        yield engines
    finally:
        for eng in reversed(engines):
            await eng.stop()
        await db_engine.dispose()
        for builder in (_build_broker, _build_cache, _build_circuit_breaker):
            builder.cache_clear()


def _manual_request() -> TradeRequest:
    return TradeRequest(
        trade_id=uuid.uuid4(), symbol="AAPL", direction="BUY", quantity=Decimal("100"),
        entry_price=Decimal("200"), stop_loss_price=Decimal("195"),
        account_balance=Decimal("100000"),
    )


async def test_a_leader_whose_lease_was_taken_changes_nothing_at_the_broker(cache):
    async with _started(lock_renew_interval=3600) as (eng,):
        assert eng.is_leader
        await seed_entry_data(eng, "AAPL")
        await cache.set(LOCK_KEY, "someone-else", ttl=30)
        place = eng.broker.place_order = AsyncMock(wraps=eng.broker.place_order)
        cancel = eng.broker.cancel_order = AsyncMock(wraps=eng.broker.cancel_order)
        request = _manual_request()

        assert eng.is_leader  # the renew loop has not noticed yet
        assert await eng.holds_lock() is False
        with pytest.raises(RiskRejectionError, match="NOT_LEADER"):
            await eng.order_manager.submit_order(request)
        assert await eng.order_manager.close_position(uuid.uuid4(), "MANUAL") == (
            CloseOutcome.NOT_LEADER
        )
        assert await eng.order_manager.cancel_order("B1") is False

        place.assert_not_awaited()
        cancel.assert_not_awaited()
        async with eng._session_factory() as session:
            trade = await TradeRepo(session).get_by_id(request.trade_id)
        assert trade.status == TradeStatus.CANCELLED


async def test_lock_check_trusts_only_a_recent_renewal_when_redis_errors(cache):
    async with _started(lock_renew_interval=3600) as (eng,):
        eng.lock.is_held = AsyncMock(side_effect=ConnectionError("redis down"))
        assert await eng.holds_lock() is True

        eng._last_renewed -= eng.lock.ttl_seconds
        assert await eng.holds_lock() is False


async def test_a_follower_is_blocked_from_entries_and_broker_changes(cache):
    async with _started(2) as (leader, follower):
        assert leader.is_leader and not follower.is_leader
        assert await leader.holds_lock() is True
        assert await follower.holds_lock() is False
        assert "this process does not hold the engine lock" in (
            follower.entry_readiness.blocked_reasons()
        )
        assert await follower.order_manager.close_position(uuid.uuid4(), "MANUAL") == (
            CloseOutcome.NOT_LEADER
        )


async def test_halt_blocks_manual_entries_until_cleared(cache):
    async with _started() as (eng,):
        await seed_entry_data(eng, "AAPL")
        await eng.trading_state.halt_entries("testing")
        with pytest.raises(RiskRejectionError, match="emergency halt: testing"):
            await eng.order_manager.submit_order(_manual_request())

        await eng.trading_state.clear_entry_halt()
        await eng.order_manager.submit_order(_manual_request())
