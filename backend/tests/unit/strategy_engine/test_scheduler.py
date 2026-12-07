"""Unit tests for StrategyScheduler (B7): window, completed bars, fresh prices, one action per signal."""

import json
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from app.brokers.base import OrderResult, PriceBar
from app.core.execution.entry_inputs import EntryInputs
from app.core.execution.order_close import CloseOutcome
from app.core.execution.order_entry import EntryStateUnknownError
from app.core.market_calendar import ET
from app.core.risk.costs import PLANS, CostModel
from app.core.risk.growth import GrowthPolicy
from app.core.risk.manager import RiskManager, RiskRejectionError
from app.core.strategy_engine.base import Signal
from app.core.strategy_engine.scheduler import (
    _CONSECUTIVE_MISS_ESCALATION_THRESHOLD,
    StrategyScheduler,
)
from app.db.models.trade import TradeStatus
from tests.unit.execution.test_entry_inputs import BAD_QUOTES
from tests.unit.execution.test_entry_inputs import _inputs as _quote_inputs

STRATEGY_ID = uuid.uuid4()
MONDAY_11AM = datetime(2026, 10, 19, 11, 0, tzinfo=ET)
MONDAY_8AM = datetime(2026, 10, 19, 8, 0, tzinfo=ET)
SATURDAY = datetime(2026, 10, 17, 11, 0, tzinfo=ET)
FRIDAY = date(2026, 10, 16)


def _bar(day: date, close: str = "100") -> PriceBar:
    return PriceBar(
        timestamp=datetime(day.year, day.month, day.day, tzinfo=UTC),
        open=Decimal(close),
        high=Decimal(close),
        low=Decimal(close),
        close=Decimal(close),
        volume=1000,
    )


class FakeSession:
    async def commit(self) -> None:
        pass


@asynccontextmanager
async def _factory():
    yield FakeSession()


class FakeSignalRepo:
    def __init__(self, claims: list):
        self.claims = claims
        self.outcomes: list[tuple] = []

    async def claim(self, **kwargs):
        self.claims.append(kwargs)
        return uuid.uuid4() if len(self.claims) == 1 else None

    async def set_outcome(self, signal_id, outcome, detail=None, trade_id=None):
        self.outcomes.append((outcome, detail, trade_id))


class FakeTradeRepo:
    active = False
    trade = None

    def __init__(self, _session):
        pass

    async def has_active_trade(self, symbol):
        return FakeTradeRepo.active

    async def get_active_trade(self, symbol):
        return FakeTradeRepo.trade


def _price_json(price="150", age=0, bid=None, ask=None) -> str:
    stamp = datetime.now(UTC) - timedelta(seconds=age)
    payload = {
        "price": price, "timestamp": stamp.isoformat(), "source_timestamp": stamp.isoformat(),
        "data_mode": "live",
    }
    if bid is not None:
        payload.update(bid=bid, ask=ask)
    return json.dumps(payload)


def _make(clock_now=MONDAY_11AM, **kwargs):
    claims: list = []
    signals = FakeSignalRepo(claims)
    FakeTradeRepo.active = False
    FakeTradeRepo.trade = None
    sched = StrategyScheduler(
        registry=AsyncMock(),
        broker=AsyncMock(),
        risk_manager=AsyncMock(),
        cache=AsyncMock(),
        session_factory=_factory,
        order_manager=AsyncMock(),
        clock=lambda: clock_now,
        signal_repo_factory=lambda _s: signals,
        trade_repo_factory=FakeTradeRepo,
        **kwargs,
    )
    sched._broker.is_connected = lambda: True
    sched._risk_manager.fit_quantity = lambda quantity, *_: quantity
    sched._order_manager.submit_order.return_value = (None, _broker_result())
    sched._broker.get_account_summary = AsyncMock(
        return_value=SimpleNamespace(net_liquidation=Decimal("100000"))
    )
    sched._cache.get = AsyncMock(return_value=_price_json())
    sched._fetch_db_bars = AsyncMock(return_value=[_bar(FRIDAY)])
    sched._signals = signals
    return sched


def _broker_result(status="FILLED", filled="10", broker_id="1", error=None) -> OrderResult:
    return OrderResult(
        trade_id=uuid.uuid4(), broker_order_id=broker_id, status=status,
        filled_quantity=Decimal(filled), avg_fill_price=Decimal("150"), error_message=error,
        timestamp=datetime.now(UTC),
    )


def _buy_strategy(quantity=10):
    strategy = AsyncMock()
    strategy.min_history_bars = lambda: 0
    strategy.required_extra_symbols = lambda: []
    strategy.needs_intraday = False
    strategy.generate_signal = AsyncMock(
        return_value=Signal(
            symbol="AAPL",
            action="BUY",
            entry_price=Decimal("150"),
            stop_loss_price=Decimal("145"),
            quantity=quantity,
            timestamp=datetime.now(UTC),
        )
    )
    strategy.calculate_position_size = AsyncMock(return_value=quantity)
    return strategy


