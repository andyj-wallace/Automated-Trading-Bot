"""
Walk-forward testing: judge an already-configured strategy on data it was not tuned on.

Tune parameters on a split's train_bars only; test_bars stays untouched until the
evaluation. Nothing here searches for parameters. Each window is simulated on its own,
with earlier bars as warm-up history and every trade closed at the window's end, so no
result spans the boundary and no purging or embargo gap is needed.

Pass the same limits, fees and exit rules as the Backtesting page:

    risk_manager, options = backtest_policy(get_settings(), "ibkr_fixed")
    result = await evaluate_rolling(
        strategy, risk_manager, bars, "SCHB", Decimal("1000"),
        train_size=504, test_size=126, extra_bars={"SPY": spy_bars}, **options,
    )
    if not result.conclusive:
        print("too few test trades to say anything")
"""

from __future__ import annotations

from dataclasses import dataclass, field
from decimal import Decimal

from app.brokers.base import PriceBar
from app.core.backtesting.engine import BacktestingEngine, BacktestResult
from app.core.backtesting.metrics import MIN_TRADES_FOR_STATISTICS
from app.core.risk.manager import RiskManager
from app.core.strategy_engine.base import BaseStrategy

# Heuristics, not proof — always look at both full results yourself.
_WIN_RATE_DEGRADATION_THRESHOLD_PCT = 20.0  # train - test win_rate_pct
_MIN_WINDOW_TRADES = 5  # per window; pooled test trades need MIN_TRADES_FOR_STATISTICS


@dataclass
class WalkForwardSplit:
    """A chronological train (in-sample) / test (out-of-sample) bar split."""

    train_bars: list[PriceBar]
    test_bars: list[PriceBar]
    warmup_bars: list[PriceBar] = field(default_factory=list)  # before train; history only

    @classmethod
    def rolling(
        cls, bars: list[PriceBar], train_size: int, test_size: int
    ) -> list[WalkForwardSplit]:
        """
        Successive splits whose test windows don't overlap and end at the newest bar.

        Bars left over at the old end become warm-up history.
        """
        if train_size < 2 or test_size < 2:
            raise ValueError("train_size and test_size must each be at least 2 bars.")
        folds = (len(bars) - train_size) // test_size
        if folds < 1:
            raise ValueError(f"Need at least {train_size + test_size} bars, got {len(bars)}.")
        return [
            cls(
                warmup_bars=bars[: start - train_size],
                train_bars=bars[start - train_size : start],
                test_bars=bars[start : start + test_size],
            )
            for start in range(len(bars) - folds * test_size, len(bars), test_size)
        ]

    @classmethod
    def from_ratio(
        cls, bars: list[PriceBar], train_ratio: Decimal | float = 0.7
    ) -> WalkForwardSplit:
        """
        Split `bars` chronologically: the first `train_ratio` fraction is the
        train window, the remainder is test.

        Splitting chronologically (not randomly) matters — shuffling bars
        would leak future information into the train set.
        """
        ratio = float(train_ratio)
        if not (0 < ratio < 1):
            raise ValueError(f"train_ratio must be between 0 and 1, got {train_ratio}")
        if len(bars) < 4:
            raise ValueError(
                "Need at least 4 bars to create a meaningful walk-forward split."
            )

        split_idx = max(2, int(len(bars) * ratio))
        split_idx = min(split_idx, len(bars) - 2)  # leave >= 2 bars for the test window
        return cls(train_bars=bars[:split_idx], test_bars=bars[split_idx:])


@dataclass
class WalkForwardResult:
    """Side-by-side train vs. test backtest results plus an overfit flag."""

    train_result: BacktestResult
    test_result: BacktestResult
    is_likely_overfit: bool
    overfit_reason: str | None

    @property
    def conclusive(self) -> bool:
        """False when either window has too few trades to compare."""
        return all(
            r.metrics is not None and r.metrics.trade_count >= _MIN_WINDOW_TRADES
            for r in (self.train_result, self.test_result)
        )


