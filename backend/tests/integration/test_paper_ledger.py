"""A $100 experiment inside a large paper account: sizing and cash checks use the ledger."""

from __future__ import annotations

import uuid
from datetime import timedelta
from decimal import Decimal

import pytest

from app.core import market_calendar
from app.core.risk.manager import RiskRejectionError, TradeRequest
from app.core.risk.paper_ledger import PaperLedger
from app.db.models.trade import ExitReason, TradeDirection, TradeStatus
from app.db.repositories.trade_repo import TradeRepo
from tests.integration import test_reconciler as base

broker = base.broker
cache = base.cache
db_engine = base.db_engine
session_factory = base.session_factory


async def _lose_ten_dollars(session_factory) -> None:
    """Buy 2 shares at $25 and sell them at $20."""
    trade_id = uuid.uuid4()
    async with session_factory() as s:
        repo = TradeRepo(s)
        await repo.create(
            trade_id=trade_id, symbol="SCHB", direction=TradeDirection.BUY, quantity=Decimal("2"),
            entry_price=Decimal("25"), stop_loss_price=Decimal("24.5"),
            take_profit_price=Decimal("26"), reward_to_risk_ratio=Decimal("2"),
            risk_amount=Decimal("1"), account_balance_at_entry=Decimal("100"),
        )
        await repo.update_status(trade_id, TradeStatus.OPEN)
        await repo.record_entry_fill(trade_id, "1", Decimal("25"), Decimal("2"))
        await repo.begin_close(trade_id, ExitReason.STOP_LOSS)
        await repo.finish_close(trade_id, Decimal("20"), Decimal("-10"), "2")
        await s.commit()


def _three_shares() -> TradeRequest:
    return TradeRequest(
        trade_id=uuid.uuid4(), symbol="AAPL", direction="BUY", quantity=Decimal("3"),
        entry_price=Decimal("25"), stop_loss_price=Decimal("24.8"), account_balance=Decimal("90"),
    )


async def test_ledger_replaces_the_broker_account_for_the_cash_check(
    broker, session_factory, cache
):
    await _lose_ten_dollars(session_factory)
    now = {"value": market_calendar.now_et()}
    ledger = PaperLedger(
        Decimal("100"), market_calendar.trading_date(), session_factory, cache,
        clock=lambda: now["value"],
    )
    broker.last_prices["AAPL"] = Decimal("25")
    real = await broker.get_account_summary()
    assert real.net_liquidation > 1000

    applied = await ledger.apply(real)
    assert applied.net_liquidation == Decimal("90")

    manager = base._manager(
        broker, session_factory, cache, account_type="cash", paper_ledger=ledger
    )
    # $75 is more than the $90 minus the $40 sale that has not settled yet.
    with pytest.raises(RiskRejectionError, match="INSUFFICIENT_SETTLED_CASH"):
        await manager.submit_order(_three_shares())

    now["value"] += timedelta(days=7)
    _, result = await manager.submit_order(_three_shares())
    assert result.status == "FILLED"


async def test_trades_before_the_start_date_are_left_out(session_factory, cache):
    await _lose_ten_dollars(session_factory)
    tomorrow = market_calendar.trading_date() + timedelta(days=1)
    state = await PaperLedger(Decimal("100"), tomorrow, session_factory, cache).state()
    assert state.equity == Decimal("100")
