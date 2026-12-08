"""The virtual paper ledger: cash, equity, fees and settlement worked out from trade rows."""

from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.config import Settings
from app.core.risk.costs import CostModel
from app.core.risk.paper_ledger import ledger_state
from app.db.models.trade import TradeStatus

CAPITAL = Decimal("100")
FRIDAY, SATURDAY, MONDAY = date(2026, 12, 4), date(2026, 12, 5), date(2026, 12, 7)


def _trade(status=TradeStatus.OPEN, **kw):
    fields = {
        "symbol": "SCHB", "status": status, "quantity": Decimal("2"), "filled_quantity": Decimal("2"),
        "entry_price": Decimal("25"), "entry_fill_price": Decimal("25"),
        "stop_loss_price": Decimal("24"), "current_stop_price": None,
        "entry_commission": None, "exit_commission": None,
        "exit_price": None, "pnl": None, "closed_at": None,
    }
    return SimpleNamespace(**(fields | kw))


def _lost_ten(**kw):
    return _trade(
        TradeStatus.CLOSED, exit_price=Decimal("20"), pnl=Decimal("-10"),
        closed_at=datetime(2026, 12, 4, 18, tzinfo=UTC), **kw,
    )


def test_losing_ten_of_a_hundred_leaves_ninety():
    state = ledger_state(CAPITAL, [_lost_ten()], {}, MONDAY)
    assert (state.equity, state.cash, state.settled_cash) == (90, 90, 90)
    assert state.realized_pnl == -10


@pytest.mark.parametrize(("today", "settled"), [(FRIDAY, 50), (SATURDAY, 50), (MONDAY, 90)])
def test_sale_proceeds_settle_the_next_trading_day(today, settled):
    assert ledger_state(CAPITAL, [_lost_ten()], {}, today).settled_cash == settled


def test_open_position_is_marked_to_its_price_and_missing_price_to_its_stop():
    priced = ledger_state(CAPITAL, [_trade()], {"SCHB": Decimal("27")}, MONDAY)
    assert (priced.cash, priced.equity, priced.unrealized_pnl) == (50, 104, 4)
    assert ledger_state(CAPITAL, [_trade()], {}, MONDAY).equity == 98


def test_unfilled_orders_do_not_move_the_ledger():
    state = ledger_state(CAPITAL, [_trade(TradeStatus.SUBMITTED, filled_quantity=None)], {}, MONDAY)
    assert (state.cash, state.equity) == (100, 100)


def test_recorded_fees_are_used_and_missing_fees_are_estimated():
    recorded = _lost_ten(entry_commission=Decimal("0.35"), exit_commission=Decimal("0.35"))
    recorded.pnl = Decimal("-10.70")
    assert ledger_state(CAPITAL, [recorded], {}, MONDAY).equity == Decimal("89.30")

    model = CostModel.from_settings(
        SimpleNamespace(commission_plan="ibkr_fixed", slippage_bps=Decimal("5"))
    )
    expected = model.commission(Decimal("2"), Decimal("25")) + model.commission(
        Decimal("2"), Decimal("20")
    )
    state = ledger_state(CAPITAL, [_lost_ten()], {}, MONDAY, model)
    assert state.fees == expected > 0
    assert state.equity == 90 - expected


@pytest.mark.parametrize(
    "values",
    [
        {"paper_ledger_capital": "100"},
        {"paper_ledger_start": "2026-12-07"},
        {"paper_ledger_capital": "0", "paper_ledger_start": "2026-12-07"},
        {
            "paper_ledger_capital": "100", "paper_ledger_start": "2026-12-07",
            "ibkr_trading_mode": "live", "ibkr_market_data_type": 1,
        },
    ],
)
def test_bad_ledger_settings_are_refused(values):
    with pytest.raises(ValidationError, match="(?i)paper_ledger"):
        Settings(_env_file=None, secret_key="x" * 48, database_url="postgresql+asyncpg://x/y", **values)
