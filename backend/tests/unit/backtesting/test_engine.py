"""
Unit tests for BacktestingEngine (15.1 / 15.2).

Covers: run() with no trades, BUY entry + take-profit exit, stop-loss exit,
end-of-data close, metrics computation, invalid input handling.
"""

from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "..", ".."))

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from app.brokers.base import PriceBar
from app.core.backtesting.engine import BacktestingEngine
from app.core.risk.manager import RiskManager
from app.core.strategy_engine.base import BaseStrategy, MarketData, RiskParams, Signal

_TS = datetime(2025, 1, 1, tzinfo=UTC)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _bar(
    i: int,
    open_: float,
    high: float,
    low: float,
    close: float,
) -> PriceBar:
    ts = datetime(2025, 1, 1, tzinfo=UTC) + timedelta(days=i)
    return PriceBar(
        timestamp=ts,
        open=Decimal(str(open_)),
        high=Decimal(str(high)),
        low=Decimal(str(low)),
        close=Decimal(str(close)),
        volume=100_000,
        bar_size="1 day",
    )


def _steady_bars(count: int, price: float = 100.0, trend: float = 0.0) -> list[PriceBar]:
    bars = []
    p = price
    for i in range(count):
        bars.append(_bar(i, open_=p, high=p + 0.5, low=p - 0.5, close=p + trend))
        p += trend
    return bars


# ---------------------------------------------------------------------------
# Stub strategy implementations
# ---------------------------------------------------------------------------


class AlwaysHoldStrategy(BaseStrategy):
    """Never fires a signal — used to test the no-trade case."""

    async def generate_signal(self, data: MarketData) -> Signal:
        return Signal(symbol=data.symbol, action="HOLD", timestamp=data.timestamp)

    async def calculate_position_size(self, params: RiskParams) -> int:
        return 10

    def get_config_schema(self) -> dict:
        return {}


class BuyOnBarNStrategy(BaseStrategy):
    """Fires a BUY signal on the Nth bar (1-indexed), then HOLDs."""

    def __init__(self, fire_on_bar: int, stop_pct: float = 0.03) -> None:
        self._fire_on = fire_on_bar
        self._stop_pct = stop_pct
        self._calls = 0

    async def generate_signal(self, data: MarketData) -> Signal:
        self._calls += 1
        if self._calls == self._fire_on:
            entry = data.current_price
            stop = entry * Decimal(str(1 - self._stop_pct))
            tp = entry * Decimal(str(1 + self._stop_pct * 2.5))  # 2.5:1 R:R
            return Signal(
                symbol=data.symbol,
                action="BUY",
                entry_price=entry,
                stop_loss_price=stop.quantize(Decimal("0.01")),
                take_profit_price=tp.quantize(Decimal("0.01")),
                timestamp=data.timestamp,
            )
        return Signal(symbol=data.symbol, action="HOLD", timestamp=data.timestamp)

    async def calculate_position_size(self, params: RiskParams) -> int:
        return 5

    def get_config_schema(self) -> dict:
        return {}


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.fixture
def risk_manager() -> RiskManager:
    return RiskManager()


@pytest.mark.asyncio
async def test_no_trades_returns_empty_metrics(risk_manager: RiskManager) -> None:
    """AlwaysHoldStrategy should produce zero trades and zeroed metrics."""
    strategy = AlwaysHoldStrategy()
    engine = BacktestingEngine(strategy, risk_manager)
    bars = _steady_bars(50, price=200.0)

    result = await engine.run(bars, symbol="TEST", account_balance=Decimal("100000"))

    assert result.symbol == "TEST"
    assert len(result.trades) == 0
    assert result.metrics is not None
    assert result.metrics.trade_count == 0
    assert result.metrics.win_rate_pct == 0.0
    assert result.metrics.total_return == Decimal("0")
    assert result.metrics.max_drawdown_pct == 0.0


