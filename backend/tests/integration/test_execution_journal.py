"""Entry decisions, order intents and reconcile runs are recorded, and a failed mandatory record stops the order."""

from __future__ import annotations

import contextlib
import logging
import uuid
from datetime import timedelta
from decimal import Decimal

import pytest
from sqlalchemy import select

from app.brokers.base import OrderRequest
from app.brokers.mock.client import MockBroker
from app.core.execution.order_manager import CloseOutcome
from app.core.risk.manager import RiskRejectionError
from app.db.models.execution_journal import ReconcileRun
from app.db.models.trade import TradeDirection, TradeStatus
from app.db.repositories.journal_repo import JournalRepo
from app.db.repositories.trade_repo import TradeRepo
from app.monitoring.logger import CheckedFileHandler
from tests.integration import test_reconciler as base

# Fixtures and helpers shared with the reconciler tests, bound here so pytest registers the fixtures.
cache = base.cache
clock = base.clock
db_engine = base.db_engine
session_factory = base.session_factory
_get = base._get
_manager = base._manager
_reconciler = base._reconciler
_request = base._request


class CountingBroker(MockBroker):
    """MockBroker that remembers every order_ref sent to place_order."""

    def __init__(self) -> None:
        super().__init__()
        self.sent: list[str] = []

    async def place_order(self, order: OrderRequest):
        self.sent.append(order.order_ref)
        return await super().place_order(order)


@pytest.fixture
async def broker():
    b = CountingBroker()
    await b.connect()
    b.last_prices["AAPL"] = base.ENTRY
    yield b
    await b.disconnect()


@pytest.fixture
def broken_audit_file(tmp_path):
    """Point the audit logger at a real file handler whose writes fail (its file is open read-only)."""
    audit = logging.getLogger("audit")
    handler = CheckedFileHandler(tmp_path / "audit.log", mode="a", encoding="utf-8")
    handler.stream.close()
    saved_handlers, saved_level = list(audit.handlers), audit.level
    with open(handler.baseFilename, encoding="utf-8") as read_only:
        handler.stream = read_only
        audit.handlers = [handler]
        audit.setLevel(logging.INFO)
        yield
    audit.handlers, audit.level = saved_handlers, saved_level
    handler.stream = None


async def _journal(session_factory, trade_id):
    async with session_factory() as s:
        repo = JournalRepo(s)
        return await repo.decisions_for(trade_id), await repo.intents_for(trade_id)


async def _runs(session_factory) -> list[ReconcileRun]:
    async with session_factory() as s:
        return list((await s.execute(select(ReconcileRun).order_by(ReconcileRun.started_at))).scalars())


async def test_filled_entry_records_approved_decision_and_sent_intents(broker, session_factory, cache):
    req = _request()
    req.input_refs = {"signal_id": "sig-1", "strategy_config_sha256": "a" * 64}
    await _manager(broker, session_factory, cache).submit_order(req)

    decisions, intents = await _journal(session_factory, req.trade_id)
    assert [d.decision for d in decisions] == ["APPROVED"]
    assert decisions[0].inputs["signal_id"] == "sig-1"
    assert decisions[0].inputs["account_balance"] == str(base.BAL)
    assert decisions[0].proposal["quantity"] == str(base.QTY)
    assert len(decisions[0].policy_sha256) == 64
    assert decisions[0].policy["risk"]["max_risk_pct"]
    assert [(i.leg, i.status) for i in intents] == [("ENTRY", "SENT"), ("STOP", "SENT")]
    assert intents[0].order_ref == f"{req.trade_id}:entry"
    assert intents[0].broker_order_id == broker.order_results[f"{req.trade_id}:entry"].broker_order_id


async def test_policy_hash_is_stable_for_the_same_settings(broker, session_factory, cache):
    manager = _manager(broker, session_factory, cache)
    first, second = _request(), _request("MSFT")
    broker.last_prices["MSFT"] = base.ENTRY
    await manager.submit_order(first)
    await manager.submit_order(second)
    (d1,), _ = await _journal(session_factory, first.trade_id)
    (d2,), _ = await _journal(session_factory, second.trade_id)
    assert d1.policy_sha256 == d2.policy_sha256


async def test_rejected_entry_records_rejected_decision_and_sends_nothing(
    broker, session_factory, cache
):
    req = _request()
    req.quantity = Decimal("1000")  # 1000 x 5 risk is far over 1% of the account
    with pytest.raises(RiskRejectionError) as exc:
        await _manager(broker, session_factory, cache).submit_order(req)

    decisions, intents = await _journal(session_factory, req.trade_id)
    assert [(d.decision, d.reason) for d in decisions] == [("REJECTED", exc.value.reason)]
    assert intents == []
    assert broker.sent == []