@dataclass
class RollingWalkForwardResult:
    folds: list[WalkForwardResult]

    @property
    def test_trade_count(self) -> int:
        return sum(f.test_result.metrics.trade_count for f in self.folds)

    @property
    def test_total_return(self) -> Decimal:
        return sum((f.test_result.metrics.total_return for f in self.folds), Decimal("0"))

    @property
    def conclusive(self) -> bool:
        """False when all the test windows together hold too few trades to judge."""
        return self.test_trade_count >= MIN_TRADES_FOR_STATISTICS


async def evaluate_walk_forward(
    strategy: BaseStrategy,
    risk_manager: RiskManager,
    split: WalkForwardSplit,
    symbol: str,
    account_balance: Decimal,
    strategy_type: str = "unknown",
    strategy_config: dict | None = None,
    *,
    extra_bars: dict[str, list[PriceBar]] | None = None,
    **engine_options,
) -> WalkForwardResult:
    """
    Run the same already-configured strategy on both windows of `split`.

    `extra_bars` must hold history for every symbol the strategy needs (a market filter,
    for example). `engine_options` go to BacktestingEngine.
    """
    missing = [s for s in strategy.required_extra_symbols() if not (extra_bars or {}).get(s.upper())]
    if missing:
        raise ValueError(f"No history for the symbols this strategy needs: {missing}")
    engine = BacktestingEngine(strategy, risk_manager, **engine_options)

    async def window(history: list[PriceBar], bars: list[PriceBar]) -> BacktestResult:
        return await engine.run(
            history + bars,
            symbol=symbol,
            account_balance=account_balance,
            strategy_type=strategy_type,
            strategy_config=strategy_config,
            extra_bars=extra_bars,
            trade_from=bars[0].timestamp if history else None,
        )

    train_result = await window(split.warmup_bars, split.train_bars)
    test_result = await window(split.warmup_bars + split.train_bars, split.test_bars)
    is_overfit, reason = _detect_overfit(train_result, test_result)

    return WalkForwardResult(
        train_result=train_result,
        test_result=test_result,
        is_likely_overfit=is_overfit,
        overfit_reason=reason,
    )


async def evaluate_rolling(
    strategy: BaseStrategy,
    risk_manager: RiskManager,
    bars: list[PriceBar],
    symbol: str,
    account_balance: Decimal,
    *,
    train_size: int,
    test_size: int,
    **options,
) -> RollingWalkForwardResult:
    """evaluate_walk_forward on each rolling split; each fold starts with a fresh account."""
    return RollingWalkForwardResult(
        [
            await evaluate_walk_forward(
                strategy, risk_manager, split, symbol, account_balance, **options
            )
            for split in WalkForwardSplit.rolling(bars, train_size, test_size)
        ]
    )


def _detect_overfit(train: BacktestResult, test: BacktestResult) -> tuple[bool, str | None]:
    """Heuristic-only overfit check — a hint to investigate, not a verdict."""
    if train.metrics is None or test.metrics is None:
        return False, None

    fewest = min(train.metrics.trade_count, test.metrics.trade_count)
    if fewest < _MIN_WINDOW_TRADES:
        return False, (
            f"Inconclusive: one window has only {fewest} trade(s), too few to draw a "
            "conclusion either way."
        )

    win_rate_drop = train.metrics.win_rate_pct - test.metrics.win_rate_pct
    if win_rate_drop >= _WIN_RATE_DEGRADATION_THRESHOLD_PCT:
        return True, (
            f"Win rate dropped {win_rate_drop:.1f} percentage points from train "
            f"({train.metrics.win_rate_pct:.1f}%) to test ({test.metrics.win_rate_pct:.1f}%) "
            "— the strategy may be fit to noise in the train window rather than a "
            "real, repeatable edge."
        )

    if train.metrics.total_return > 0 and test.metrics.total_return <= 0:
        return True, (
            "Train window was profitable but the test window was flat or lost "
            "money — performance did not generalize out of sample."
        )

    return False, None
