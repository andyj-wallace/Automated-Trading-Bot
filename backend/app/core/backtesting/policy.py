"""The limits, fees and exit rules a simulation runs with, taken from the live settings."""

from __future__ import annotations

from decimal import Decimal

from app.config import Settings
from app.core.risk.costs import PLANS, CostModel
from app.core.risk.growth import GrowthPolicy
from app.core.risk.manager import RiskManager


def backtest_policy(
    settings: Settings,
    commission_plan: str,
    slippage_bps: Decimal = Decimal("5"),
    compound: bool = False,
) -> tuple[RiskManager, dict]:
    """
    Risk manager and engine options for a run.

    "legacy" is a flat $1 per leg with no fee gate; the other plans use the broker's
    schedule, and the fee gate rejects as it would live.
    """
    limits = {
        "min_reward_to_risk": settings.min_reward_to_risk,
        "max_portfolio_risk_pct": settings.max_portfolio_risk_pct,
        "growth": GrowthPolicy.from_settings(settings),
    }
    options = {
        "compound": compound,
        "trailing_stop": True,
        "stale_days": settings.stale_trade_max_days,
    }
    if commission_plan == "legacy":
        return RiskManager(**limits), options
    cost_model = CostModel(PLANS[commission_plan], slippage_bps)
    risk_manager = RiskManager(
        cost_model=cost_model, max_breakeven_win_rate=settings.max_breakeven_win_rate, **limits
    )
    options |= {"slippage_pct": cost_model.slippage_bps / Decimal("10000"), "cost_model": cost_model}
    return risk_manager, options
