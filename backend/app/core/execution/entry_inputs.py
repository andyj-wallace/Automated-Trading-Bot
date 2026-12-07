"""
Required market-data checks shared by every new entry, manual or strategy.

An entry needs a cached quote that is present, readable, recent, from an allowed
data mode and with a usable bid/ask, plus 20 recent completed daily bars that
show enough trading volume. A missing input is a rejection, never a pass.
Exits never come through here.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from app.brokers.base import PriceBar
from app.core import market_calendar
from app.core.strategy_engine.indicators import avg_dollar_volume

LIQUIDITY_BARS = 20
_LIQUIDITY_LOOKBACK_DAYS = 45  # calendar days that always hold 20 sessions
_RECEIVED_SKEW_SECONDS = 5  # our own clock stamps the receipt time
_SOURCE_SKEW_SECONDS = 60  # IBKR's clock stamps the last trade; allow drift between the two
DELAYED_LAG_SECONDS = 20 * 60  # IBKR delays US stock data by 15-20 minutes

# Codes for a quote that may pass a moment later; the scheduler waits on these.
QUOTE_CODES = frozenset(
    {"QUOTE_MISSING", "QUOTE_STALE", "QUOTE_DELAYED", "QUOTE_INVALID", "SPREAD_TOO_WIDE"}
)


class EntryInputError(Exception):
    """A required entry input is missing, stale, delayed or invalid."""

    def __init__(self, code: str, detail: str) -> None:
        self.code = code
        self.detail = detail
        self.reason = f"{code}: {detail}"
        super().__init__(self.reason)


@dataclass(frozen=True)
class Quote:
    """One cached quote with the times and data mode it was received with."""

    symbol: str
    price: Decimal
    bid: Decimal | None
    ask: Decimal | None
    received_at: datetime
    source_at: datetime | None
    data_mode: str | None

    def audit_fields(self) -> dict[str, str | None]:
        """The quote facts recorded with an approved entry."""
        return {
            "quote_price": str(self.price),
            "quote_bid": None if self.bid is None else str(self.bid),
            "quote_ask": None if self.ask is None else str(self.ask),
            "quote_received_at": self.received_at.isoformat(),
            "quote_source_at": None if self.source_at is None else self.source_at.isoformat(),
            "quote_data_mode": self.data_mode,
        }


def _decimal(value) -> Decimal | None:
    if value is None:
        return None
    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return None
    return number if number.is_finite() else None


def _time(value) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        stamp = datetime.fromisoformat(value)
    except ValueError:
        return None
    return stamp if stamp.tzinfo else stamp.replace(tzinfo=UTC)


class EntryInputs:
    """Reads and checks the quote and daily bars a new entry depends on."""

    def __init__(
        self,
        cache,
        session_factory=None,
        *,
        price_stale_seconds: int,
        max_spread_bps: Decimal = Decimal("0"),
        min_avg_dollar_volume: Decimal = Decimal("0"),
        allowed_modes: frozenset[str] = frozenset({"live"}),
        clock: Callable[[], datetime] = market_calendar.now_et,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._cache = cache
        self._session_factory = session_factory
        self._stale = price_stale_seconds
        self._max_spread_bps = max_spread_bps
        self._min_adv = min_avg_dollar_volume
        self._allowed_modes = allowed_modes
        self._clock = clock  # market date for daily bars
        self._now = now  # wall clock for quote ages; ticks are stamped with it

    def policy(self) -> dict:
        """The data limits entries are checked against, as JSON-ready values."""
        return {
            "price_stale_seconds": self._stale,
            "max_spread_bps": str(self._max_spread_bps),
            "min_avg_dollar_volume": str(self._min_adv),
            "allowed_modes": sorted(self._allowed_modes),
        }

    async def quote(self, symbol: str) -> Quote:
        """The checked quote for symbol; raises EntryInputError when it can't be used."""
        symbol = symbol.upper()
        try:
            raw = await self._cache.get(f"price:{symbol}")
        except Exception as exc:
            raise EntryInputError("QUOTE_MISSING", f"could not read the {symbol} quote: {exc}") from exc
        if not raw:
            raise EntryInputError("QUOTE_MISSING", f"no quote for {symbol}")
        try:
            payload = json.loads(raw)
        except ValueError as exc:
            raise EntryInputError("QUOTE_INVALID", f"unreadable {symbol} quote") from exc
        if not isinstance(payload, dict):
            raise EntryInputError("QUOTE_INVALID", f"unreadable {symbol} quote")
        price = _decimal(payload.get("price"))
        received = _time(payload.get("timestamp"))
        if price is None or received is None:
            raise EntryInputError("QUOTE_MISSING", f"{symbol} quote has no price or time")
        if price <= 0:
            raise EntryInputError("QUOTE_INVALID", f"{symbol} price {price} is not positive")
        quote = Quote(
            symbol=symbol,
            price=price,
            bid=_decimal(payload.get("bid")),
            ask=_decimal(payload.get("ask")),
            received_at=received,
            source_at=_time(payload.get("source_timestamp")),
            data_mode=payload.get("data_mode"),
        )
        self._check(quote)
        return quote

    def _check(self, quote: Quote) -> None:
        symbol, mode = quote.symbol, quote.data_mode
        if mode is None:
            raise EntryInputError("QUOTE_MISSING", f"{symbol} quote has no data mode")
        if mode not in self._allowed_modes:
            raise EntryInputError(
                "QUOTE_DELAYED",
                f"{symbol} quote is {mode} data; new entries allow {', '.join(sorted(self._allowed_modes))}",
            )
        self._check_age(symbol, "received", quote.received_at, self._stale, _RECEIVED_SKEW_SECONDS)
        if quote.source_at is None:
            raise EntryInputError("QUOTE_MISSING", f"{symbol} quote has no exchange time")
        lag = DELAYED_LAG_SECONDS if mode == "delayed" else 0
        self._check_age(symbol, "last trade", quote.source_at, self._stale + lag, _SOURCE_SKEW_SECONDS)
        if self._max_spread_bps > 0:
            bid, ask = quote.bid, quote.ask
            if bid is None or ask is None:
                raise EntryInputError("QUOTE_MISSING", f"{symbol} quote has no bid/ask")
            if bid <= 0 or ask < bid:
                raise EntryInputError("QUOTE_INVALID", f"{symbol} bid {bid} / ask {ask} is not usable")
            spread = (ask - bid) / ((ask + bid) / 2) * Decimal("10000")
            if spread > self._max_spread_bps:
                raise EntryInputError(
                    "SPREAD_TOO_WIDE",
                    f"{symbol} spread {spread:.1f} bps is above {self._max_spread_bps} bps",
                )

    def _check_age(self, symbol: str, label: str, stamp: datetime, limit: int, skew: int) -> None:
        age = (self._now() - stamp).total_seconds()
        if age < -skew:
            raise EntryInputError("QUOTE_INVALID", f"{symbol} {label} time is in the future")
        if age > limit:
            raise EntryInputError("QUOTE_STALE", f"{symbol} {label} {age:.0f}s ago, limit {limit}s")

    def liquidity(self, symbol: str, bars: list[PriceBar]) -> None:
        """Reject when recent completed daily bars are missing or show too little trading."""
        if self._min_adv <= 0:
            return
        today = market_calendar.trading_date(self._clock())
        completed = [b for b in bars if b.timestamp.date() < today]
        if len(completed) < LIQUIDITY_BARS:
            raise EntryInputError(
                "LIQUIDITY_UNKNOWN",
                f"{symbol} has {len(completed)} completed daily bars, needs {LIQUIDITY_BARS}",
            )
        if completed[-1].timestamp.date() < market_calendar.previous_trading_day(today):
            raise EntryInputError(
                "LIQUIDITY_UNKNOWN",
                f"{symbol} daily bars end {completed[-1].timestamp.date()}, not up to date",
            )
        adv = avg_dollar_volume(completed, LIQUIDITY_BARS)
        if adv < self._min_adv:
            raise EntryInputError(
                "LOW_LIQUIDITY",
                f"{symbol} 20-day average dollar volume {adv:.0f} < {self._min_adv}",
            )

    async def daily_bars(self, symbol: str) -> list[PriceBar]:
        """Recent daily bars for symbol from the database."""
        from app.db.repositories.ohlcv_repo import OHLCVRepo

        end = self._clock().astimezone(UTC)
        async with self._session_factory() as session:
            rows = await OHLCVRepo(session).get_bars(
                symbol, start=end - timedelta(days=_LIQUIDITY_LOOKBACK_DAYS), end=end
            )
        return [
            PriceBar(
                timestamp=row.time, open=row.open, high=row.high, low=row.low,
                close=row.close, volume=row.volume, bar_size=row.bar_size,
            )
            for row in rows
        ]

    async def check(self, symbol: str) -> Quote:
        """Every market-data check for a new entry; returns the quote it approved."""
        quote = await self.quote(symbol)
        if self._min_adv > 0:
            try:
                bars = await self.daily_bars(symbol)
            except Exception as exc:
                raise EntryInputError(
                    "LIQUIDITY_UNKNOWN", f"could not read {quote.symbol} daily bars: {exc}"
                ) from exc
            self.liquidity(quote.symbol, bars)
        return quote
