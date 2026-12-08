"""Backtests apply live trading's capital, growth and exit rules, on one calendar."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal as D
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from app.brokers.base import PriceBar
from app.brokers.mock.client import MockBroker
from app.core.backtesting.engine import BacktestingEngine
from app.core.backtesting.portfolio_engine import PortfolioBacktestEngine, PortfolioSlot
from app.core.execution.order_manager import OrderManager
from app.core.risk.growth import GrowthPolicy
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest
from app.core.strategy_engine.base import BaseStrategy, MarketData, RiskParams, Signal
from app.db.models.trade import TradeStatus


def _bar(day: int, open_="25", high="25.1", low="24.9", close="25") -> PriceBar:
    return PriceBar(
        timestamp=datetime(2025, 1, 2, tzinfo=UTC) + timedelta(days=day),
        open=D(open_), high=D(high), low=D(low), close=D(close), volume=100_000, bar_size="1 day",
    )


class Scripted(BaseStrategy):
    """BUYs while flat from its first call (or once); SELLs on the days in `sell_on`."""

    def __init__(self, quantity=40, stop="24.75", target="30", sell_on=(), once=True):
        self.quantity, self.stop, self.target = quantity, D(stop), D(target)
        self.sell_on, self.once, self.bought = set(sell_on), once, False

    async def generate_signal(self, data: MarketData) -> Signal:
        action = "HOLD"
        if data.open_position:
            if data.timestamp in {_bar(d).timestamp for d in self.sell_on}:
                action = "SELL"
        elif not (self.once and self.bought):
            action, self.bought = "BUY", True
        return Signal(
            symbol=data.symbol, action=action, entry_price=data.current_price,
            stop_loss_price=self.stop, take_profit_price=self.target, timestamp=data.timestamp,
        )

    async def calculate_position_size(self, params: RiskParams) -> int:
        return self.quantity

    def get_config_schema(self) -> dict:
        return {}


def _slot(symbol, bars, **kw) -> PortfolioSlot:
    return PortfolioSlot(strategy=Scripted(**kw), symbol=symbol, bars=bars)


async def test_two_positions_cannot_spend_twice_the_account():
    bars = [_bar(d) for d in range(5)]
    engine = PortfolioBacktestEngine(RiskManager(), commission_per_trade=D("0"))
    result = await engine.run([_slot("AAA", bars), _slot("BBB", bars)], D("1000"))
    assert [len(r.trades) for r in result.per_strategy] == [1, 0]
    assert result.combined_metrics.rejections == {"NOTIONAL_LIMIT_EXCEEDED": 1}


def _growth(**kw) -> GrowthPolicy:
    args = {"enabled": True, "exit_equity": D("2000"), "max_open_positions": 1, "universe": frozenset()}
    return GrowthPolicy(**{**args, **kw})


@pytest.mark.parametrize(
    ("held_symbol", "held_qty", "quantity", "growth", "expected"),
    [
        ("AAPL", 2, 2, None, "SYMBOL_ALREADY_ACTIVE"),
        ("MSFT", 39, 2, None, "NOTIONAL_LIMIT_EXCEEDED"),
        ("MSFT", 2, 2, _growth(), "GROWTH_MAX_POSITIONS"),
        (None, 0, 2, _growth(universe=frozenset({"SCHB"})), "GROWTH_SYMBOL_NOT_ALLOWED"),
        (None, 0, 40, None, "INSUFFICIENT_SETTLED_CASH"),  # $1,000 of stock plus the fee
    ],
)
async def test_simulation_and_execution_refuse_for_the_same_reason(
    held_symbol, held_qty, quantity, growth, expected
):
    risk = RiskManager(growth=growth)
    held = [] if held_symbol is None else [SimpleNamespace(
        symbol=held_symbol, status=TradeStatus.OPEN, quantity=D(held_qty), filled_quantity=None,
        entry_price=D("25"), entry_fill_price=None, stop_loss_price=D("24.75"),
        current_stop_price=None, risk_amount=D("1"),
        executed_at=datetime.now(UTC) - timedelta(hours=1),
    )]

    broker = MockBroker()
    await broker.connect()
    summary = await broker.get_account_summary()
    cash = D("1000") - D(held_qty) * D("25")
    broker.get_account_summary = AsyncMock(return_value=summary.model_copy(update={"settled_cash": cash}))
    cost = SimpleNamespace(commission=lambda *_: D("1"))
    live = OrderManager(broker, risk, growth=growth, account_type="cash", cost_model=cost)
    live._load_active_trades = AsyncMock(return_value=held)
    with pytest.raises(RiskRejectionError) as refused:
        await live._validate_entry(TradeRequest(
            trade_id=uuid.uuid4(), symbol="AAPL", direction="BUY", quantity=D(quantity),
            entry_price=D("25"), stop_loss_price=D("24.75"), take_profit_price=D("30"),
            account_balance=D("1000"),
        ))

    slot = _slot("AAPL", [_bar(0), _bar(1)], quantity=quantity)
    signal = await slot.strategy.generate_signal(
        MarketData(symbol="AAPL", current_price=D("25"), bars=slot.bars[:1], timestamp=slot.bars[0].timestamp)
    )
    simulated = await PortfolioBacktestEngine(risk)._try_open(slot, 0, signal, D("1000"), held)

    assert refused.value.reason.split(":")[0] == simulated == expected


async def test_sell_signal_closes_at_the_next_open():
    bars = [_bar(0), _bar(1), _bar(2), _bar(3, open_="25.05"), _bar(4)]
    engine = BacktestingEngine(Scripted(quantity=2, sell_on={2}), RiskManager(), slippage_pct=D("0"))
    (trade,) = (await engine.run(bars, "AAA", D("1000"))).trades
    assert (trade.exit_reason, trade.exit_price, trade.exit_time) == ("SIGNAL_EXIT", D("25.05"), bars[3].timestamp)


async def test_trailing_stop_raised_by_one_bar_applies_from_the_next():
    # Bought at bar 2's open; its high raises the stop, which bar 3's low then hits.
    bars = [_bar(0), _bar(1), _bar(2, high="25.60"), _bar(3, open_="25.50", high="25.55", low="25.30"), _bar(4)]
    strategy = Scripted(quantity=2, stop="24.75")
    run = BacktestingEngine(strategy, RiskManager(), slippage_pct=D("0"), trailing_stop=True)
    (trade,) = (await run.run(bars, "AAA", D("1000"))).trades
    assert (trade.exit_reason, trade.exit_price) == ("STOP_LOSS", D("25.35"))  # 25.60 high minus 1R
    assert trade.stop_loss_price == D("24.75")


async def test_stale_trade_closes_at_the_open():
    bars = [_bar(d) for d in (0, 1, 2, 20, 21)]
    run = BacktestingEngine(Scripted(quantity=2), RiskManager(), slippage_pct=D("0"), stale_days=14)
    (trade,) = (await run.run(bars, "AAA", D("1000"))).trades
    assert (trade.exit_reason, trade.exit_time) == ("STALE_TIMEOUT", bars[3].timestamp)


async def test_slots_with_different_histories_are_aligned_by_date():
    """AAA is back in cash by day 3, so BBB (history from day 3) can buy; by bar index it could not."""
    early = [_bar(0), _bar(1), _bar(2, high="30.5"), _bar(3), _bar(4), _bar(5)]
    late = [_bar(d) for d in (3, 4, 5)]
    engine = PortfolioBacktestEngine(RiskManager(), commission_per_trade=D("0"), slippage_pct=D("0"))
    result = await engine.run([_slot("AAA", early), _slot("BBB", late)], D("1000"))
    assert [len(r.trades) for r in result.per_strategy] == [1, 1]
    assert result.combined_metrics.rejections == {}
    times = [t for t, _ in result.combined_equity_curve]
    assert times == sorted(times)
