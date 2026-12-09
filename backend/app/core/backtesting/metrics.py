"""
Summary metrics for a backtest.

Drawdown and Sharpe come from the account's value at the end of every simulated day,
with open positions at that day's close, so a loss counts while the trade is still open.
Sharpe is annualised from those daily returns (252 trading days, risk-free rate 0).
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from decimal import Decimal
from itertools import pairwise

from app.core.backtesting.results import BacktestMetrics, SimulatedTrade

# Below either, the sample is too small to say anything and no Sharpe is reported.
MIN_TRADES_FOR_STATISTICS = 20
MIN_DAYS_FOR_STATISTICS = 60


def _compute_metrics(
    trades: list[SimulatedTrade],
    initial_balance: Decimal,
    bars_tested: int,
    signals_generated: int,
    signals_rejected: int,
    daily_pnl: Sequence[Decimal] = (),
) -> BacktestMetrics:
    """Compute realized return from closed trades.

    Daily cumulative P&L includes open positions marked at the close, so drawdown and
    Sharpe reflect the account throughout the run.
    """
    trade_pnls = [trade.pnl or Decimal("0") for trade in trades]
    winners = [pnl for pnl in trade_pnls if pnl > 0]
    losers = [pnl for pnl in trade_pnls if pnl <= 0]
    total_return = sum(trade_pnls, Decimal("0"))

    daily_equity = [initial_balance, *(initial_balance + pnl for pnl in daily_pnl)]
    peak_equity = initial_balance
    max_drawdown = Decimal("0")
    for equity in daily_equity:
        peak_equity = max(peak_equity, equity)
        if peak_equity > 0:
            max_drawdown = max(max_drawdown, (peak_equity - equity) / peak_equity)

    daily_returns = [
        float((after - before) / before) for before, after in pairwise(daily_equity) if before > 0
    ]
    sharpe, inconclusive = None, None
    if len(trades) < MIN_TRADES_FOR_STATISTICS or len(daily_returns) < MIN_DAYS_FOR_STATISTICS:
        inconclusive = (
            f"{len(trades)} trade(s) over {len(daily_returns)} day(s): too few to judge. "
            f"Needs at least {MIN_TRADES_FOR_STATISTICS} trades and {MIN_DAYS_FOR_STATISTICS} days."
        )
    else:
        mean = sum(daily_returns) / len(daily_returns)
        deviation = math.sqrt(
            sum((daily_return - mean) ** 2 for daily_return in daily_returns)
            / (len(daily_returns) - 1)
        )
        sharpe = mean / deviation * math.sqrt(252) if deviation > 0 else None

    return BacktestMetrics(
        trade_count=len(trades),
        win_count=len(winners),
        loss_count=len(losers),
        win_rate_pct=len(winners) / len(trades) * 100 if trades else 0.0,
        total_return=total_return,
        total_return_pct=float(total_return / initial_balance) * 100 if initial_balance else 0.0,
        avg_trade_pnl=total_return / len(trades) if trades else Decimal("0"),
        avg_winner=sum(winners, Decimal("0")) / len(winners) if winners else Decimal("0"),
        avg_loser=sum(losers, Decimal("0")) / len(losers) if losers else Decimal("0"),
        largest_winner=max(winners, default=Decimal("0")),
        largest_loser=min(losers, default=Decimal("0")),
        max_drawdown_pct=float(max_drawdown) * 100,
        sharpe_ratio=sharpe,
        bars_tested=bars_tested,
        signals_generated=signals_generated,
        signals_rejected=signals_rejected,
        total_commission_paid=sum((t.commission_paid for t in trades), Decimal("0")),
        ending_balance=initial_balance + total_return,
        sample_days=len(daily_returns),
        inconclusive_reason=inconclusive,
    )