@pytest.mark.asyncio
async def test_raises_on_too_few_bars(risk_manager: RiskManager) -> None:
    """Engine requires at least 2 bars to run."""
    strategy = AlwaysHoldStrategy()
    engine = BacktestingEngine(strategy, risk_manager)

    with pytest.raises(ValueError, match="2 bars"):
        await engine.run([_bar(0, 100, 101, 99, 100)], symbol="X", account_balance=Decimal("10000"))


@pytest.mark.asyncio
async def test_take_profit_exit(risk_manager: RiskManager) -> None:
    """Trade opened on bar 3, price surges above take-profit on bar 8."""
    strategy = BuyOnBarNStrategy(fire_on_bar=2)  # signal on 2nd call = bar index 2
    engine = BacktestingEngine(strategy, risk_manager)

    # Build bars: entry around 100, then rally well past take-profit
    bars = [
        _bar(0, 100, 100.5, 99.5, 100),  # bar 0
        _bar(1, 100, 100.5, 99.5, 100),  # bar 1 — signal fires here
        _bar(2, 100, 100.5, 99.5, 100),  # bar 2 — fill at open (100)
        _bar(3, 100, 115, 99.5, 114),    # bar 3 — high=115, take-profit ~107.5 hit
        _bar(4, 114, 115, 113, 114),     # bar 4
    ]

    result = await engine.run(bars, symbol="RALLY", account_balance=Decimal("100000"))

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exit_reason == "TAKE_PROFIT"
    assert trade.pnl is not None and trade.pnl > 0
    assert result.metrics is not None
    assert result.metrics.win_count == 1
    assert result.metrics.win_rate_pct == 100.0