def _buy_signal():
    return Signal(
        symbol="AAPL", action="BUY", entry_price=Decimal("150"), stop_loss_price=Decimal("145"),
        quantity=10, timestamp=datetime.now(UTC),
    )


def _sell_strategy():
    strategy = _buy_strategy()
    strategy.generate_signal.return_value = Signal(
        symbol="AAPL",
        action="SELL",
        entry_price=Decimal("150"),
        stop_loss_price=Decimal("155"),
        quantity=10,
        timestamp=datetime.now(UTC),
    )
    return strategy


def _own_trade(status=TradeStatus.OPEN, strategy_id=STRATEGY_ID):
    FakeTradeRepo.active = True
    FakeTradeRepo.trade = SimpleNamespace(id=uuid.uuid4(), status=status, strategy_id=strategy_id)
    return FakeTradeRepo.trade


def _mock_strategy():
    strategy = AsyncMock()
    strategy.min_history_bars = lambda: 0
    return strategy


async def _run(sched, strategy, symbol="AAPL"):
    await sched._run_strategy_for_symbol(
        strategy=strategy,
        strategy_id=STRATEGY_ID,
        symbol=symbol,
        account_balance=Decimal("100000"),
    )


# --- window / gating -------------------------------------------------------


@pytest.mark.parametrize("now", [MONDAY_8AM, SATURDAY])
async def test_outside_window_loads_no_strategies(now):
    sched = _make(now)
    sched._load_enabled_strategies = AsyncMock(return_value=[])
    await sched._run_cycle()
    sched._load_enabled_strategies.assert_not_awaited()
    assert sched.last_cycle_at is None


async def test_inside_window_sets_last_cycle_at():
    sched = _make()
    sched._load_enabled_strategies = AsyncMock(return_value=[])
    await sched._run_cycle()
    sched._load_enabled_strategies.assert_awaited_once()
    assert sched.last_cycle_at is not None


async def test_paused_skips_cycle():
    sched = _make(is_paused=AsyncMock(return_value=True))
    sched._load_enabled_strategies = AsyncMock(return_value=[])
    await sched._run_cycle()
    sched._load_enabled_strategies.assert_not_awaited()


async def test_disconnected_broker_skips_cycle():
    sched = _make()
    sched._broker.is_connected = lambda: False
    sched._load_enabled_strategies = AsyncMock(return_value=[])
    await sched._run_cycle()
    sched._load_enabled_strategies.assert_not_awaited()


async def test_zero_balance_skips_cycle():
    sched = _make()
    sched._broker.get_account_summary = AsyncMock(
        return_value=SimpleNamespace(net_liquidation=Decimal("0"))
    )
    sched._load_enabled_strategies = AsyncMock(return_value=[])
    await sched._run_cycle()
    sched._load_enabled_strategies.assert_not_awaited()


# --- one action per signal -------------------------------------------------


async def test_always_buy_submits_once_across_three_cycles():
    sched = _make()
    strategy = _buy_strategy()
    for _ in range(3):
        await _run(sched, strategy)
    sched._order_manager.submit_order.assert_awaited_once()
    assert len(sched._signals.claims) == 3
    assert sched._signals.claims[0]["bar_date"] == FRIDAY
    assert sched._signals.outcomes[0][0] == "FILLED"
    assert sched._signals.outcomes[0][2] is not None


async def test_active_trade_blocks_submit_without_claim():
    sched = _make()
    FakeTradeRepo.active = True
    await _run(sched, _buy_strategy())
    sched._order_manager.submit_order.assert_not_awaited()
    assert sched._signals.claims == []


async def test_open_position_flag_reaches_strategy():
    sched = _make()
    FakeTradeRepo.active = True
    strategy = _buy_strategy()
    await _run(sched, strategy)
    assert strategy.generate_signal.await_args.args[0].open_position is True


async def test_risk_rejection_recorded():
    sched = _make()
    sched._order_manager.submit_order = AsyncMock(
        side_effect=RiskRejectionError("SYMBOL_ALREADY_ACTIVE: x", request=None)
    )
    await _run(sched, _buy_strategy())
    assert sched._signals.outcomes == [("RISK_REJECTED", "SYMBOL_ALREADY_ACTIVE: x", None)]


async def test_order_failure_recorded():
    sched = _make()
    sched._order_manager.submit_order = AsyncMock(side_effect=RuntimeError("boom"))
    await _run(sched, _buy_strategy())
    assert sched._signals.outcomes == [("ORDER_FAILED", "boom", None)]


async def test_zero_quantity_recorded():
    sched = _make()
    strategy = _buy_strategy(quantity=0)
    await _run(sched, strategy)
    sched._order_manager.submit_order.assert_not_awaited()
    assert sched._signals.outcomes[0][0] == "ZERO_QUANTITY"


