"""
Unit tests for OrderManager (Layer 7.1).

Verifies the full Checkpoint requirement:
  (1) pre-submission entry appears in audit.log
  (2) mock order is placed
  (3) post-confirmation entry appears in audit.log
  (4) trade row persistence is delegated correctly (TradeHandler — tested separately)
  (5) failed post-confirmation audit write escalates to error.log
"""

import asyncio
import uuid
from datetime import UTC, datetime
from decimal import Decimal
from unittest.mock import AsyncMock, patch

import pytest

from app.brokers.base import OrderResult
from app.brokers.mock.client import MockBroker
from app.core.execution.order_entry import EntryStateUnknownError, entry_outcome
from app.core.execution.order_manager import OrderManager
from app.core.risk.manager import RiskManager, RiskRejectionError, TradeRequest

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _request(**kwargs) -> TradeRequest:
    defaults = {
        "trade_id": uuid.uuid4(),
        "symbol": "AAPL",
        "direction": "BUY",
        "quantity": Decimal("10"),
        "entry_price": Decimal("200"),
        "stop_loss_price": Decimal("195"),
        "account_balance": Decimal("100000"),
    }
    defaults.update(kwargs)
    return TradeRequest(**defaults)


@pytest.fixture
async def broker() -> MockBroker:
    b = MockBroker()
    await b.connect()
    return b


@pytest.fixture
def manager(broker: MockBroker) -> OrderManager:
    # order_retry_attempts=1: existing tests assert on a single place_order
    # call / a single failure outcome and aren't testing retry behavior —
    # see TestOrderRetry below for dedicated retry tests.
    return OrderManager(broker, RiskManager(), order_retry_attempts=1)


# ---------------------------------------------------------------------------
# Happy path
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_submit_order_returns_validation_and_result(
    manager: OrderManager,
) -> None:
    req = _request()
    validation, result = await manager.submit_order(req)

    assert validation.trade_id == req.trade_id
    assert result.trade_id == req.trade_id
    assert result.status == "FILLED"


@pytest.mark.asyncio
async def test_submit_order_fills_requested_quantity(manager: OrderManager) -> None:
    req = _request(quantity=Decimal("25"))
    _, result = await manager.submit_order(req)
    assert result.filled_quantity == Decimal("25")


# ---------------------------------------------------------------------------
# Checkpoint (1): pre-submission entry written to audit.log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_pre_submission_audit_entry_written(manager: OrderManager) -> None:
    req = _request()
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        await manager.submit_order(req)

    messages = [c.args[0] for c in mock_audit.info.call_args_list]
    assert "PRE_SUBMISSION" in messages


@pytest.mark.asyncio
async def test_pre_submission_audit_contains_trade_id(manager: OrderManager) -> None:
    req = _request()
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        await manager.submit_order(req)

    pre_call = next(
        c for c in mock_audit.info.call_args_list if c.args[0] == "PRE_SUBMISSION"
    )
    extra = pre_call.kwargs["extra"]
    assert extra["trade_id"] == str(req.trade_id)
    assert extra["symbol"] == "AAPL"
    assert extra["risk_validation"] == "APPROVED"
    assert extra["stop_loss_price"] == "195"


# ---------------------------------------------------------------------------
# Checkpoint (2): mock order is placed
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_broker_place_order_called(broker: MockBroker, manager: OrderManager) -> None:
    req = _request()
    original = broker.place_order
    calls = []

    async def spy(order_request):
        calls.append(order_request)
        return await original(order_request)

    broker.place_order = spy
    await manager.submit_order(req)

    assert len(calls) == 1
    assert calls[0].symbol == "AAPL"
    assert calls[0].trade_id == req.trade_id


@pytest.mark.asyncio
async def test_entry_order_is_plain_market_with_order_ref(
    broker: MockBroker, manager: OrderManager
) -> None:
    """The entry never carries a stop or take-profit; the order_ref ties it to the trade."""
    req = _request(submit_stop_to_broker=True)
    await manager.submit_order(req)

    order = broker.placed_orders[0]
    assert order.order_type == "MKT"
    assert order.stop_price is None
    assert order.order_ref == f"{req.trade_id}:entry"


