"""The 1% limit covers estimated fees and slippage, and current exposure follows actual fills."""

from decimal import Decimal as D
from types import SimpleNamespace

import pytest

from app.core.risk.calculator import RiskCalculator
from app.core.risk.costs import PLANS, CostModel
from app.core.risk.exposure import current_risk, reserved_risk
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest
from app.db.models.trade import TradeStatus

TIERED = CostModel(PLANS["ibkr_tiered"], D("5"))
FIXED = CostModel(PLANS["ibkr_fixed"], D("5"))


def test_review_case_is_resized_to_fit_fees_inside_one_percent():
    """$1,000, $25 entry, 2% stop: 20 shares lose $10 plus $1.34 of friction; 17 shares fit."""
    calc = RiskCalculator()
    assert calc.max_quantity(D("1000"), D("25"), D("24.50")) == 20
    assert TIERED.round_trip_cost(D("20"), D("25")) == D("1.34")
    qty = calc.max_quantity(D("1000"), D("25"), D("24.50"), TIERED)
    assert qty == 17
    assert qty * D("0.50") + TIERED.round_trip_cost(D(qty), D("25")) <= D("10")


@pytest.mark.parametrize("model", [TIERED, FIXED])
@pytest.mark.parametrize(
    ("balance", "entry", "stop"),
    [("100", "25", "24.5"), ("1000", "25", "24.5"), ("5000", "412.37", "405.10"),
     ("250", "9.99", "9.70"), ("100000", "12.34", "12.33")],
)
def test_all_in_size_is_the_largest_that_fits(model, balance, entry, stop):
    balance, entry, stop = D(balance), D(entry), D(stop)
    qty = RiskCalculator().max_quantity(balance, entry, stop, model)

    def loss(q):
        return D(q) * (entry - stop) + model.round_trip_cost(D(q), entry)

    assert loss(qty) <= balance * D("0.01")
    assert qty == RiskCalculator().max_quantity(balance, entry, stop) or loss(qty + 1) > balance * D("0.01")


def _req(qty: str, balance: str = "1000") -> TradeRequest:
    return TradeRequest(
        trade_id="00000000-0000-0000-0000-000000000001", symbol="SCHB", direction="BUY",
        quantity=D(qty), entry_price=D("25"), stop_loss_price=D("24.50"),
        take_profit_price=D("26.50"), account_balance=D(balance),
    )


def test_validate_rejects_a_size_whose_fees_break_one_percent():
    rm = RiskManager(cost_model=TIERED, max_breakeven_win_rate=D("0.99"))
    with pytest.raises(RiskRejectionError, match="RISK_LIMIT_EXCEEDED.*fees and slippage 1.34"):
        rm.validate(_req("20"))
    result = rm.validate(_req("17"))
    assert result.estimated_costs == TIERED.round_trip_cost(D("17"), D("25"))
    assert result.gap_exposure == D("17") * D("24.50")


def test_fit_quantity_shrinks_but_never_grows():
    rm = RiskManager(cost_model=TIERED)
    assert rm.fit_quantity(20, D("1000"), D("25"), D("24.50")) == 17
    assert rm.fit_quantity(5, D("1000"), D("25"), D("24.50")) == 5
    assert rm.fit_quantity(5, D("1000"), D("25"), D("26")) == 5  # bad stop: left for validate()


def _trade(**kw):
    base = dict(
        status=TradeStatus.OPEN, quantity=D("10"), filled_quantity=D("10"), entry_price=D("25"),
        entry_fill_price=D("25"), stop_loss_price=D("24"), current_stop_price=None,
        risk_amount=D("10"),
    )
    return SimpleNamespace(**{**base, **kw})


def test_adverse_fill_raises_current_risk_above_approved():
    trade = _trade(entry_fill_price=D("25.40"))
    assert current_risk(trade) == D("14.0")
    assert reserved_risk(trade) == D("14.0")
    assert trade.risk_amount == D("10")


def test_late_extra_shares_count():
    assert reserved_risk(_trade(filled_quantity=D("13"))) == D("13")


def test_raised_stop_lowers_current_risk_but_the_reservation_keeps_the_approval():
    trade = _trade(current_stop_price=D("25.50"))
    assert current_risk(trade) == D("0")
    assert reserved_risk(trade) == D("10")


@pytest.mark.parametrize("status", [TradeStatus.SUBMITTED, TradeStatus.OPEN])
def test_unfilled_ordered_shares_count_while_they_may_still_fill(status):
    """An OPEN trade whose remainder cancel failed can still buy those shares."""
    trade = _trade(status=status, filled_quantity=D("4"), entry_fill_price=D("25.50"))
    assert current_risk(trade) == D("4") * D("1.50") + D("6") * D("1")
    assert reserved_risk(trade) == D("12")
