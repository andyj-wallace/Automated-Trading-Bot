"""Current risk of an active trade, kept apart from the immutable risk approved at entry."""

from __future__ import annotations

from decimal import Decimal

from app.db.models.trade import Trade

_ZERO = Decimal("0")


def current_risk(trade: Trade) -> Decimal:
    """Loss at the current stop on the shares bought at their fill price, plus unfilled ordered shares."""
    stop = trade.current_stop_price or trade.stop_loss_price
    filled = trade.filled_quantity or _ZERO
    held = filled * max((trade.entry_fill_price or trade.entry_price) - stop, _ZERO)
    # The row can't tell a cancelled remainder from one still live at IBKR, so count it at planned risk.
    working = max(trade.quantity - filled, _ZERO) * (trade.entry_price - trade.stop_loss_price)
    return held + working


def reserved_risk(trade: Trade) -> Decimal:
    """Risk counted against the portfolio cap: the approved risk, or more if fills made it worse."""
    return max(trade.risk_amount, current_risk(trade))