async def test_unwritable_audit_file_refuses_the_entry(
    broker, session_factory, cache, broken_audit_file
):
    req = _request()
    with pytest.raises(RiskRejectionError, match="AUDIT_WRITE_FAILED"):
        await _manager(broker, session_factory, cache).submit_order(req)

    assert broker.sent == []
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.CANCELLED
    _, intents = await _journal(session_factory, req.trade_id)
    assert [(i.leg, i.status) for i in intents] == [("ENTRY", "ABANDONED")]
    assert "AUDIT_WRITE_FAILED" in intents[0].detail


async def test_failed_sending_mark_refuses_the_entry(broker, session_factory, cache, monkeypatch):
    real_set = JournalRepo.set_intent

    async def failing_set(self, intent_id, status, **kw):
        if status == "SENDING":
            raise ConnectionError("database went away")
        return await real_set(self, intent_id, status, **kw)

    monkeypatch.setattr(JournalRepo, "set_intent", failing_set)
    req = _request()
    with pytest.raises(RiskRejectionError, match="JOURNAL_WRITE_FAILED"):
        await _manager(broker, session_factory, cache).submit_order(req)

    assert broker.sent == []
    assert (await _get(session_factory, req.trade_id)).status == TradeStatus.CANCELLED
    _, intents = await _journal(session_factory, req.trade_id)
    assert [i.status for i in intents] == ["ABANDONED"]


async def test_entry_intent_resolved_elsewhere_refuses_the_entry(broker, session_factory, cache):
    """If the reconciler already gave the intent up, the late sender must not send it."""
    manager = _manager(broker, session_factory, cache)
    real_journal = manager._journal_pending

    async def abandoned_at_once(session, request, quote, validation=None):
        await real_journal(session, request, quote, validation)
        intent = await JournalRepo(session).entry_intent(request.trade_id)
        await JournalRepo(session).set_intent(intent.id, "ABANDONED", detail="never sent")

    manager._journal_pending = abandoned_at_once
    req = _request()
    with pytest.raises(RiskRejectionError, match="JOURNAL_WRITE_FAILED"):
        await manager.submit_order(req)
    assert broker.sent == []


async def _seed_stuck_entry(session_factory, status: TradeStatus, intent_status: str) -> uuid.UUID:
    """A trade and its entry intent as a crash left them."""
    tid = uuid.uuid4()
    async with session_factory() as s:
        repo = TradeRepo(s)
        await repo.create(
            trade_id=tid, symbol="AAPL", direction=TradeDirection.BUY, quantity=base.QTY,
            entry_price=base.ENTRY, stop_loss_price=base.STOP, take_profit_price=Decimal("210"),
            reward_to_risk_ratio=Decimal("2"), risk_amount=Decimal("50"),
            account_balance_at_entry=base.BAL,
        )
        if status != TradeStatus.PENDING:
            await repo.update_status(tid, status)
        await JournalRepo(s).add_intent(
            trade_id=tid, leg="ENTRY", order_ref=f"{tid}:entry", side="BUY", quantity=base.QTY,
            order_type="MKT", status=intent_status,
        )
        await s.commit()
    return tid


async def test_restart_recovers_entry_intents_without_sending_again(
    broker, session_factory, cache, clock
):
    never_sent = await _seed_stuck_entry(session_factory, TradeStatus.PENDING, "PENDING")
    sent = await _seed_stuck_entry(session_factory, TradeStatus.SUBMITTED, "SENDING")
    lost = await _seed_stuck_entry(session_factory, TradeStatus.SUBMITTED, "SENDING")
    # The crash came after the broker took this order but before the intent was updated.
    await broker.place_order(OrderRequest(
        trade_id=sent, symbol="AAPL", direction="BUY", quantity=base.QTY, order_type="MKT",
        order_ref=f"{sent}:entry",
    ))
    broker.sent.clear()
    clock.state["offset"] = timedelta(minutes=6)
    rec = _reconciler(broker, session_factory, _manager(broker, session_factory, cache), cache, clock)

    report = await rec.run_once()

    entries = {}
    for tid in (never_sent, sent, lost):
        async with session_factory() as s:
            entries[tid] = await JournalRepo(s).entry_intent(tid)
    assert {t: i.status for t, i in entries.items()} == {
        never_sent: "ABANDONED", sent: "SENT", lost: "NOT_FOUND"
    }
    adopted = entries[sent]
    assert adopted.broker_order_id == broker.order_results[f"{sent}:entry"].broker_order_id
    assert not [ref for ref in broker.sent if ref.endswith(":entry")]
    assert report.counts["intent_found"] == 1

    await rec.run_once()  # resolved intents are left alone
    assert not [ref for ref in broker.sent if ref.endswith(":entry")]


async def test_intent_from_an_earlier_day_asks_for_a_manual_check(
    broker, session_factory, cache, clock
):
    tid = await _seed_stuck_entry(session_factory, TradeStatus.SUBMITTED, "SENDING")
    clock.state["offset"] = timedelta(days=2)
    rec = _reconciler(broker, session_factory, _manager(broker, session_factory, cache), cache, clock)
    await rec.run_once()
    async with session_factory() as s:
        intent = await JournalRepo(s).entry_intent(tid)
    assert intent.status == "NOT_FOUND"
    assert "check IBKR by hand" in intent.detail


