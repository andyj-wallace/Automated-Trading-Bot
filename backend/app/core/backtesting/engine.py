"""
BacktestingEngine — replays one strategy on one symbol's daily bars.

It is a one-slot PortfolioBacktestEngine, so entry checks and exit rules are
written once; see portfolio_engine.py for them. Simulated fills use the next
bar's open price (avoids look-ahead bias).

Usage:
    engine = BacktestingEngine(strategy, risk_manager)
    result = await engine.run(bars, symbol="AAPL", account_balance=Decimal("100000"))

Friction modelling:
  Fills apply `slippage_pct` against the raw bar price — unfavorably, in
  both directions — plus a flat `commission_per_trade` on the entry and exit
  leg (or the broker's schedule with `cost_model`). Set both to 0 for a
  frictionless run.

Limitations (intentional scope):
  - One open trade at a time (no pyramiding)
  - Long-only (a SELL signal only closes an open trade)
  - No partial fills
  - No walk-forward / train-test split — see backtesting/walk_forward.py for
    an explicit out-of-sample harness built on top of this engine.
"""

from __future__ import annotations

from datetime import datetime
from decimal import Decimal

from app.brokers.base import PriceBar
from app.core.backtesting.fills import apply_slippage as apply_slippage
from app.core.backtesting.portfolio_engine import PortfolioBacktestEngine, PortfolioSlot
from app.core.backtesting.results import BacktestMetrics as BacktestMetrics
from app.core.backtesting.results import BacktestResult as BacktestResult
from app.core.risk.manager import RiskManager
from app.core.strategy_engine.base import BaseStrategy


class BacktestingEngine:
    """
    Drives a strategy through historical bars and collects simulated trades.

    Args:
        strategy:     A BaseStrategy instance configured for the backtest.
        risk_manager: RiskManager instance applying the same gates as live trading.
        Remaining arguments are passed to PortfolioBacktestEngine unchanged.
    """

    def __init__(
        self,
        strategy: BaseStrategy,
        risk_manager: RiskManager,
        slippage_pct: Decimal = Decimal("0.0005"),
        commission_per_trade: Decimal = Decimal("1.00"),
        **options,
    ) -> None:
        self._strategy = strategy
        self._portfolio = PortfolioBacktestEngine(
            risk_manager, slippage_pct, commission_per_trade, **options
        )

    async def run(
        self,
        bars: list[PriceBar],
        symbol: str,
        account_balance: Decimal,
        strategy_type: str = "unknown",
        strategy_config: dict | None = None,
        extra_bars: dict[str, list[PriceBar]] | None = None,
        trade_from: datetime | None = None,
    ) -> BacktestResult:
        """
        Replay the strategy over `bars` and return a full BacktestResult.

        Args:
            bars:             Chronological OHLCV bars (oldest first).
            symbol:           Ticker symbol used for logging/results.
            account_balance:  Starting equity; held fixed unless `compound` is set.
            strategy_type:    Name tag for the result (e.g. "moving_average").
            strategy_config:  Config dict tag for the result.
            extra_bars:       Bars for other symbols a strategy needs (e.g. SPY for a
                              regime filter); each step sees only bars dated <= the
                              current bar.
            trade_from:       Bars before this are history only (warm-up).
        """
        if len(bars) < 2:
            raise ValueError("Need at least 2 bars to run a backtest.")
        slot = PortfolioSlot(
            strategy=self._strategy,
            symbol=symbol,
            bars=bars,
            strategy_type=strategy_type,
            strategy_config=strategy_config or {},
            extra_bars=extra_bars or {},
        )
        result = await self._portfolio.run([slot], account_balance, trade_from=trade_from)
        return result.per_strategy[0]
