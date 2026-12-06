"""Shared entry-input checks: quote presence, age, data mode, spread and liquidity."""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock

import pytest

from app.brokers.base import PriceBar
from app.brokers.mock.client import MockBroker
from app.core.execution.entry_inputs import EntryInputError, EntryInputs
from app.core.execution.order_manager import OrderManager
from app.core.market_calendar import ET
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest

NOW = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)  # Monday 11:00 ET
FRIDAY = date(2026, 10, 16)


class FakeCache:
    def __init__(self, value=None, fail=False):
        self.value, self.fail = value, fail

    async def get(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.value


def _payload(
    price="100", age=0, source_age=0, mode="live", bid="99.99", ask="100.01", drop=(), **extra
) -> str:
    data = {
        "price": price,
        "timestamp": (NOW - timedelta(seconds=age)).isoformat(),
        "source_timestamp": (NOW - timedelta(seconds=source_age)).isoformat(),
        "data_mode": mode,
        "bid": bid,
        "ask": ask,
        **extra,
    }
    for key in drop:
        data.pop(key)
    return json.dumps(data)


def _inputs(value, *, modes=frozenset({"live"}), spread="20", adv="0", fail=False) -> EntryInputs:
    return EntryInputs(
        FakeCache(value, fail),
        price_stale_seconds=120,
        max_spread_bps=Decimal(spread),
        min_avg_dollar_volume=Decimal(adv),
        allowed_modes=modes,
        clock=lambda: NOW.astimezone(ET),
        now=lambda: NOW,
    )


# Every bad input, the code it must give, as (case id, payload, inputs kwargs, code).
BAD_QUOTES = [
    ("no-key", None, {}, "QUOTE_MISSING"),
    ("redis-down", _payload(), {"fail": True}, "QUOTE_MISSING"),
    ("not-json", "{oops", {}, "QUOTE_INVALID"),
    ("not-a-dict", "[1, 2]", {}, "QUOTE_INVALID"),
    ("no-price", _payload(drop=("price",)), {}, "QUOTE_MISSING"),
    ("no-time", _payload(drop=("timestamp",)), {}, "QUOTE_MISSING"),
    ("nan-price", _payload(price="NaN"), {}, "QUOTE_MISSING"),
    ("zero-price", _payload(price="0"), {}, "QUOTE_INVALID"),
    ("no-mode", _payload(drop=("data_mode",)), {}, "QUOTE_MISSING"),
    ("delayed", _payload(mode="delayed", source_age=900), {}, "QUOTE_DELAYED"),
    ("frozen", _payload(mode="frozen"), {"modes": frozenset({"live", "delayed"})}, "QUOTE_DELAYED"),
    ("received-stale", _payload(age=121), {}, "QUOTE_STALE"),
    ("received-future", _payload(age=-10), {}, "QUOTE_INVALID"),
    ("last-trade-future", _payload(source_age=-90), {}, "QUOTE_INVALID"),
    ("no-exchange-time", _payload(drop=("source_timestamp",)), {}, "QUOTE_MISSING"),
    ("last-trade-stale", _payload(source_age=600), {}, "QUOTE_STALE"),
    ("delayed-too-old", _payload(mode="delayed", source_age=1400),
     {"modes": frozenset({"live", "delayed"})}, "QUOTE_STALE"),
    ("delayed-no-exchange-time", _payload(mode="delayed", drop=("source_timestamp",)),
     {"modes": frozenset({"live", "delayed"})}, "QUOTE_MISSING"),
    ("no-bid-ask", _payload(bid=None, ask=None), {}, "QUOTE_MISSING"),
    ("crossed", _payload(bid="100.02", ask="100.00"), {}, "QUOTE_INVALID"),
    ("zero-bid", _payload(bid="0", ask="100.00"), {}, "QUOTE_INVALID"),
    ("wide-spread", _payload(bid="99.00", ask="101.00"), {}, "SPREAD_TOO_WIDE"),
]


@pytest.mark.parametrize(("payload", "kwargs", "code"), [c[1:] for c in BAD_QUOTES],
                         ids=[c[0] for c in BAD_QUOTES])
async def test_bad_quotes_are_rejected(payload, kwargs, code):
    with pytest.raises(EntryInputError) as exc_info:
        await _inputs(payload, **kwargs).quote("aapl")
    assert exc_info.value.code == code
    assert exc_info.value.reason.startswith(f"{code}: ")


async def test_good_quote_keeps_its_times_and_mode():
    quote = await _inputs(_payload(age=3, source_age=10)).quote("aapl")
    assert (quote.symbol, quote.price, quote.data_mode) == ("AAPL", Decimal("100"), "live")
    assert quote.received_at == NOW - timedelta(seconds=3)
    assert quote.source_at == NOW - timedelta(seconds=10)
    fields = quote.audit_fields()
    assert fields["quote_data_mode"] == "live"
    assert fields["quote_source_at"] == quote.source_at.isoformat()


async def test_delayed_quote_passes_when_delayed_data_was_chosen():
    payload = _payload(mode="delayed", source_age=900)
    quote = await _inputs(payload, modes=frozenset({"live", "delayed"})).quote("AAPL")
    assert quote.data_mode == "delayed"


async def test_small_clock_drift_on_the_exchange_time_is_allowed():
    assert await _inputs(_payload(source_age=-30)).quote("AAPL")


async def test_spread_check_off_does_not_need_bid_ask():
    assert await _inputs(_payload(bid=None, ask=None), spread="0").quote("AAPL")


def _bars(count, last=FRIDAY, volume=1_000_000, close="100"):
    days = []
    day = last
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return [
        PriceBar(timestamp=datetime(d.year, d.month, d.day, tzinfo=UTC), open=Decimal(close),
                 high=Decimal(close), low=Decimal(close), close=Decimal(close), volume=volume)
        for d in sorted(days)
    ]


@pytest.mark.parametrize(
    ("bars", "code"),
    [
        ([], "LIQUIDITY_UNKNOWN"),
        (_bars(19), "LIQUIDITY_UNKNOWN"),
        (_bars(20, last=FRIDAY - timedelta(days=1)), "LIQUIDITY_UNKNOWN"),  # missing Friday
        (_bars(20, volume=100), "LOW_LIQUIDITY"),
    ],
    ids=["none", "too-few", "out-of-date", "thin"],
)
def test_liquidity_rejections(bars, code):
    with pytest.raises(EntryInputError) as exc_info:
        _inputs(None, adv="20000000").liquidity("AAPL", bars)
    assert exc_info.value.code == code


def test_liquidity_passes_and_ignores_todays_bar():
    today = datetime(2026, 10, 19, tzinfo=UTC)
    thin_today = PriceBar(timestamp=today, open=Decimal("1"), high=Decimal("1"), low=Decimal("1"),
                          close=Decimal("1"), volume=1)
    _inputs(None, adv="20000000").liquidity("AAPL", _bars(20) + [thin_today])
    _inputs(None, adv="0").liquidity("AAPL", [])  # check switched off


async def test_unreadable_bars_are_liquidity_unknown():
    @asynccontextmanager
    async def broken_sessions():
        raise RuntimeError("db down")
        yield

    inputs = _inputs(_payload(), adv="20000000")
    inputs._session_factory = broken_sessions
    with pytest.raises(EntryInputError, match="LIQUIDITY_UNKNOWN"):
        await inputs.check("AAPL")


# --- manual and strategy entries get the same decision ---------------------


def _request(strategy_id) -> TradeRequest:
    return TradeRequest(
        trade_id=uuid.uuid4(), symbol="AAPL", direction="BUY", quantity=Decimal("10"),
        entry_price=Decimal("100"), stop_loss_price=Decimal("98"),
        account_balance=Decimal("100000"), strategy_id=strategy_id,
    )


async def _decision(payload, kwargs, strategy_id) -> str:
    broker = MockBroker()
    await broker.connect()
    broker.place_order = AsyncMock(wraps=broker.place_order)
    inputs = _inputs(payload, adv="20000000", **kwargs)
    inputs.daily_bars = AsyncMock(return_value=_bars(20, volume=10**7))
    manager = OrderManager(broker, RiskManager(), entry_inputs=inputs, order_retry_attempts=1)
    try:
        await manager.submit_order(_request(strategy_id))
    except RiskRejectionError as exc:
        broker.place_order.assert_not_awaited()
        return exc.reason
    return "APPROVED"


@pytest.mark.parametrize(("payload", "kwargs", "code"), [c[1:] for c in BAD_QUOTES],
                         ids=[c[0] for c in BAD_QUOTES])
async def test_order_manager_rejects_manual_and_strategy_entries_alike(payload, kwargs, code):
    manual = await _decision(payload, kwargs, None)
    strategy = await _decision(payload, kwargs, uuid.uuid4())
    assert manual == strategy
    assert manual.startswith(f"{code}: ")


async def test_thin_daily_volume_rejects_manual_and_strategy_alike():
    async def decide(strategy_id):
        broker = MockBroker()
        await broker.connect()
        inputs = _inputs(_payload(), adv="20000000")
        inputs.daily_bars = AsyncMock(return_value=_bars(20, volume=10))
        manager = OrderManager(broker, RiskManager(), entry_inputs=inputs, order_retry_attempts=1)
        with pytest.raises(RiskRejectionError) as exc_info:
            await manager.submit_order(_request(strategy_id))
        return exc_info.value.reason

    assert await decide(None) == await decide(uuid.uuid4())
    assert (await decide(None)).startswith("LOW_LIQUIDITY")


async def test_approved_entry_records_the_quote_in_the_audit_entry(monkeypatch):
    from app.core.execution import order_manager as om_module

    audit = MagicMock()
    monkeypatch.setattr(om_module, "audit_logger", audit)
    assert await _decision(_payload(), {}, None) == "APPROVED"
    pre = next(c for c in audit.info.call_args_list if c.args[0] == "PRE_SUBMISSION")
    assert pre.kwargs["extra"]["quote_data_mode"] == "live"
    assert pre.kwargs["extra"]["quote_received_at"] == NOW.isoformat()
