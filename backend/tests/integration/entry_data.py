"""Seed the quote and daily bars a real engine needs before it will approve an entry."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from decimal import Decimal

from app.brokers.base import PriceBar
from app.core import market_calendar
from app.db.repositories.ohlcv_repo import OHLCVRepo
from app.db.session import AsyncSessionFactory

LIQUID_VOLUME = 10_000_000


def quote_payload(price: Decimal, mode: str = "live") -> str:
    """A price key payload as the feed writes it, with a tight bid/ask."""
    now = datetime.now(UTC).isoformat()
    return json.dumps({
        "price": str(price), "bid": str(price - Decimal("0.01")), "ask": str(price + Decimal("0.01")),
        "timestamp": now, "source_timestamp": now, "data_mode": mode,
    })


async def seed_daily_bars(eng, symbol: str, price: Decimal = Decimal("200"), count: int = 30) -> None:
    """Replace symbol's daily bars with `count` liquid sessions ending yesterday (engine clock)."""
    day = market_calendar.previous_trading_day(market_calendar.trading_date(eng._clock()))
    bars = []
    for _ in range(count):
        bars.append(PriceBar(
            timestamp=datetime(day.year, day.month, day.day, tzinfo=UTC), open=price,
            high=price + 1, low=price - 1, close=price, volume=LIQUID_VOLUME,
        ))
        day = market_calendar.previous_trading_day(day)
    async with AsyncSessionFactory() as session:
        await OHLCVRepo(session).delete_symbol(symbol)
        await OHLCVRepo(session).upsert_bars(symbol, sorted(bars, key=lambda b: b.timestamp))
        await session.commit()


async def seed_entry_data(eng, symbol: str, price: Decimal = Decimal("200")) -> None:
    """A fresh live quote and liquid daily bars for symbol."""
    await seed_daily_bars(eng, symbol, price)
    await eng.cache.set(f"price:{symbol}", quote_payload(price))
