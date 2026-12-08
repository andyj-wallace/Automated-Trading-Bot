"""Daily marked-to-market metrics, sparse samples and rolling walk-forward windows."""

from __future__ import annotations

import math
import statistics
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace

import pytest

from app.brokers.base import PriceBar
from app.core.backtesting.engine import BacktestingEngine
from app.core.backtesting.metrics import _compute_metrics
from app.core.backtesting.walk_forward import (
    WalkForwardSplit,
    evaluate_rolling,
    evaluate_walk_forward,
)
from app.core.risk.manager import RiskManager
from app.core.strategy_engine.base import BaseStrategy, MarketData, RiskParams, Signal

BALANCE = Decimal("100000")


def _bars(closes: list[float]) -> list[PriceBar]:
    start = datetime(2025, 1, 1, tzinfo=UTC)
    return [
        PriceBar(
            timestamp=start + timedelta(days=i), open=Decimal(str(c)), high=Decimal(str(c)),
            low=Decimal(str(c)), close=Decimal(str(c)), volume=100_000,
        )
        for i, c in enumerate(closes)
    ]


class BuyWhenFlat(BaseStrategy):
    def __init__(self, history: int = 0, extra: list[str] | None = None) -> None:
        super().__init__()
        self._history, self._extra = history, extra or []
        self.seen: list[tuple[datetime, int]] = []

    async def generate_signal(self, data: MarketData) -> Signal:
        self.seen.append((data.timestamp, len(data.bars)))
        buy = len(data.bars) >= self._history and not data.open_position
        return Signal(
            symbol=data.symbol, action="BUY" if buy else "HOLD", timestamp=data.timestamp,
            stop_loss_price=Decimal("50"), take_profit_price=Decimal("300"),
        )

    async def calculate_position_size(self, params: RiskParams) -> int:
        return 10

    def min_history_bars(self) -> int:
        return self._history

    def required_extra_symbols(self) -> list[str]:
        return self._extra

    def get_config_schema(self) -> dict:
        return {}


def _engine(strategy) -> BacktestingEngine:
    return BacktestingEngine(strategy, RiskManager(), Decimal("0"), Decimal("0"))


async def test_drawdown_counts_a_loss_while_the_trade_is_open():
    # Bought at 100, marked at 80, closed back at 100: no closed-trade loss at all.
    result = await _engine(BuyWhenFlat()).run(_bars([100, 100, 100, 80, 100]), "X", BALANCE)
    assert result.metrics.total_return == 0
    assert result.metrics.max_drawdown_pct == pytest.approx(10 * 20 / 100_000 * 100)
    assert result.metrics.sample_days == 4


async def test_few_trades_give_no_sharpe_and_say_why():
    result = await _engine(BuyWhenFlat()).run(_bars([100, 101, 102, 103]), "X", BALANCE)
    assert result.metrics.sharpe_ratio is None
    assert "too few" in result.metrics.inconclusive_reason


def test_sharpe_is_annualised_from_daily_account_values():
    trades = [SimpleNamespace(pnl=Decimal("1"), commission_paid=Decimal("0"))] * 20
    daily = [Decimal(i % 3 * 100 + i * 10) for i in range(60)]
    metrics = _compute_metrics(trades, BALANCE, 61, 20, 0, daily)
    equity = [BALANCE, *(BALANCE + p for p in daily)]
    returns = [float((b - a) / a) for a, b in zip(equity, equity[1:], strict=False)]
    expected = statistics.mean(returns) / statistics.stdev(returns) * math.sqrt(252)
    assert metrics.sharpe_ratio == pytest.approx(expected)
    assert metrics.inconclusive_reason is None


def test_rolling_test_windows_do_not_overlap_and_end_at_the_newest_bar():
    bars = _bars([100] * 23)
    splits = WalkForwardSplit.rolling(bars, train_size=8, test_size=5)
    assert [s.test_bars[0] for s in splits] == [bars[8], bars[13], bars[18]]
    assert splits[-1].test_bars[-1] == bars[-1]
    assert all(s.warmup_bars + s.train_bars == bars[: bars.index(s.test_bars[0])] for s in splits)
    assert len(WalkForwardSplit.rolling(bars[:20], 8, 5)[0].warmup_bars) == 2
    with pytest.raises(ValueError, match="at least 13 bars"):
        WalkForwardSplit.rolling(bars[:12], 8, 5)


async def test_test_window_is_warmed_up_and_trades_only_inside_it():
    bars = _bars([100] * 40)
    split = WalkForwardSplit(train_bars=bars[:30], test_bars=bars[30:])
    strategy = BuyWhenFlat(history=25)
    result = await evaluate_walk_forward(strategy, RiskManager(), split, "X", BALANCE)

    first_test_signal = next(seen for seen in strategy.seen if seen[0] >= bars[30].timestamp)
    assert first_test_signal == (bars[30].timestamp, 31)
    assert [t.entry_time for t in result.test_result.trades] == [bars[31].timestamp]
    assert result.test_result.start_time == bars[30].timestamp
    assert result.test_result.metrics.bars_tested == 10
    assert not result.conclusive


async def test_missing_market_filter_history_is_refused():
    with pytest.raises(ValueError, match="SPY"):
        await evaluate_rolling(
            BuyWhenFlat(extra=["SPY"]), RiskManager(), _bars([100] * 20), "X", BALANCE,
            train_size=10, test_size=5,
        )


async def test_rolling_result_is_inconclusive_with_few_test_trades():
    result = await evaluate_rolling(
        BuyWhenFlat(extra=["SPY"]), RiskManager(), _bars([100] * 20), "X", BALANCE,
        train_size=10, test_size=5, extra_bars={"SPY": _bars([500] * 20)},
    )
    assert len(result.folds) == 2
    assert result.test_trade_count == 2
    assert not result.conclusive