# --- bars ------------------------------------------------------------------


async def test_stale_bars_do_not_submit():
    sched = _make()
    sched._fetch_db_bars = AsyncMock(return_value=[_bar(FRIDAY - timedelta(days=7))])
    await _run(sched, _buy_strategy())
    sched._order_manager.submit_order.assert_not_awaited()


async def test_bars_dated_today_are_excluded():
    NS = SimpleNamespace
    sched = _make()
    rows = [
        NS(time=datetime(2026, 10, 16, tzinfo=UTC), open=1, high=1, low=1, close=1,
           volume=1, bar_size="1 day"),
        NS(time=datetime(2026, 10, 19, tzinfo=UTC), open=2, high=2, low=2, close=2,
           volume=1, bar_size="1 day"),
    ]
    with patch("app.db.repositories.ohlcv_repo.OHLCVRepo") as repo_cls:
        repo_cls.return_value.get_bars = AsyncMock(return_value=rows)
        bars = await StrategyScheduler._fetch_db_bars(sched, "AAPL", date(2026, 10, 19))
    assert [b.close for b in bars] == [Decimal("1")]


async def test_bars_cached_per_symbol_and_day():
    sched = _make()
    await sched._get_historical_bars("AAPL")
    await sched._get_historical_bars("AAPL")
    sched._fetch_db_bars.assert_awaited_once()


# --- price -----------------------------------------------------------------


async def test_stale_price_does_not_submit():
    sched = _make()
    sched._cache.get = AsyncMock(return_value=_price_json(age=600))
    await _run(sched, _buy_strategy())
    sched._order_manager.submit_order.assert_not_awaited()


async def test_price_without_timestamp_is_stale():
    sched = _make()
    sched._cache.get = AsyncMock(return_value=json.dumps({"price": "150"}))
    assert await sched._get_current_price("AAPL") is None


async def test_fresh_price_read_and_no_broker_data_calls():
    sched = _make()
    assert await sched._get_current_price("AAPL") == Decimal("150")
    sched._broker.get_historical_data.assert_not_called()


async def test_redis_error_returns_none():
    sched = _make()
    sched._cache.get = AsyncMock(side_effect=ConnectionError("redis down"))
    assert await sched._get_current_price("AAPL") is None


async def test_no_price_logs_warning_below_escalation_threshold():
    sched = _make()
    sched._get_current_price = AsyncMock(return_value=None)
    with patch("app.core.strategy_engine.scheduler.system_logger") as log:
        await _run(sched, _mock_strategy())
    log.warning.assert_called_once()
    log.error.assert_not_called()
    assert sched._consecutive_price_misses["AAPL"] == 1


async def test_no_price_escalates_to_error_after_threshold():
    sched = _make()
    sched._get_current_price = AsyncMock(return_value=None)
    sched._consecutive_price_misses["AAPL"] = _CONSECUTIVE_MISS_ESCALATION_THRESHOLD - 1
    with patch("app.core.strategy_engine.scheduler.system_logger") as log:
        await _run(sched, _mock_strategy())
    log.error.assert_called_once()


async def test_miss_counter_resets_once_price_is_found():
    sched = _make()
    sched._consecutive_price_misses["AAPL"] = 3
    strategy = _buy_strategy()
    strategy.generate_signal = AsyncMock(
        return_value=Signal(symbol="AAPL", action="HOLD", timestamp=datetime.now(UTC))
    )
    await _run(sched, strategy)
    assert "AAPL" not in sched._consecutive_price_misses


# --- extra bars ------------------------------------------------------------


async def test_extra_bars_populated_for_required_symbol():
    sched = _make()
    strategy = _buy_strategy()
    strategy.required_extra_symbols = lambda: ["SPY"]
    await _run(sched, strategy)
    assert "SPY" in strategy.generate_signal.await_args.args[0].extra_bars


async def test_extra_symbol_equal_to_target_is_not_refetched():
    sched = _make()
    strategy = _buy_strategy()
    strategy.required_extra_symbols = lambda: ["AAPL"]
    await _run(sched, strategy)
    assert sched._fetch_db_bars.await_count == 1


async def test_missing_extra_bars_warn_but_continue():
    sched = _make()

    async def fetch(symbol, day):
        return [_bar(FRIDAY)] if symbol == "AAPL" else []

    sched._fetch_db_bars = AsyncMock(side_effect=fetch)
    strategy = _buy_strategy()
    strategy.required_extra_symbols = lambda: ["SPY"]
    await _run(sched, strategy)
    strategy.generate_signal.assert_awaited_once()


async def test_three_consecutive_failed_cycles_publish_scheduler_failing():
    import asyncio

    sched = _make(interval_seconds=0.01)
    sched._run_cycle = AsyncMock(side_effect=RuntimeError("boom"))
    published = []
    sched._cache.publish = AsyncMock(side_effect=lambda ch, msg: published.append(json.loads(msg)))
    await sched.start()
    await asyncio.sleep(0.2)
    await sched.stop()
    alerts = [m for m in published if m["payload"]["alert_type"] == "SCHEDULER_FAILING"]
    assert len(alerts) == 1