@pytest.mark.asyncio
async def test_pre_submission_includes_take_profit_and_rr(
    manager: OrderManager,
) -> None:
    """6B.8: pre-submission audit entry includes take_profit_price and R:R."""
    req = _request()
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        await manager.submit_order(req)

    pre_call = next(
        c for c in mock_audit.info.call_args_list if c.args[0] == "PRE_SUBMISSION"
    )
    extra = pre_call.kwargs["extra"]
    assert "take_profit_price" in extra
    assert "reward_to_risk_ratio" in extra
    assert "submit_stop_to_broker" in extra


# ---------------------------------------------------------------------------
# Checkpoint (3): post-confirmation entry written to audit.log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_post_confirmation_audit_entry_written(manager: OrderManager) -> None:
    req = _request()
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        await manager.submit_order(req)

    messages = [c.args[0] for c in mock_audit.info.call_args_list]
    assert "POST_CONFIRMATION" in messages


@pytest.mark.asyncio
async def test_post_confirmation_contains_broker_order_id(
    manager: OrderManager,
) -> None:
    req = _request()
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        await manager.submit_order(req)

    post_call = next(
        c for c in mock_audit.info.call_args_list if c.args[0] == "POST_CONFIRMATION"
    )
    extra = post_call.kwargs["extra"]
    assert extra["broker_order_id"] != ""
    assert extra["status"] == "FILLED"


@pytest.mark.asyncio
async def test_both_audit_entries_written_in_order(manager: OrderManager) -> None:
    req = _request()
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        await manager.submit_order(req)

    messages = [c.args[0] for c in mock_audit.info.call_args_list]
    pre_idx = messages.index("PRE_SUBMISSION")
    post_idx = messages.index("POST_CONFIRMATION")
    assert pre_idx < post_idx


# ---------------------------------------------------------------------------
# Risk rejection propagates — no audit entries written
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_risk_rejection_propagates(manager: OrderManager) -> None:
    req = _request(stop_loss_price=None)
    with pytest.raises(RiskRejectionError):
        await manager.submit_order(req)


@pytest.mark.asyncio
async def test_no_audit_entry_on_risk_rejection(manager: OrderManager) -> None:
    req = _request(stop_loss_price=None)
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit, pytest.raises(RiskRejectionError):
        await manager.submit_order(req)
    mock_audit.info.assert_not_called()


# ---------------------------------------------------------------------------
# Checkpoint (5): failed post-confirmation audit → escalated to error.log
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_failed_post_confirmation_audit_escalates_to_error_log(
    manager: OrderManager,
) -> None:
    req = _request()

    def audit_side_effect(message, **kwargs):
        if message == "POST_CONFIRMATION":
            raise OSError("disk full")

    with (
        patch("app.core.execution.order_manager.audit_logger") as mock_audit,
        patch("app.core.execution.order_manager.error_logger") as mock_error,
    ):
        mock_audit.info.side_effect = audit_side_effect
        # The order is already at the broker: carry on so its outcome and stop are recorded.
        _, result = await manager.submit_order(req)

    assert result.status == "FILLED"
    mock_error.critical.assert_called_once()
    call_extra = mock_error.critical.call_args.kwargs["extra"]
    assert call_extra["trade_id"] == str(req.trade_id)
    assert "disk full" in call_extra["audit_error"]


@pytest.mark.asyncio
async def test_broker_error_still_writes_post_confirmation_as_error(
    broker: MockBroker, manager: OrderManager
) -> None:
    """Broker failure should produce a POST_CONFIRMATION with status=ERROR."""
    req = _request()

    async def failing_place_order(order_request):
        raise ConnectionError("broker unavailable")

    broker.place_order = failing_place_order

    with patch("app.core.execution.order_manager.audit_logger") as mock_audit, pytest.raises(ConnectionError):
        await manager.submit_order(req)

    messages = [c.args[0] for c in mock_audit.info.call_args_list]
    assert "PRE_SUBMISSION" in messages
    assert "POST_CONFIRMATION" in messages

    post_call = next(
        c for c in mock_audit.info.call_args_list if c.args[0] == "POST_CONFIRMATION"
    )
    assert post_call.kwargs["extra"]["status"] == "ERROR"


# ---------------------------------------------------------------------------
# Order retry on transient broker error
# ---------------------------------------------------------------------------


