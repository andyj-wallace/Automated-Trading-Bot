"""Entries report what IBKR actually did: rejected, working, unknown or filled."""

from __future__ import annotations

from datetime import timedelta
from decimal import Decimal

import pytest

from app.core.execution.order_entry import EntryStateUnknownError, entry_outcome
from app.db.models.trade import TradeStatus
from app.db.repositories.journal_repo import JournalRepo
from tests.integration import test_reconciler as base

# Fixtures and helpers shared with the reconciler tests, bound here so pytest registers the fixtures.
broker = base.broker
cache = base.cache
clock = base.clock
db_engine = base.db_engine
session_factory = base.session_factory
_get = base._get
_manager = base._manager
_request = base._request


async def _entry_intent(session_factory, trade_id):
    async with session_factory() as s:
        return await JournalRepo(s).entry_intent(trade_id)


async def test_broker_rejection_cancels_and_reports_rejected(broker, session_factory, cache):
    broker.next_status = "REJECTED"
    req = _request()
    _, result = await _manager(broker, session_factory, cache).submit_order(req)

    assert entry_outcome(result) == "REJECTED"
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.CANCELLED
    assert (await _entry_intent(session_factory, req.trade_id)).status == "REJECTED"


async def test_unreadable_broker_status_is_unknown_and_left_for_the_reconciler(
    broker, session_factory, cache
):
    broker.next_status = "ERROR"  # IBKR has the order but reports a status the bot can't map
    req = _request()
    _, result = await _manager(broker, session_factory, cache).submit_order(req)

    assert entry_outcome(result) == "UNKNOWN"
    trade = await _get(session_factory, req.trade_id)
    assert trade.status == TradeStatus.SUBMITTED  # not CANCELLED: the order may be live
    assert cache.alerts("ORDER_STATE_UNKNOWN")


async def test_failed_send_with_failed_lookup_raises_unknown(broker, session_factory, cache):
    async def gone(*_a, **_kw):
        raise ConnectionError("gateway gone")

    broker.place_order = gone
    broker.find_order_by_ref = gone
    req = _request()
    with pytest.raises(EntryStateUnknownError):
        await _manager(broker, session_factory, cache).submit_order(req)
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.SUBMITTED
    assert (await _entry_intent(session_factory, req.trade_id)).status == "UNKNOWN"


async def test_working_entry_is_reported_working(broker, session_factory, cache):
    broker.next_status = "WORKING"
    req = _request()
    _, result = await _manager(broker, session_factory, cache).submit_order(req)
    assert entry_outcome(result) == "WORKING"
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.SUBMITTED


async def test_filled_entry_is_reported_filled(broker, session_factory, cache):
    req = _request()
    _, result = await _manager(broker, session_factory, cache).submit_order(req)
    assert entry_outcome(result) == "FILLED"
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.OPEN


async def test_remainder_filling_during_the_cancel_is_reported_filled(broker, session_factory, cache):
    async def fills_instead(broker_order_id):
        ref = broker._ref_by_order_id[broker_order_id]
        broker.set_order_state(ref, "FILLED", base.QTY)
        return True

    broker.cancel_order = fills_instead
    broker.next_status, broker.next_filled_quantity = "WORKING", Decimal("4")
    req = _request()
    _, result = await _manager(broker, session_factory, cache, protective_stops=False).submit_order(req)

    assert entry_outcome(result) == "FILLED"
    assert (await _get(session_factory, req.trade_id)).filled_quantity == base.QTY


async def test_sent_entry_whose_result_cannot_be_saved_is_unknown(broker, session_factory, cache):
    manager = _manager(broker, session_factory, cache)

    async def db_gone(*_a, **_kw):
        raise ConnectionError("database gone")

    manager._record_entry_fill = db_gone
    req = _request()
    with pytest.raises(EntryStateUnknownError, match="not recorded"):
        await manager.submit_order(req)
    assert len(broker.placed_orders) == 1


async def test_reconciler_cancels_an_entry_with_an_unreadable_status(
    broker, session_factory, cache, clock
):
    manager = _manager(broker, session_factory, cache)
    broker.next_status = "ERROR"
    req = _request()
    await manager.submit_order(req)
    cancelled: list[str] = []

    async def record_cancel(broker_order_id):
        cancelled.append(broker_order_id)
        return True

    broker.cancel_order = record_cancel
    clock.state["offset"] = timedelta(minutes=6)
    await base._reconciler(broker, session_factory, manager, cache, clock).run_once()

    assert cancelled == [broker.order_results[f"{req.trade_id}:entry"].broker_order_id]
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.SUBMITTED