# --- growth mode: spread, liquidity, effective equity (I2) -----------------


def _with_inputs(sched, **kwargs):
    """Give sched the shared entry-input checks, reading its own fake cache."""
    sched._entry_inputs = EntryInputs(
        sched._cache, price_stale_seconds=120, clock=sched._clock, **kwargs
    )
    return sched


@pytest.mark.parametrize(
    ("bid", "ask", "claimed"),
    [
        ("100.00", "100.50", False),
        ("100.00", "100.01", True),
        (None, None, False),  # no bid/ask: unknown spread waits
        ("100.01", "100.00", False),  # crossed quote
    ],
)
async def test_spread_gate(bid, ask, claimed):
    sched = _with_inputs(_make(), max_spread_bps=Decimal("20"))
    sched._cache.get = AsyncMock(return_value=_price_json(bid=bid, ask=ask))
    await _run(sched, _buy_strategy())
    assert bool(sched._signals.claims) is claimed


@pytest.mark.parametrize(("payload", "kwargs", "code"), [c[1:] for c in BAD_QUOTES],
                         ids=[c[0] for c in BAD_QUOTES])
async def test_every_bad_quote_waits_unclaimed(payload, kwargs, code):
    sched = _make()
    sched._entry_inputs = _quote_inputs(payload, **kwargs)
    await sched._gate_and_claim(STRATEGY_ID, "AAPL", [_bar(FRIDAY)], _buy_signal(), False)
    assert sched._signals.claims == []
    assert any(k[0] == f"entry_input:{code}" for k in sched._warned)


@pytest.mark.parametrize(
    ("reason", "outcome"),
    [
        ("QUOTE_STALE: AAPL last trade 130s ago", "NOT_READY"),
        ("SPREAD_TOO_WIDE: AAPL spread 25 bps", "NOT_READY"),
        ("ENTRY_NOT_READY: reconciliation failed", "NOT_READY"),
        ("LOW_LIQUIDITY: AAPL thin", "RISK_REJECTED"),
        ("RISK_LIMIT_EXCEEDED: too big", "RISK_REJECTED"),
    ],
)
async def test_refusal_after_the_claim_keeps_passing_conditions_retryable(reason, outcome):
    sched = _make()
    sched._order_manager.submit_order = AsyncMock(side_effect=RiskRejectionError(reason, None))
    await _run(sched, _buy_strategy())
    assert sched._signals.claims[0]["reclaim_outcomes"] == ("NOT_READY",)
    assert sched._signals.outcomes[-1][:2] == (outcome, reason)


async def test_delayed_quote_waits_unclaimed():
    sched = _with_inputs(_make())
    stamp = datetime.now(UTC).isoformat()
    sched._cache.get = AsyncMock(return_value=json.dumps(
        {"price": "150", "timestamp": stamp, "source_timestamp": stamp, "data_mode": "delayed"}
    ))
    await _run(sched, _buy_strategy())
    assert sched._signals.claims == []
    sched._order_manager.submit_order.assert_not_awaited()


async def test_low_liquidity_is_ineligible():
    sched = _with_inputs(_make(), min_avg_dollar_volume=Decimal(10**9))
    await _run(sched, _buy_strategy())
    outcome, detail, _ = sched._signals.outcomes[0]
    assert outcome == "INELIGIBLE" and detail.startswith("LIQUIDITY_UNKNOWN")  # 1 bar, needs 20
    sched._order_manager.submit_order.assert_not_awaited()


async def test_thin_volume_is_ineligible():
    sched = _with_inputs(_make(), min_avg_dollar_volume=Decimal(10**9))
    days = [FRIDAY - timedelta(days=i) for i in range(30)]
    sched._fetch_db_bars = AsyncMock(return_value=[_bar(d) for d in sorted(days)])
    await _run(sched, _buy_strategy())
    outcome, detail, _ = sched._signals.outcomes[0]
    assert outcome == "INELIGIBLE" and detail.startswith("LOW_LIQUIDITY")


async def test_growth_mode_alert_only_on_change():
    growth = GrowthPolicy(True, Decimal("2000"), 2, frozenset())
    sched = _make(growth=growth)
    sched._load_enabled_strategies = AsyncMock(return_value=[])
    with patch("app.core.strategy_engine.scheduler.publish_system_alert", new=AsyncMock()) as alert:
        for equity in ("100", "100", "3000"):
            sched._broker.get_account_summary = AsyncMock(
                return_value=SimpleNamespace(net_liquidation=Decimal(equity))
            )
            await sched._run_cycle()
    alert.assert_awaited_once()
    assert alert.await_args.args[1] == "GROWTH_MODE_CHANGED"