class TestOrderRetry:
    """
    place_order() retries on exceptions raised by the broker (transient
    network/timeout) for both submit_order's entry leg and close_position's
    close leg. backoff is set to 0 so these tests run instantly.
    """

    @pytest.fixture
    def retrying_manager(self, broker: MockBroker) -> OrderManager:
        return OrderManager(
            broker,
            RiskManager(),
            order_retry_attempts=3,
            order_retry_backoff_seconds=0,
        )

    @pytest.mark.asyncio
    async def test_submit_order_succeeds_after_transient_failures(
        self, broker: MockBroker, retrying_manager: OrderManager
    ) -> None:
        calls = {"n": 0}
        original = broker.place_order

        async def flaky(order_request):
            calls["n"] += 1
            if calls["n"] < 3:
                raise ConnectionError("transient")
            return await original(order_request)

        broker.place_order = flaky
        req = _request()

        validation, result = await retrying_manager.submit_order(req)

        assert calls["n"] == 3
        assert result.status == "FILLED"
        assert validation.trade_id == req.trade_id

    @pytest.mark.asyncio
    async def test_retry_finds_recorded_order_instead_of_resubmitting(
        self, broker: MockBroker, retrying_manager: OrderManager
    ) -> None:
        broker.raise_after_next_order = True  # order reaches the broker, then the call raises
        req = _request()

        _, result = await retrying_manager.submit_order(req)

        assert result.status == "FILLED"
        assert len(broker.placed_orders) == 1
        assert result.order_ref == f"{req.trade_id}:entry"

    @pytest.mark.asyncio
    async def test_no_blind_resubmit_when_broker_lookup_also_fails(
        self, broker: MockBroker, retrying_manager: OrderManager
    ) -> None:
        calls = {"n": 0}

        async def fails(order_request):
            calls["n"] += 1
            raise ConnectionError("gateway gone")

        async def lookup_fails(order_ref):
            raise ConnectionError("gateway gone")

        broker.place_order = fails
        broker.find_order_by_ref = lookup_fails

        with pytest.raises(EntryStateUnknownError) as exc:
            await retrying_manager.submit_order(_request())

        assert isinstance(exc.value.__cause__, ConnectionError)
        assert calls["n"] == 1  # the first order may be live; a retry could place a second

    @pytest.mark.asyncio
    async def test_submit_order_raises_after_exhausting_retries(
        self, broker: MockBroker, retrying_manager: OrderManager
    ) -> None:
        calls = {"n": 0}

        async def always_fails(order_request):
            calls["n"] += 1
            raise ConnectionError("broker down")

        broker.place_order = always_fails
        req = _request()

        with pytest.raises(ConnectionError):
            await retrying_manager.submit_order(req)

        assert calls["n"] == 3  # exhausted all attempts, no more

    @pytest.mark.asyncio
    async def test_no_retry_when_broker_returns_rejected_cleanly(
        self, broker: MockBroker, retrying_manager: OrderManager
    ) -> None:
        """A clean REJECTED OrderResult is a decision, not a transient failure."""
        from datetime import UTC, datetime

        from app.brokers.base import OrderResult

        calls = {"n": 0}

        async def rejects(order_request):
            calls["n"] += 1
            return OrderResult(
                trade_id=order_request.trade_id,
                broker_order_id="",
                status="REJECTED",
                filled_quantity=Decimal("0"),
                avg_fill_price=Decimal("0"),
                error_message="insufficient buying power",
                timestamp=datetime.now(UTC),
            )

        broker.place_order = rejects
        req = _request()

        _, result = await retrying_manager.submit_order(req)

        assert calls["n"] == 1
        assert result.status == "REJECTED"

    # close_position() requires a real DB session_factory (it loads/updates
    # the trade row directly), so its retry behavior is covered by the
    # integration suite instead: see TestOrderRetry in
    # tests/integration/test_layer17_e2e.py.


# ---------------------------------------------------------------------------
# P&L after commissions
# ---------------------------------------------------------------------------


