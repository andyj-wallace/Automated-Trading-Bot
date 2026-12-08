"""
PortfolioBacktestEngine — runs strategy/symbol pairs through their daily bars with
one shared account.

Entry checks, in the order live execution applies them: one active trade per symbol,
RiskManager (1% all-in, reward:risk, portfolio risk cap, growth universe, fees), no
margin and the growth position limit, then spendable cash. Fills are at the next bar's
open, by when the previous session's sales have settled (T+1), so spendable cash is
whatever is not held.

Exits: stop (a gap past it fills at the open), target, the strategy's SELL signal (at
the next open) and, when enabled, the trailing stop and stale-trade timeout.
Not modelled: day-trade time exits (needs intraday bars) and the circuit breaker.

All slots advance on one shared calendar. On each date, exits for every slot run
before any entry. A trade still open on its symbol's last bar closes at that close.
Account value is recorded at each date's close, from the first date a strategy has
enough history (or from `trade_from`).

Usage:
    engine = PortfolioBacktestEngine(RiskManager())
    result = await engine.run([PortfolioSlot(strategy, "AAPL", bars)], Decimal("100000"))
"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass, field
from datetime import datetime
from decimal import Decimal
from uuid import uuid4

from app.brokers.base import PriceBar
from app.core.backtesting.fills import (
    apply_slippage,
    exit_fill,
    leg_commission,
    visible_extra_bars,
)
from app.core.backtesting.metrics import _compute_metrics
from app.core.backtesting.results import BacktestMetrics, BacktestResult, SimulatedTrade
from app.core.risk.costs import CostModel
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest
from app.core.risk.shared_rules import holdings_refusal, trailed_stop
from app.core.strategy_engine.base import BaseStrategy, MarketData, RiskParams, Signal

# ---------------------------------------------------------------------------
# Input / output types
# ---------------------------------------------------------------------------


@dataclass
class PortfolioSlot:
    """One strategy/symbol pair to include in the portfolio backtest."""

    strategy: BaseStrategy
    symbol: str
    bars: list[PriceBar]
    strategy_type: str = "unknown"
    strategy_config: dict = field(default_factory=dict)
    extra_bars: dict[str, list[PriceBar]] = field(default_factory=dict)


@dataclass
class PortfolioBacktestResult:
    """Full result from a portfolio backtest run."""

    account_balance: Decimal
    start_time: datetime
    end_time: datetime

    per_strategy: list[BacktestResult]
    """One BacktestResult per input slot, in slot order."""

    combined_equity_curve: list[tuple[datetime, Decimal]]
    """(date, profit so far including open positions), one entry per simulated day."""

    combined_metrics: BacktestMetrics
    """Aggregate metrics computed across all trades from all slots."""


# ---------------------------------------------------------------------------
# Engine
# ---------------------------------------------------------------------------


class PortfolioBacktestEngine:
    """
    Drives multiple strategy/symbol pairs through historical bars simultaneously.

    Args:
        risk_manager:         Shared RiskManager; its growth policy also limits positions.
        slippage_pct:         Unfavorable price adjustment applied to every fill,
                              as a fraction of price. Default "0.0005" (5bps).
        commission_per_trade: Flat fee on the entry and exit legs. Default "1.00".
        cost_model:           When set, each leg pays the broker's real fee schedule
                              (see core/risk/costs.py) instead of the flat fee.
        compound:             Size entries from the initial balance plus closed P&L
                              across all slots instead of holding the balance fixed.
        trailing_stop:        Raise stops as live trading does.
        stale_days:           Close a trade still open after this many calendar days.
    """

    def __init__(
        self,
        risk_manager: RiskManager,
        slippage_pct: Decimal = Decimal("0.0005"),
        commission_per_trade: Decimal = Decimal("1.00"),
        *,
        cost_model: CostModel | None = None,
        compound: bool = False,
        trailing_stop: bool = False,
        stale_days: int | None = None,
    ) -> None:
        self._risk = risk_manager
        self._slippage_pct = slippage_pct
        self._commission_per_trade = commission_per_trade
        self._cost_model = cost_model
        self._compound = compound
        self._trailing_stop = trailing_stop
        self._stale_days = stale_days

    async def run(
        self,
        slots: list[PortfolioSlot],
        account_balance: Decimal,
        *,
        trade_from: datetime | None = None,
    ) -> PortfolioBacktestResult:
        """Replay the slots; bars before `trade_from` are history only."""
        if not slots:
            raise ValueError("Need at least one slot to run a portfolio backtest.")
        if any(len(s.bars) < 2 for s in slots):
            raise ValueError("Every slot must have at least 2 bars.")

        extra_times = [
            {sym: [b.timestamp for b in series] for sym, series in slot.extra_bars.items()}
            for slot in slots
        ]
        indexes = [{bar.timestamp: i for i, bar in enumerate(slot.bars)} for slot in slots]

        open_trades: dict[int, SimulatedTrade] = {}
        sell_signalled: set[int] = set()
        completed: list[list[SimulatedTrade]] = [[] for _ in slots]
        sig_generated = [0] * len(slots)
        rejected: list[Counter] = [Counter() for _ in slots]
        equity_curve: list[tuple[datetime, Decimal]] = []
        daily_pnl: list[list[Decimal]] = [[] for _ in slots]
        closed_pnl = [Decimal("0")] * len(slots)
        last_close = [Decimal("0")] * len(slots)
        cumulative_pnl = Decimal("0")
        warmed_up = [
            slot.bars[i].timestamp
            for slot in slots
            if (i := max(1, slot.strategy.min_history_bars() - 1)) < len(slot.bars)
        ]
        sample_from = trade_from or min(warmed_up, default=None)

        for now in sorted(set().union(*indexes)):
            # Slots with a bar today; each one's first bar is only history.
            due = [(si, index[now]) for si, index in enumerate(indexes) if index.get(now, 0) > 0]

            just_exited: set[int] = set()
            for si, i in due:
                trade = open_trades.get(si)
                if trade is None:
                    continue
                bar = slots[si].bars[i]
                filled = exit_fill(
                    trade, bar, self._slippage_pct,
                    sell_signalled=si in sell_signalled, stale_days=self._stale_days,
                )
                if filled is None and i == len(slots[si].bars) - 1:
                    filled = apply_slippage(bar.close, -1, self._slippage_pct), "END_OF_DATA"
                if filled is None:
                    if self._trailing_stop:
                        # shortcut: daily bars hide the intraday path, so a raised stop applies from the next bar.
                        trade.current_stop = trailed_stop(
                            trade.entry_price, trade.stop_loss_price,
                            trade.current_stop or trade.stop_loss_price, bar.high,
                        )
                    continue
                self._close(trade, *filled, bar.timestamp)
                completed[si].append(open_trades.pop(si))
                sell_signalled.discard(si)
                just_exited.add(si)
                cumulative_pnl += trade.pnl  # type: ignore[operator]
                closed_pnl[si] += trade.pnl  # type: ignore[operator]

            balance = account_balance + cumulative_pnl if self._compound else account_balance

            for si, i in due:
                if si in just_exited:
                    continue
                slot = slots[si]
                bar = slot.bars[i]
                if trade_from is not None and bar.timestamp < trade_from:
                    continue
                signal = await slot.strategy.generate_signal(MarketData(
                    symbol=slot.symbol,
                    current_price=bar.close,
                    bars=slot.bars[: i + 1],
                    timestamp=bar.timestamp,
                    extra_bars=visible_extra_bars(slot.extra_bars, extra_times[si], bar.timestamp),
                    open_position=si in open_trades,
                ))
                if si in open_trades:
                    if signal.action == "SELL":
                        sell_signalled.add(si)
                    continue
                if signal.action != "BUY" or balance <= 0:
                    continue
                sig_generated[si] += 1
                if i + 1 >= len(slot.bars):
                    continue
                opened = await self._try_open(slot, i, signal, balance, list(open_trades.values()))
                if isinstance(opened, str):
                    rejected[si][opened] += 1
                else:
                    open_trades[si] = opened

            for si, index in enumerate(indexes):
                if now in index:
                    last_close[si] = slots[si].bars[index[now]].close
            if sample_from is None or now < sample_from:
                continue
            values = list(closed_pnl)
            for si, trade in open_trades.items():
                if trade.entry_time <= now:  # approved today, filled tomorrow: not held yet
                    values[si] += (
                        (last_close[si] - trade.entry_price) * trade.quantity - trade.commission_paid
                    )
            for si, value in enumerate(values):
                daily_pnl[si].append(value)
            equity_curve.append((now, sum(values, Decimal("0"))))

        # With trade_from, results cover only the window, not the warm-up before it.
        windows = [
            [b for b in slot.bars if trade_from is None or b.timestamp >= trade_from]
            for slot in slots
        ]
        per_strategy = [
            BacktestResult(
                symbol=slot.symbol,
                strategy_type=slot.strategy_type,
                strategy_config=slot.strategy_config,
                account_balance=account_balance,
                start_time=(windows[si] or slot.bars)[0].timestamp,
                end_time=slot.bars[-1].timestamp,
                trades=completed[si],
                metrics=self._metrics(
                    completed[si], account_balance, len(windows[si]), sig_generated[si],
                    rejected[si], daily_pnl[si],
                ),
            )
            for si, slot in enumerate(slots)
        ]

        return PortfolioBacktestResult(
            account_balance=account_balance,
            start_time=min(r.start_time for r in per_strategy),
            end_time=max(s.bars[-1].timestamp for s in slots),
            per_strategy=per_strategy,
            combined_equity_curve=equity_curve,
            combined_metrics=self._metrics(
                [t for trades in completed for t in trades],
                account_balance,
                sum(len(w) for w in windows),
                sum(sig_generated),
                sum(rejected, Counter()),
                [value for _, value in equity_curve],
            ),
        )

    async def _try_open(
        self,
        slot: PortfolioSlot,
        i: int,
        signal: Signal,
        balance: Decimal,
        held: list[SimulatedTrade],
    ) -> SimulatedTrade | str:
        """Size and authorize a BUY filling at the next open: the new trade or a rejection code."""
        # Gates run on the intended (pre-slippage) price, as live does; only the fill and PnL slip.
        fill_bar = slot.bars[i + 1]
        price = fill_bar.open
        stop = signal.stop_loss_price or (price * Decimal("0.97")).quantize(Decimal("0.01"))
        quantity = self._risk.fit_quantity(
            await slot.strategy.calculate_position_size(
                RiskParams(account_balance=balance, entry_price=price, stop_loss_price=stop)
            ),
            balance, price, stop,
        )
        if quantity <= 0:
            return "ZERO_QUANTITY"
        if any(t.symbol.upper() == slot.symbol.upper() for t in held):
            return "SYMBOL_ALREADY_ACTIVE"

        request = TradeRequest(
            trade_id=uuid4(),
            symbol=slot.symbol,
            direction="BUY",
            quantity=Decimal(str(quantity)),
            entry_price=price,
            stop_loss_price=stop,
            account_balance=balance,
            take_profit_price=signal.take_profit_price,
        )
        try:
            validation = self._risk.validate(
                request,
                current_aggregate_risk=sum((t.risk_amount for t in held), Decimal("0")),
            )
        except RiskRejectionError as exc:
            return exc.reason.split(":", 1)[0]
        values = [t.quantity * t.entry_price for t in held]
        if refusal := holdings_refusal(quantity * price, balance, values, self._risk.growth):
            return refusal[0]
        fee = leg_commission(self._cost_model, self._commission_per_trade, quantity, price)
        if quantity * price + fee > balance - sum(values, Decimal("0")):
            return "INSUFFICIENT_SETTLED_CASH"

        fill_price = apply_slippage(price, 1, self._slippage_pct)
        return SimulatedTrade(
            trade_id=request.trade_id,
            symbol=slot.symbol,
            direction="BUY",
            entry_price=fill_price,
            stop_loss_price=stop,
            take_profit_price=validation.take_profit_price,
            quantity=quantity,
            risk_amount=Decimal(str(quantity)) * (fill_price - stop),
            entry_bar_index=i + 1,
            entry_time=fill_bar.timestamp,
            commission_paid=leg_commission(
                self._cost_model, self._commission_per_trade, quantity, fill_price
            ),  # entry leg
        )

    def _close(self, trade: SimulatedTrade, price: Decimal, reason: str, when: datetime) -> None:
        trade.exit_price, trade.exit_reason, trade.exit_time = price, reason, when
        trade.commission_paid += leg_commission(
            self._cost_model, self._commission_per_trade, trade.quantity, price
        )  # exit leg
        trade.pnl = (price - trade.entry_price) * trade.quantity - trade.commission_paid

    @staticmethod
    def _metrics(
        trades: list[SimulatedTrade],
        balance: Decimal,
        bars_tested: int,
        generated: int,
        rejected: Counter,
        daily_pnl: list[Decimal],
    ) -> BacktestMetrics:
        metrics = _compute_metrics(
            trades=trades,
            initial_balance=balance,
            bars_tested=bars_tested,
            signals_generated=generated,
            signals_rejected=sum(rejected.values()),
            daily_pnl=daily_pnl,
        )
        metrics.rejections = dict(rejected)
        return metrics