async def test_capital_limit_sizes_from_limit():
    sched = _make(capital_limit=Decimal("100"))
    sched._broker.get_account_summary = AsyncMock(
        return_value=SimpleNamespace(net_liquidation=Decimal("100000"))
    )
    strategy = _buy_strategy(quantity=None)
    sched._registry = SimpleNamespace(is_registered=lambda _t: True, build=lambda _t, _c: strategy)
    sched._load_enabled_strategies = AsyncMock(
        return_value=[SimpleNamespace(id=STRATEGY_ID, type="x", config={"symbols": ["AAPL"]})]
    )
    await sched._run_cycle()
    assert strategy.calculate_position_size.await_args.args[0].account_balance == Decimal("100")


# --- intraday bars -----------------------------------------------------------


def _intraday_bar(hour: int, minute: int) -> PriceBar:
    return PriceBar(
        timestamp=datetime(2026, 10, 19, hour, minute, tzinfo=ET).astimezone(UTC),
        open=Decimal("100"), high=Decimal("101"), low=Decimal("99"), close=Decimal("100"),
        volume=1000, bar_size="5 mins",
    )


async def test_intraday_bars_reach_strategy_and_cache_per_bucket():
    sched = _make()
    strategy = _buy_strategy()
    strategy.needs_intraday = True
    # one bar from today, one stale bar from the previous session (dropped)
    stale = _intraday_bar(10, 0).model_copy(update={"timestamp": datetime(2026, 10, 16, 15, 0, tzinfo=UTC)})
    sched._broker.get_intraday_bars = AsyncMock(return_value=[stale, _intraday_bar(10, 0)])

    await _run(sched, strategy)
    await _run(sched, strategy)  # same 5-minute bucket: no second broker call

    sched._broker.get_intraday_bars.assert_awaited_once_with("AAPL")
    seen = strategy.generate_signal.await_args.args[0]
    assert [b.timestamp for b in seen.intraday_bars] == [_intraday_bar(10, 0).timestamp]


async def test_new_bucket_fetches_again():
    clock = {"now": MONDAY_11AM}
    sched = _make()
    sched._clock = lambda: clock["now"]
    sched._broker.get_intraday_bars = AsyncMock(return_value=[_intraday_bar(10, 0)])
    await sched._get_intraday_bars("AAPL")
    clock["now"] = MONDAY_11AM + timedelta(minutes=5)
    await sched._get_intraday_bars("AAPL")
    assert sched._broker.get_intraday_bars.await_count == 2


async def test_no_intraday_bars_skips_strategy():
    sched = _make()
    strategy = _buy_strategy()
    strategy.needs_intraday = True
    sched._broker.get_intraday_bars = AsyncMock(return_value=[])
    await _run(sched, strategy)
    strategy.generate_signal.assert_not_awaited()


async def test_exit_deadline_flows_into_trade_request():
    sched = _make()
    strategy = _buy_strategy()
    deadline = datetime(2026, 10, 19, 15, 55, tzinfo=ET)
    strategy.generate_signal.return_value = strategy.generate_signal.return_value.model_copy(
        update={"exit_deadline": deadline}
    )
    await _run(sched, strategy)
    request = sched._order_manager.submit_order.await_args.args[0]
    assert request.exit_deadline == deadline


async def test_trade_request_carries_signal_and_strategy_config_refs():
    sched = _make()
    strategy = _buy_strategy()
    sched._config_hashes[STRATEGY_ID] = "c" * 64
    await _run(sched, strategy)
    refs = sched._order_manager.submit_order.await_args.args[0].input_refs
    assert refs["strategy_config_sha256"] == "c" * 64
    assert refs["signal_id"]
    assert refs["strategy_type"] == type(strategy).__name__


async def test_strategy_size_is_shrunk_so_fees_fit_inside_one_percent():
    sched = _make()
    sched._risk_manager = RiskManager(cost_model=CostModel(PLANS["ibkr_fixed"], Decimal("5")))
    await _run(sched, _buy_strategy(quantity=200))  # 200 x $5 is exactly 1% of 100k before fees
    request = sched._order_manager.submit_order.await_args.args[0]
    assert request.quantity == sched._risk_manager.max_quantity(
        Decimal("100000"), Decimal("150"), Decimal("145")
    )
    assert request.quantity < 200


@pytest.mark.parametrize(
    ("result", "outcome", "detail"),
    [
        (_broker_result("REJECTED", "0", error="no permissions"), "REJECTED", "no permissions"),
        (_broker_result("WORKING", "0"), "WORKING", None),
        (_broker_result("PARTIAL", "4"), "PARTIAL", None),
        (_broker_result("ERROR", "0"), "UNKNOWN", None),
    ],
)
async def test_signal_log_shows_what_the_broker_did(result, outcome, detail):
    sched = _make()
    sched._order_manager.submit_order.return_value = (None, result)
    await _run(sched, _buy_strategy())
    recorded, recorded_detail, trade_id = sched._signals.outcomes[0]
    assert (recorded, recorded_detail) == (outcome, detail)
    assert trade_id is not None