@pytest.mark.asyncio
async def test_stop_loss_exit(risk_manager: RiskManager) -> None:
    """Trade opened and then price falls through stop-loss."""
    strategy = BuyOnBarNStrategy(fire_on_bar=2, stop_pct=0.05)
    engine = BacktestingEngine(strategy, risk_manager)

    bars = [
        _bar(0, 100, 100.5, 99.5, 100),
        _bar(1, 100, 100.5, 99.5, 100),   # signal
        _bar(2, 100, 100.5, 99.5, 100),   # fill at 100
        _bar(3, 100, 100.5, 90, 91),      # low=90 < stop (~95) → stopped out
        _bar(4, 91, 92, 90, 91),
    ]

    result = await engine.run(bars, symbol="DUMP", account_balance=Decimal("100000"))

    assert len(result.trades) == 1
    trade = result.trades[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.pnl is not None and trade.pnl < 0
    assert result.metrics is not None
    assert result.metrics.loss_count == 1


@pytest.mark.asyncio
async def test_end_of_data_close(risk_manager: RiskManager) -> None:
    """Trade opened but no stop or target hit — closed at last bar close."""
    strategy = BuyOnBarNStrategy(fire_on_bar=2, stop_pct=0.5)  # wide stop won't trigger
    engine = BacktestingEngine(strategy, risk_manager)

    bars = [
        _bar(0, 100, 100.5, 99.5, 100),
        _bar(1, 100, 100.5, 99.5, 100),   # signal
        _bar(2, 100, 101, 99.8, 101),     # fill at 100
        _bar(3, 101, 102, 100, 102),      # minor moves — no exit
    ]

    result = await engine.run(bars, symbol="HOLD", account_balance=Decimal("100000"))

    assert len(result.trades) == 1
    assert result.trades[0].exit_reason == "END_OF_DATA"


@pytest.mark.asyncio
async def test_metrics_sharpe_ratio_non_zero_when_trades_exist(risk_manager: RiskManager) -> None:
    """Sharpe ratio should be computed (non-NaN) when trades produce returns."""
    strategy = BuyOnBarNStrategy(fire_on_bar=2)
    engine = BacktestingEngine(strategy, risk_manager)

    bars = [
        _bar(0, 100, 100.5, 99.5, 100),
        _bar(1, 100, 100.5, 99.5, 100),
        _bar(2, 100, 130, 99.5, 129),   # take-profit hit immediately
        _bar(3, 129, 130, 128, 129),
    ]

    result = await engine.run(bars, symbol="SHARP", account_balance=Decimal("100000"))
    assert result.metrics is not None
    assert result.metrics.sharpe_ratio == result.metrics.sharpe_ratio  # not NaN


@pytest.mark.asyncio
async def test_metadata_stored_in_result(risk_manager: RiskManager) -> None:
    """BacktestResult carries correct symbol, strategy_type, account_balance."""
    strategy = AlwaysHoldStrategy()
    engine = BacktestingEngine(strategy, risk_manager)
    bars = _steady_bars(10, price=50.0)

    result = await engine.run(
        bars,
        symbol="META",
        account_balance=Decimal("50000"),
        strategy_type="test_strategy",
        strategy_config={"foo": "bar"},
    )

    assert result.symbol == "META"
    assert result.strategy_type == "test_strategy"
    assert result.strategy_config == {"foo": "bar"}
    assert result.account_balance == Decimal("50000")


@pytest.mark.asyncio
async def test_max_drawdown_zero_with_no_trades(risk_manager: RiskManager) -> None:
    """No trades means drawdown is 0."""
    strategy = AlwaysHoldStrategy()
    engine = BacktestingEngine(strategy, risk_manager)
    bars = _steady_bars(20)

    result = await engine.run(bars, symbol="FLAT", account_balance=Decimal("10000"))
    assert result.metrics is not None
    assert result.metrics.max_drawdown_pct == 0.0


# ---------------------------------------------------------------------------
# Friction modelling — slippage + commission
# ---------------------------------------------------------------------------


def _rally_bars() -> list[PriceBar]:
    return [
        _bar(0, 100, 100.5, 99.5, 100),
        _bar(1, 100, 100.5, 99.5, 100),  # signal fires
        _bar(2, 100, 100.5, 99.5, 100),  # fill at open=100
        _bar(3, 100, 115, 99.5, 114),    # take-profit hit
        _bar(4, 114, 115, 113, 114),
    ]


@pytest.mark.asyncio
async def test_default_friction_reduces_pnl_versus_frictionless(
    risk_manager: RiskManager,
) -> None:
    """Default slippage+commission must leave the trade worse off than a
    frictionless run of the identical bars/strategy."""
    bars = _rally_bars()

    frictionless = BacktestingEngine(
        BuyOnBarNStrategy(fire_on_bar=2),
        risk_manager,
        slippage_pct=Decimal("0"),
        commission_per_trade=Decimal("0"),
    )
    realistic = BacktestingEngine(BuyOnBarNStrategy(fire_on_bar=2), risk_manager)

    frictionless_result = await frictionless.run(
        bars, symbol="X", account_balance=Decimal("100000")
    )
    realistic_result = await realistic.run(bars, symbol="X", account_balance=Decimal("100000"))

    assert realistic_result.trades[0].pnl < frictionless_result.trades[0].pnl


@pytest.mark.asyncio
async def test_commission_is_charged_on_entry_and_exit_legs(
    risk_manager: RiskManager,
) -> None:
    engine = BacktestingEngine(
        BuyOnBarNStrategy(fire_on_bar=2),
        risk_manager,
        slippage_pct=Decimal("0"),
        commission_per_trade=Decimal("2.50"),
    )
    result = await engine.run(_rally_bars(), symbol="X", account_balance=Decimal("100000"))

    trade = result.trades[0]
    assert trade.commission_paid == Decimal("5.00")  # entry + exit leg
    assert result.metrics is not None
    assert result.metrics.total_commission_paid == Decimal("5.00")


@pytest.mark.asyncio
async def test_slippage_makes_entry_fill_worse_than_raw_open(
    risk_manager: RiskManager,
) -> None:
    """A BUY entry fill must be slightly above the raw bar open (we pay more)."""
    engine = BacktestingEngine(
        BuyOnBarNStrategy(fire_on_bar=2),
        risk_manager,
        slippage_pct=Decimal("0.01"),  # 1% — exaggerated for a clear assertion
        commission_per_trade=Decimal("0"),
    )
    result = await engine.run(_rally_bars(), symbol="X", account_balance=Decimal("100000"))

    raw_open = Decimal("100")
    assert result.trades[0].entry_price > raw_open
    assert result.trades[0].entry_price == Decimal("101.00")  # 100 × 1.01


@pytest.mark.asyncio
async def test_zero_friction_matches_original_frictionless_behavior(
    risk_manager: RiskManager,
) -> None:
    """slippage_pct=0, commission_per_trade=0 reproduces the exact original
    (pre-friction) fill price and pnl — no behavior change for opt-outs."""
    engine = BacktestingEngine(
        BuyOnBarNStrategy(fire_on_bar=2),
        risk_manager,
        slippage_pct=Decimal("0"),
        commission_per_trade=Decimal("0"),
    )
    result = await engine.run(_rally_bars(), symbol="X", account_balance=Decimal("100000"))

    trade = result.trades[0]
    assert trade.entry_price == Decimal("100")
    assert trade.exit_price == trade.take_profit_price
    assert trade.commission_paid == Decimal("0")
    assert trade.pnl == (trade.exit_price - trade.entry_price) * trade.quantity


@pytest.mark.asyncio
async def test_risk_gate_decision_unaffected_by_slippage(risk_manager: RiskManager) -> None:
    """
    A trade sized to land exactly at the 1% risk limit on the raw (intended)
    price must still be accepted even with slippage enabled — gate decisions
    use the pre-slippage price, matching live OrderManager semantics.
    """

    class FixedQtyStrategy(BaseStrategy):
        async def generate_signal(self, data: MarketData) -> Signal:
            if data.current_price != Decimal("100"):
                return Signal(symbol=data.symbol, action="HOLD", timestamp=data.timestamp)
            return Signal(
                symbol=data.symbol,
                action="BUY",
                entry_price=data.current_price,
                stop_loss_price=Decimal("90"),   # risk = 10/share
                take_profit_price=Decimal("125"),
                timestamp=data.timestamp,
            )

        async def calculate_position_size(self, params: RiskParams) -> int:
            return 100  # 100 × $10 = $1000 = exactly 1% of $100k

        def get_config_schema(self) -> dict:
            return {}

    engine = BacktestingEngine(FixedQtyStrategy(), risk_manager)  # default friction
    bars = [
        _bar(0, 100, 100.5, 99.5, 100),
        _bar(1, 100, 100.5, 99.5, 100),  # signal fires (current_price == 100)
        _bar(2, 100, 100.5, 99.5, 100),  # fill at raw open=100
        _bar(3, 100, 130, 99.5, 129),
    ]

    result = await engine.run(bars, symbol="X", account_balance=Decimal("100000"))
    assert len(result.trades) == 1
    assert result.metrics is not None
    assert result.metrics.signals_rejected == 0


# ---------------------------------------------------------------------------
# Small-account realism
# ---------------------------------------------------------------------------


class FixedLevelsBuyStrategy(BaseStrategy):
    """BUYs on every call with fixed stop/target; sized by the 1% rule unless `quantity` is set."""

    def __init__(self, stop: str = "24.50", target: str = "26.00", quantity: int | None = None) -> None:
        self._stop, self._target, self._quantity = Decimal(stop), Decimal(target), quantity
        self.extra_lengths: list[int] = []
        self.bar_lengths: list[int] = []

    async def generate_signal(self, data: MarketData) -> Signal:
        self.extra_lengths.append(len(data.extra_bars.get("SPY", [])))
        self.bar_lengths.append(len(data.bars))
        return Signal(
            symbol=data.symbol, action="BUY", entry_price=data.current_price,
            stop_loss_price=self._stop, take_profit_price=self._target, timestamp=data.timestamp,
        )

    async def calculate_position_size(self, params: RiskParams) -> int:
        if self._quantity is not None:
            return self._quantity
        return int(params.account_balance * Decimal("0.01") / (params.entry_price - params.stop_loss_price))

    def get_config_schema(self) -> dict:
        return {}


def _winner_bars(count: int, high: float = 28.5) -> list[PriceBar]:
    return [_bar(i, 25.0, high, 24.8, 25.0) for i in range(count)]


@pytest.mark.asyncio
async def test_cost_model_charges_broker_fees_per_leg() -> None:
    from app.core.risk.costs import PLANS, CostModel

    engine = BacktestingEngine(
        FixedLevelsBuyStrategy(quantity=2), RiskManager(), slippage_pct=Decimal("0"),
        cost_model=CostModel(PLANS["ibkr_tiered"], Decimal("0")),
    )
    result = await engine.run(_winner_bars(5, high=26.5), "SCHB", Decimal("1000"))
    trade = result.trades[0]
    assert trade.commission_paid == Decimal("0.72")  # 0.36 per leg
    assert result.metrics.ending_balance == Decimal("1000") + result.metrics.total_return


@pytest.mark.asyncio
async def test_compound_sizes_later_trades_from_closed_pnl() -> None:
    def run(compound: bool):
        engine = BacktestingEngine(
            FixedLevelsBuyStrategy(target="28.00"), RiskManager(), slippage_pct=Decimal("0"),
            commission_per_trade=Decimal("0"), compound=compound,
        )
        return engine.run(_winner_bars(8), "SCHB", Decimal("1000"))

    fixed, compounded = (await run(False)).trades, (await run(True)).trades
    assert len(compounded) >= 2
    assert fixed[1].quantity == fixed[0].quantity
    assert compounded[1].quantity > compounded[0].quantity


@pytest.mark.asyncio
async def test_gap_below_stop_fills_at_open() -> None:
    from app.core.backtesting.engine import apply_slippage

    bars = [_bar(0, 25, 25.2, 24.8, 25), _bar(1, 25, 25.2, 24.8, 25), _bar(2, 25, 25.2, 24.8, 25),
            _bar(3, 23.0, 23.5, 22.5, 23.0)]
    slippage = Decimal("0.0005")
    engine = BacktestingEngine(FixedLevelsBuyStrategy(quantity=2), RiskManager(), slippage_pct=slippage)
    trade = (await engine.run(bars, "SCHB", Decimal("1000"))).trades[0]
    assert trade.exit_reason == "STOP_LOSS"
    assert trade.exit_price == apply_slippage(Decimal("23.0"), -1, slippage)


@pytest.mark.asyncio
async def test_extra_bars_never_show_the_future() -> None:
    strategy = FixedLevelsBuyStrategy(quantity=2)
    spy = _winner_bars(20)
    await BacktestingEngine(strategy, RiskManager()).run(
        _winner_bars(10), "SCHB", Decimal("1000"), extra_bars={"SPY": spy}
    )
    # Both series share dates, so each step sees exactly as many SPY bars as its own history.
    assert strategy.extra_lengths == strategy.bar_lengths


@pytest.mark.asyncio
async def test_priced_backtest_shrinks_size_so_fees_fit_inside_one_percent() -> None:
    """Same case as live: $1,000, $25 entry, $24.50 stop sizes 20 shares before fees, 17 after."""
    from app.core.risk.costs import PLANS, CostModel

    tiered = CostModel(PLANS["ibkr_tiered"], Decimal("5"))
    engine = BacktestingEngine(
        FixedLevelsBuyStrategy(), RiskManager(cost_model=tiered), slippage_pct=Decimal("0"),
        cost_model=tiered,
    )
    result = await engine.run(_winner_bars(5, high=26.5), "SCHB", Decimal("1000"))
    assert result.trades[0].quantity == 17