async def test_abandon_never_overwrites_an_intent_its_sender_just_marked(
    broker, session_factory, cache, clock
):
    tid = await _seed_stuck_entry(session_factory, TradeStatus.PENDING, "PENDING")
    real_find = broker.find_order_by_ref

    async def sender_moves_first(order_ref):
        async with session_factory() as s:
            repo = JournalRepo(s)
            await repo.set_intent((await repo.entry_intent(tid)).id, "SENDING")
            await s.commit()
        return await real_find(order_ref)

    broker.find_order_by_ref = sender_moves_first
    clock.state["offset"] = timedelta(minutes=3)
    rec = _reconciler(broker, session_factory, _manager(broker, session_factory, cache), cache, clock)
    await rec._resolve_intents(clock(), base.ReconcileReport())
    async with session_factory() as s:
        assert (await JournalRepo(s).entry_intent(tid)).status == "SENDING"


async def test_stop_intent_never_borrows_another_stops_order(broker, session_factory, cache, clock):
    manager = _manager(broker, session_factory, cache)
    req = _request()
    await manager.submit_order(req)
    async with session_factory() as s:
        orphan = await JournalRepo(s).add_intent(
            trade_id=req.trade_id, leg="STOP", order_ref=f"{req.trade_id}:stop", side="SELL",
            quantity=base.QTY, order_type="STP", stop_price=base.STOP, status="SENDING",
        )
        await s.commit()
    clock.state["offset"] = timedelta(minutes=6)
    rec = _reconciler(broker, session_factory, manager, cache, clock)
    await rec._resolve_intents(clock(), base.ReconcileReport())

    _, intents = await _journal(session_factory, req.trade_id)
    (left,) = [i for i in intents if i.id == orphan]
    assert left.status == "NOT_FOUND"
    assert left.broker_order_id is None


async def test_exception_while_sending_an_exit_leaves_its_intent_for_the_reconciler(
    broker, session_factory, cache, monkeypatch
):
    manager = _manager(broker, session_factory, cache)
    req = _request()
    await manager.submit_order(req)

    async def lock_check_blows_up(*a, **kw):
        raise RuntimeError("redis read failed")

    monkeypatch.setattr(manager, "_place_attempts", lock_check_blows_up)
    with contextlib.suppress(RuntimeError):
        await manager.close_position(req.trade_id, "MANUAL")
    _, intents = await _journal(session_factory, req.trade_id)
    assert [i.status for i in intents if i.leg == "EXIT"] == ["UNKNOWN"]


async def test_young_intents_are_left_for_their_sender(broker, session_factory, cache, clock):
    tid = await _seed_stuck_entry(session_factory, TradeStatus.PENDING, "PENDING")
    rec = _reconciler(broker, session_factory, _manager(broker, session_factory, cache), cache, clock)
    await rec.run_once()
    _, (intent,) = await _journal(session_factory, tid)
    assert intent.status == "PENDING"


async def test_failed_exit_intent_write_never_blocks_the_close(
    broker, session_factory, cache, monkeypatch
):
    manager = _manager(broker, session_factory, cache)
    req = _request()
    await manager.submit_order(req)
    real_add = JournalRepo.add_intent

    async def failing_add(self, **kw):
        if kw["leg"] == "EXIT":
            raise ConnectionError("database went away")
        return await real_add(self, **kw)

    monkeypatch.setattr(JournalRepo, "add_intent", failing_add)
    assert await manager.close_position(req.trade_id, "MANUAL") == CloseOutcome.CLOSED
    assert f"{req.trade_id}:exit" in broker.sent


async def test_close_records_exit_intent(broker, session_factory, cache):
    manager = _manager(broker, session_factory, cache)
    req = _request()
    await manager.submit_order(req)
    assert await manager.close_position(req.trade_id, "MANUAL") == CloseOutcome.CLOSED
    _, intents = await _journal(session_factory, req.trade_id)
    assert ("EXIT", "SENT") in [(i.leg, i.status) for i in intents]


async def test_every_reconcile_run_is_recorded_even_when_skipped(
    broker, session_factory, cache, clock
):
    rec = _reconciler(broker, session_factory, _manager(broker, session_factory, cache), cache, clock)
    async with session_factory() as s:
        await s.execute(ReconcileRun.__table__.delete())
        await s.commit()
    await rec.run_once()
    await broker.disconnect()
    skipped = await rec.run_once()

    runs = await _runs(session_factory)
    assert [r.skipped for r in runs] == [None, skipped.skipped]
    assert skipped.skipped
    assert all(r.finished_at >= r.started_at for r in runs)