async def test_uncertain_submission_is_logged_unknown_with_its_trade():
    sched = _make()
    sched._order_manager.submit_order.side_effect = EntryStateUnknownError("gateway gone")
    await _run(sched, _buy_strategy())
    recorded, _, trade_id = sched._signals.outcomes[0]
    assert recorded == "UNKNOWN"
    assert trade_id is not None


async def test_invalidate_bars_returns_new_bars_same_day():
    sched = _make()
    OLD = [_bar(FRIDAY)]
    NEW = [_bar(date(2026, 10, 15)), _bar(FRIDAY)]
    sched._fetch_db_bars = AsyncMock(return_value=OLD)
    assert len(await sched._get_historical_bars("AAPL")) == 1
    sched._fetch_db_bars = AsyncMock(return_value=NEW)
    assert len(await sched._get_historical_bars("AAPL")) == 1
    sched.invalidate_bars("aapl")
    assert len(await sched._get_historical_bars("AAPL")) == 2


async def test_inflight_read_does_not_recache_after_invalidate():
    import asyncio

    sched = _make()
    OLD = [_bar(FRIDAY)]
    NEW = [_bar(date(2026, 10, 15)), _bar(FRIDAY)]
    started, release = asyncio.Event(), asyncio.Event()

    async def slow_fetch(symbol, day):
        started.set()
        await release.wait()
        return OLD

    sched._fetch_db_bars = slow_fetch
    task = asyncio.create_task(sched._get_historical_bars("AAPL"))
    await started.wait()
    sched.invalidate_bars("AAPL")
    release.set()
    assert len(await task) == 1
    sched._fetch_db_bars = AsyncMock(return_value=NEW)
    assert len(await sched._get_historical_bars("AAPL")) == 2


# --- short history warning -----------------------------------------------------


def _short_history_calls(warn) -> list:
    return [c for c in warn.call_args_list if c.kwargs.get("extra", {}).get("kind") == "short_history"]


async def test_short_history_warns_once_per_symbol_per_day(monkeypatch):
    from app.monitoring.logger import system_logger

    warn = MagicMock()
    monkeypatch.setattr(system_logger, "warning", warn)
    sched = _make()
    strategy = _buy_strategy()
    strategy.min_history_bars = lambda: 5
    await _run(sched, strategy)
    await _run(sched, strategy)
    assert len(_short_history_calls(warn)) == 1
    assert strategy.generate_signal.await_count == 2


async def test_short_extra_symbol_bars_warn(monkeypatch):
    from app.monitoring.logger import system_logger

    warn = MagicMock()
    monkeypatch.setattr(system_logger, "warning", warn)
    bars_by_symbol = {
        "AAPL": [_bar(date(2026, 10, 15)), _bar(FRIDAY)],
        "SPY": [_bar(FRIDAY)],
    }
    sched = _make()
    sched._fetch_db_bars = AsyncMock(side_effect=lambda sym, day: bars_by_symbol[sym])
    strategy = _buy_strategy()
    strategy.min_history_bars = lambda: 2
    strategy.required_extra_symbols = lambda: ["SPY"]
    await _run(sched, strategy)
    assert len(_short_history_calls(warn)) == 1
    strategy.generate_signal.assert_awaited_once()


async def test_enough_history_no_short_warning(monkeypatch):
    from app.monitoring.logger import system_logger

    warn = MagicMock()
    monkeypatch.setattr(system_logger, "warning", warn)
    sched = _make()
    strategy = _buy_strategy()
    strategy.min_history_bars = lambda: 1
    await _run(sched, strategy)
    assert _short_history_calls(warn) == []


async def test_zero_primary_bars_no_short_history_and_no_signal(monkeypatch):
    from app.monitoring.logger import system_logger

    warn = MagicMock()
    monkeypatch.setattr(system_logger, "warning", warn)
    sched = _make()
    sched._fetch_db_bars = AsyncMock(return_value=[])
    strategy = _buy_strategy()
    strategy.min_history_bars = lambda: 5
    await _run(sched, strategy)
    assert _short_history_calls(warn) == []
    strategy.generate_signal.assert_not_awaited()
    assert ("no_bars", "AAPL", date(2026, 10, 19)) in sched._warned


async def test_missing_extra_bars_keep_warning_and_signal(monkeypatch):
    from app.monitoring.logger import system_logger

    warn = MagicMock()
    monkeypatch.setattr(system_logger, "warning", warn)
    sched = _make()

    async def fetch(symbol, day):
        return [_bar(FRIDAY)] if symbol == "AAPL" else []

    sched._fetch_db_bars = AsyncMock(side_effect=fetch)
    strategy = _buy_strategy()
    strategy.min_history_bars = lambda: 1
    strategy.required_extra_symbols = lambda: ["SPY"]
    await _run(sched, strategy)
    assert _short_history_calls(warn) == []
    messages = [c.args[0] for c in warn.call_args_list if c.args]
    assert sum("no usable bars for required extra symbol" in m for m in messages) == 1
    strategy.generate_signal.assert_awaited_once()