async def test_finalize_close_subtracts_commissions_from_pnl():
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock, MagicMock

    from app.brokers.base import OrderResult
    from app.db.models.trade import ExitReason, TradeDirection, TradeStatus

    trade = SimpleNamespace(
        status=TradeStatus.CLOSING, direction=TradeDirection.BUY, entry_fill_price=Decimal("25.00"),
        entry_price=Decimal("25.00"), filled_quantity=Decimal("2"), quantity=Decimal("2"),
        entry_commission=Decimal("0.36"),
    )
    repo = MagicMock()
    repo.get_by_id = AsyncMock(return_value=trade)
    repo.finish_close = AsyncMock(return_value=SimpleNamespace(
        symbol="SCHB", strategy_id=None, account_balance_at_entry=Decimal("100"),
    ))
    session = MagicMock()
    session.commit = AsyncMock()
    session.__aenter__ = AsyncMock(return_value=session)
    session.__aexit__ = AsyncMock(return_value=False)
    fill = OrderResult(
        trade_id=uuid.uuid4(), broker_order_id="9", status="FILLED", filled_quantity=Decimal("2"),
        avg_fill_price=Decimal("26.00"), commission=Decimal("0.36"), timestamp=datetime.now(UTC),
    )
    from app.db.repositories.fill_repo import LegTotals

    zero = LegTotals(quantity=Decimal("0"), notional=Decimal("0"), commission=Decimal("0"))
    empty_journal = {leg: zero for leg in ("ENTRY", "STOP", "EXIT")}
    om = OrderManager(MockBroker(), RiskManager(), session_factory=lambda: session)
    with patch.object(
        OrderManager, "_journal_totals", AsyncMock(return_value=empty_journal)
    ), patch("app.db.repositories.trade_repo.TradeRepo", return_value=repo):
        assert await om.finalize_close(uuid.uuid4(), ExitReason.TAKE_PROFIT, fill, Decimal("26"))
    args, kwargs = repo.finish_close.call_args
    assert args[2] == Decimal("1.28")  # (26 - 25) * 2 - 0.36 - 0.36
    assert kwargs["exit_commission"] == Decimal("0.36")


async def test_cancelled_rejection_record_still_releases_the_entry_count(manager: OrderManager):
    """A cancel during the rejection write must not leave flatten waiting on a phantom entry."""
    manager._record_rejection = AsyncMock(side_effect=asyncio.CancelledError)
    with pytest.raises(asyncio.CancelledError):
        await manager.submit_order(_request(quantity=Decimal("100000")))
    assert await manager.wait_for_entries_idle(0.1)


async def test_entry_records_report_fees_and_gap_exposure(broker: MockBroker) -> None:
    from app.core.risk.costs import PLANS, CostModel

    risk = RiskManager(cost_model=CostModel(PLANS["ibkr_tiered"], Decimal("5")))
    manager = OrderManager(broker, risk, order_retry_attempts=1)
    req = _request(
        quantity=Decimal("17"), entry_price=Decimal("25"), stop_loss_price=Decimal("24.50"),
        take_profit_price=Decimal("26.00"), account_balance=Decimal("1000"),
    )
    with patch("app.core.execution.order_manager.audit_logger") as mock_audit:
        validation, _ = await manager.submit_order(req)

    pre = next(c.kwargs["extra"] for c in mock_audit.info.call_args_list if c.args[0] == "PRE_SUBMISSION")
    assert pre["gap_exposure"] == "416.50"
    assert pre["estimated_costs"] == str(validation.estimated_costs)
    assessment = manager._decision_fields(req, "APPROVED", None, None, validation)["proposal"]["assessment"]
    assert assessment["gap_exposure"] == "416.50"
    assert Decimal(assessment["estimated_costs"]) == validation.estimated_costs > 0


@pytest.mark.parametrize(
    ("status", "filled", "broker_id", "expected"),
    [
        ("FILLED", "10", "1", "FILLED"),
        ("PARTIAL", "4", "1", "PARTIAL"),
        ("WORKING", "4", "1", "PARTIAL"),
        ("WORKING", "0", "1", "WORKING"),
        ("REJECTED", "0", "1", "REJECTED"),
        ("ERROR", "0", "1", "UNKNOWN"),
        ("ERROR", "0", "", "FAILED"),
    ],
)
def test_entry_outcome(status, filled, broker_id, expected):
    result = OrderResult(
        trade_id=uuid.uuid4(), broker_order_id=broker_id, status=status,
        filled_quantity=Decimal(filled), avg_fill_price=Decimal("0"), timestamp=datetime.now(UTC),
    )
    assert entry_outcome(result) == expected
