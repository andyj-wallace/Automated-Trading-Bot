"""
Virtual paper ledger: a small experimental account kept inside a large IBKR paper account.

Nothing is stored. Cash and equity are worked out from the trade rows created since the
experiment started, so a restart cannot lose or double-count anything.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import date, datetime, time
from decimal import Decimal

from app.brokers.base import AccountSummary
from app.core import market_calendar
from app.core.risk.costs import CostModel
from app.db.models.trade import Trade, TradeStatus
from app.db.repositories.trade_repo import TradeRepo

ZERO = Decimal("0")


@dataclass(frozen=True)
class LedgerState:
    equity: Decimal
    cash: Decimal
    settled_cash: Decimal
    realized_pnl: Decimal    # closed trades, after fees
    unrealized_pnl: Decimal  # open trades, before their fees
    fees: Decimal


def ledger_state(
    capital: Decimal,
    trades: Sequence[Trade],
    prices: Mapping[str, Decimal],
    today: date,
    cost_model: CostModel | None = None,
) -> LedgerState:
    """Experimental cash and equity after these trades. Orders not yet filled are not counted."""

    def recorded_or_estimated_fee(
        recorded: Decimal | None, shares: Decimal, price: Decimal
    ) -> Decimal:
        if recorded:
            return recorded
        # IBKR may report a commission late or not at all, so charge the estimate meanwhile.
        return cost_model.commission(shares, price) if cost_model else ZERO

    # Use the last trading day so sale proceeds stay unsettled through weekends and holidays.
    latest_trading_day = (
        today if market_calendar.is_trading_day(today)
        else market_calendar.previous_trading_day(today)
    )
    cash = capital
    unsettled_proceeds = realized = unrealized = fees = held_value = ZERO
    for trade in trades:
        if trade.status not in (TradeStatus.OPEN, TradeStatus.CLOSING, TradeStatus.CLOSED):
            continue
        shares = trade.filled_quantity or trade.quantity
        entry = trade.entry_fill_price or trade.entry_price
        entry_fee = recorded_or_estimated_fee(trade.entry_commission, shares, entry)
        fees += entry_fee
        if trade.status == TradeStatus.CLOSED:
            exit_price = trade.exit_price or entry
            exit_fee = recorded_or_estimated_fee(trade.exit_commission, shares, exit_price)
            fees += exit_fee
            # Stored P&L already includes recorded fees. Recover gross P&L before applying
            # the ledger's fees, which can include estimates for commissions still to arrive.
            gross_pnl = (
                (trade.pnl or ZERO)
                + (trade.entry_commission or ZERO)
                + (trade.exit_commission or ZERO)
            )
            net_pnl = gross_pnl - entry_fee - exit_fee
            realized += net_pnl
            cash += net_pnl
            if (
                trade.closed_at
                and market_calendar.trading_date(trade.closed_at) >= latest_trading_day
            ):
                # Settlement withholds the sale proceeds, including the recovered entry cost.
                unsettled_proceeds += shares * entry + gross_pnl - exit_fee
        else:
            # A position with no price is assumed to be down to its stop.
            price = prices.get(trade.symbol.upper()) or (
                trade.current_stop_price or trade.stop_loss_price
            )
            cash -= shares * entry + entry_fee
            held_value += shares * price
            unrealized += shares * (price - entry)
    return LedgerState(
        equity=cash + held_value,
        cash=cash,
        settled_cash=cash - unsettled_proceeds,
        realized_pnl=realized,
        unrealized_pnl=unrealized,
        fees=fees,
    )


class PaperLedger:
    """Reads the experiment's trades and prices and stands in for the broker's account values."""

    def __init__(
        self,
        capital: Decimal,
        start: date,
        session_factory,
        cache,
        *,
        cost_model: CostModel | None = None,
        clock: Callable[[], datetime] = market_calendar.now_et,
    ) -> None:
        self.capital = capital
        self.start = start
        self._session_factory = session_factory
        self._cache = cache
        self._cost_model = cost_model
        self._clock = clock

    async def state(self) -> LedgerState:
        """Replay the experiment's trades and mark its holdings using the latest cached prices."""
        start = datetime.combine(self.start, time(), tzinfo=market_calendar.ET)
        async with self._session_factory() as session:
            trades = await TradeRepo(session).opened_since(start)
        prices = {}
        for symbol in {t.symbol.upper() for t in trades if t.status != TradeStatus.CLOSED}:
            raw = await self._cache.get(f"price:{symbol}")
            if raw:
                prices[symbol] = Decimal(str(json.loads(raw)["price"]))
        today = market_calendar.trading_date(self._clock())
        return ledger_state(self.capital, trades, prices, today, self._cost_model)

    async def apply(self, summary: AccountSummary) -> AccountSummary:
        """The broker summary with its money values replaced by the ledger's."""
        state = await self.state()
        return summary.model_copy(
            update={
                "net_liquidation": state.equity,
                "cash_balance": state.cash,
                "buying_power": state.settled_cash,
                "gross_position_value": state.equity - state.cash,
                "unrealized_pnl": state.unrealized_pnl,
                "realized_pnl": state.realized_pnl,
                "settled_cash": state.settled_cash,
                "available_funds": state.cash,
            }
        )
