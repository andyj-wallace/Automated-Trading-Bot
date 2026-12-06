"""
Shared FastAPI dependency providers.

Each function here is injected via FastAPI's Depends() mechanism.
"""

from __future__ import annotations

from collections.abc import AsyncGenerator
from functools import lru_cache
from typing import TYPE_CHECKING

from fastapi import Depends, HTTPException, Request
from sqlalchemy.ext.asyncio import AsyncSession

if TYPE_CHECKING:
    from app.core.engine import TradingEngine
    from app.data.cache import RedisCache

from app.brokers.base import BaseBroker
from app.config import get_settings
from app.core.risk.circuit_breaker import CircuitBreaker
from app.db.session import AsyncSessionFactory


async def get_db() -> AsyncGenerator[AsyncSession, None]:
    """Yield an async database session, closing it on exit."""
    async with AsyncSessionFactory() as session:
        yield session


@lru_cache
def _build_cache() -> RedisCache:
    from app.data.cache import RedisCache
    settings = get_settings()
    return RedisCache(settings.redis_url)


async def get_cache() -> RedisCache:
    """
    Redis cache dependency.

    Returns the same RedisCache instance for the process lifetime (cached by
    _build_cache). Inject via FastAPI Depends().
    """
    return _build_cache()


@lru_cache
def _build_broker() -> BaseBroker:
    """
    Build and cache the broker instance for the lifetime of the process.

    BROKER=mock returns MockBroker (no Gateway needed); any other value returns
    IBKRClient, which needs a reachable IB Gateway.
    """
    settings = get_settings()

    if settings.broker == "mock":
        from app.brokers.mock.client import MockBroker
        return MockBroker()

    from app.brokers.ibkr.client import IBKRClient
    return IBKRClient(settings, cache=_build_cache())


async def get_broker() -> BaseBroker:
    """
    Broker client dependency.

    Injected via FastAPI Depends(). Returns the same broker instance for
    the process lifetime (cached by _build_broker).
    """
    return _build_broker()


@lru_cache
def _build_circuit_breaker() -> CircuitBreaker:
    """
    Build and cache the single CircuitBreaker instance for the process
    lifetime. Shared by RiskManager, OrderManager (wired in app/main.py's
    lifespan), and the /risk/circuit-breaker admin endpoints below.
    """
    settings = get_settings()
    return CircuitBreaker(
        daily_loss_limit_pct=settings.daily_loss_limit_pct,
        max_consecutive_losses=settings.max_consecutive_losses,
    )


async def get_circuit_breaker() -> CircuitBreaker:
    """Circuit breaker dependency. Same instance used by RiskManager/OrderManager."""
    return _build_circuit_breaker()



def get_engine(request: Request) -> TradingEngine:
    """Return the running TradingEngine or raise 503."""
    engine = getattr(request.app.state, "engine", None)
    if engine is None or not engine.started:
        raise HTTPException(status_code=503, detail="Trading engine is not running")
    return engine


def get_leader_engine(engine: TradingEngine = Depends(get_engine)) -> TradingEngine:
    """Return the running TradingEngine if it holds the engine lock, else raise 503."""
    if not engine.is_leader:
        raise HTTPException(
            status_code=503, detail="This process does not hold the engine lock"
        )
    return engine