# --- SELL closes the strategy's own OPEN trade -------------------------------


async def test_sell_closes_own_open_trade():
    sched = _make()
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    trade = _own_trade()
    await _run(sched, _sell_strategy())
    sched._order_manager.close_position.assert_awaited_once_with(trade.id, "SIGNAL_EXIT")
    assert sched._signals.outcomes == [("EXIT_CLOSED", None, trade.id)]
    assert sched._signals.claims[0]["action"] == "SELL"
    sched._order_manager.submit_order.assert_not_awaited()


async def test_sell_without_active_trade_is_hold():
    sched = _make()
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    await _run(sched, _sell_strategy())
    assert sched._signals.claims == []
    assert sched._signals.outcomes == []
    sched._order_manager.close_position.assert_not_awaited()
    sched._order_manager.submit_order.assert_not_awaited()


@pytest.mark.parametrize("other_strategy_id", [uuid.uuid4(), None])
async def test_sell_ignores_foreign_or_manual_trade(other_strategy_id):
    sched = _make()
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    _own_trade(strategy_id=other_strategy_id)
    await _run(sched, _sell_strategy())
    sched._order_manager.close_position.assert_not_awaited()
    assert sched._signals.claims == []


async def test_sell_ignores_trade_not_open():
    sched = _make()
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    _own_trade(status=TradeStatus.SUBMITTED)
    await _run(sched, _sell_strategy())
    sched._order_manager.close_position.assert_not_awaited()
    assert sched._signals.claims == []


async def test_sell_skips_spread_and_liquidity_gates():
    sched = _with_inputs(
        _make(), max_spread_bps=Decimal("20"), min_avg_dollar_volume=Decimal(10**9)
    )
    sched._cache.get = AsyncMock(return_value=_price_json(bid="100.00", ask="100.50"))
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    trade = _own_trade()
    await _run(sched, _sell_strategy())
    sched._order_manager.close_position.assert_awaited_once_with(trade.id, "SIGNAL_EXIT")
    sched._order_manager.submit_order.assert_not_awaited()


async def test_sell_close_error_records_exit_failed():
    sched = _make()
    sched._order_manager.close_position = AsyncMock(side_effect=RuntimeError("boom"))
    trade = _own_trade()
    await _run(sched, _sell_strategy())
    assert sched._signals.outcomes == [("EXIT_FAILED", "boom", trade.id)]


async def test_sell_market_closed_outcome():
    sched = _make()
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.MARKET_CLOSED)
    trade = _own_trade()
    await _run(sched, _sell_strategy())
    assert sched._signals.outcomes == [("EXIT_MARKET_CLOSED", None, trade.id)]


# --- a failed or deferred signal exit is retried the same day -----------------


class RowSignalRepo(FakeSignalRepo):
    """One row per dedupe key with its outcome; honors reclaim_outcomes like SignalRepo.claim."""

    def __init__(self):
        super().__init__([])
        self.rows: dict[tuple, dict] = {}
        self.by_id: dict[uuid.UUID, dict] = {}

    async def claim(self, *, reclaim_outcomes=(), **kwargs):
        self.claims.append({**kwargs, "reclaim_outcomes": reclaim_outcomes})
        key = (kwargs["strategy_id"], kwargs["symbol"].upper(), kwargs["bar_date"], kwargs["action"])
        row = self.rows.get(key)
        if row is None:
            row = self.rows[key] = {"id": uuid.uuid4(), "outcome": "CLAIMED"}
            self.by_id[row["id"]] = row
            return row["id"]
        if row["outcome"] in reclaim_outcomes:
            row.update(outcome="CLAIMED", detail=None, trade_id=None)
            return row["id"]
        return None

    async def set_outcome(self, signal_id, outcome, detail=None, trade_id=None):
        await super().set_outcome(signal_id, outcome, detail, trade_id)
        self.by_id[signal_id].update(outcome=outcome, detail=detail, trade_id=trade_id)


def _with_rows(sched) -> RowSignalRepo:
    rows = RowSignalRepo()
    sched._signal_repo_factory = lambda _s: rows
    sched._signals = rows
    return rows


def _system_alerts(sched) -> list[dict]:
    return [
        json.loads(c.args[1])["payload"]
        for c in sched._cache.publish.await_args_list
        if c.args[0] == "system_alerts"
    ]


