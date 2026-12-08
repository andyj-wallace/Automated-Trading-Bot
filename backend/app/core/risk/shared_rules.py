"""Rules live execution and backtests both apply, so a simulated decision matches a real one."""

from __future__ import annotations

from decimal import Decimal

from app.core.risk.growth import GrowthPolicy


def holdings_refusal(
    order_value: Decimal,
    equity: Decimal,
    held_values: list[Decimal],
    growth: GrowthPolicy | None,
) -> tuple[str, str] | None:
    """(code, detail) if what is already held leaves no room for this order, else None."""
    total = order_value + sum(held_values, Decimal("0"))
    if total > equity:
        return "NOTIONAL_LIMIT_EXCEEDED", (
            f"open positions plus this trade would be worth {total}, more than the account "
            f"({equity}); the bot never trades on margin"
        )
    if growth is not None and growth.is_active(equity) and len(held_values) >= growth.max_open_positions:
        return "GROWTH_MAX_POSITIONS", (
            f"growth mode allows {growth.max_open_positions} active trades; "
            f"{len(held_values)} already active"
        )
    return None


def trailed_stop(
    entry: Decimal,
    initial_stop: Decimal,
    stop: Decimal,
    price: Decimal,
    activation_r: Decimal = Decimal("1"),
    distance_r: Decimal = Decimal("1"),
) -> Decimal:
    """The long stop after `price`: once up `activation_r` R it trails `distance_r` R behind, never lower."""
    r = entry - initial_stop
    if r <= 0 or price - entry < r * activation_r:
        return stop
    return max(stop, price - r * distance_r)