async def test_sell_close_error_is_retried_next_run_and_alerts():
    sched = _make()
    rows = _with_rows(sched)
    sched._order_manager.close_position = AsyncMock(
        side_effect=[RuntimeError("boom"), RuntimeError("boom"), CloseOutcome.CLOSED]
    )
    trade = _own_trade()
    strategy = _sell_strategy()
    for _ in range(4):
        await _run(sched, strategy)
    assert sched._order_manager.close_position.await_count == 3
    assert [o[0] for o in rows.outcomes] == ["EXIT_FAILED", "EXIT_FAILED", "EXIT_CLOSED"]
    assert len(rows.rows) == 1
    alerts = _system_alerts(sched)
    assert len(alerts) == 1
    assert alerts[0]["alert_type"] == "CLOSE_FAILED"
    assert alerts[0]["symbol"] == "AAPL"
    assert alerts[0]["trade_id"] == str(trade.id)
    assert alerts[0]["exit_reason"] == "SIGNAL_EXIT"
    assert alerts[0]["error"] == "boom"


async def test_sell_failed_exit_left_closing_goes_to_reconciler():
    sched = _make()
    rows = _with_rows(sched)
    trade = _own_trade()

    async def fail_leaving_closing(*_args):
        trade.status = TradeStatus.CLOSING
        return CloseOutcome.FAILED

    sched._order_manager.close_position = AsyncMock(side_effect=fail_leaving_closing)
    strategy = _sell_strategy()
    await _run(sched, strategy)
    await _run(sched, strategy)
    sched._order_manager.close_position.assert_awaited_once()
    assert rows.outcomes == [("EXIT_FAILED", None, trade.id)]
    assert _system_alerts(sched) == []


@pytest.mark.parametrize(
    "first", [CloseOutcome.MARKET_CLOSED, CloseOutcome.FAILED, CloseOutcome.NOT_LEADER]
)
async def test_sell_deferred_or_failed_exit_is_retried_next_run(first):
    sched = _make()
    rows = _with_rows(sched)
    sched._order_manager.close_position = AsyncMock(side_effect=[first, CloseOutcome.CLOSED])
    trade = _own_trade()
    strategy = _sell_strategy()
    await _run(sched, strategy)
    await _run(sched, strategy)
    assert sched._order_manager.close_position.await_count == 2
    assert rows.outcomes == [
        (f"EXIT_{first.value}", None, trade.id),
        ("EXIT_CLOSED", None, trade.id),
    ]
    assert _system_alerts(sched) == []


@pytest.mark.parametrize(
    "first", [CloseOutcome.CLOSED, CloseOutcome.PENDING_EXIT, CloseOutcome.NOT_OPEN]
)
async def test_sell_settled_exit_blocks_second_sell_same_day(first):
    sched = _make()
    rows = _with_rows(sched)
    sched._order_manager.close_position = AsyncMock(return_value=first)
    _own_trade()
    strategy = _sell_strategy()
    await _run(sched, strategy)
    await _run(sched, strategy)
    sched._order_manager.close_position.assert_awaited_once()
    assert [o[0] for o in rows.outcomes] == [f"EXIT_{first.value}"]
    assert rows.claims[1]["reclaim_outcomes"] == (
        "EXIT_FAILED", "EXIT_MARKET_CLOSED", "EXIT_NOT_LEADER"
    )


async def test_sell_in_flight_claim_blocks_second_sell():
    sched = _make()
    rows = _with_rows(sched)
    await rows.claim(strategy_id=STRATEGY_ID, symbol="AAPL", bar_date=FRIDAY, action="SELL")
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    _own_trade()
    await _run(sched, _sell_strategy())
    sched._order_manager.close_position.assert_not_awaited()
    assert rows.outcomes == []


async def test_buy_claim_does_not_reclaim_failed_order():
    sched = _make()
    rows = _with_rows(sched)
    sched._order_manager.submit_order = AsyncMock(side_effect=RuntimeError("boom"))
    strategy = _buy_strategy()
    await _run(sched, strategy)
    await _run(sched, strategy)
    sched._order_manager.submit_order.assert_awaited_once()
    assert [o[0] for o in rows.outcomes] == ["ORDER_FAILED"]
    assert all(c["reclaim_outcomes"] == ("NOT_READY",) for c in rows.claims)  # not ORDER_FAILED


# --- entry readiness ---------------------------------------------------------


async def test_blocked_entries_leave_the_buy_signal_unclaimed():
    sched = _make(entry_blocked=AsyncMock(return_value="reconciliation failed"))
    await _run(sched, _buy_strategy())
    sched._order_manager.submit_order.assert_not_awaited()
    assert sched._signals.claims == []
    assert ("entries_blocked", "AAPL", date(2026, 10, 19)) in sched._warned


async def test_blocked_entries_still_run_signal_exits():
    sched = _make(entry_blocked=AsyncMock(return_value="reconciliation failed"))
    sched._order_manager.close_position = AsyncMock(return_value=CloseOutcome.CLOSED)
    trade = _own_trade()
    await _run(sched, _sell_strategy())
    sched._order_manager.close_position.assert_awaited_once_with(trade.id, "SIGNAL_EXIT")
