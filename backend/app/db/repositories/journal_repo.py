"""Repository for the execution journal: entry decisions, order intents and reconcile runs."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from app.db.models.execution_journal import (
    OPEN_INTENT_STATUSES,
    EntryDecision,
    OrderIntent,
    ReconcileRun,
)


class JournalRepo:
    """Appends execution facts; intents only move forward through their statuses. Caller commits."""

    def __init__(self, session: AsyncSession) -> None:
        self.session = session

    async def add_decision(
        self,
        *,
        trade_id: uuid.UUID,
        symbol: str,
        strategy_id: uuid.UUID | None,
        decision: str,
        reason: str | None,
        proposal: dict,
        inputs: dict,
        policy: dict,
        policy_sha256: str,
    ) -> None:
        self.session.add(EntryDecision(
            trade_id=trade_id, symbol=symbol.upper(), strategy_id=strategy_id, decision=decision,
            reason=reason, proposal=proposal, inputs=inputs, policy=policy,
            policy_sha256=policy_sha256,
        ))
        await self.session.flush()

    async def add_intent(
        self,
        *,
        trade_id: uuid.UUID,
        leg: str,
        order_ref: str,
        side: str,
        quantity: Decimal,
        order_type: str,
        stop_price: Decimal | None = None,
        status: str = "PENDING",
    ) -> uuid.UUID:
        intent = OrderIntent(
            trade_id=trade_id, leg=leg, order_ref=order_ref, side=side, quantity=quantity,
            order_type=order_type, stop_price=stop_price, status=status,
        )
        self.session.add(intent)
        await self.session.flush()
        return intent.id

    async def set_intent(
        self,
        intent_id: uuid.UUID,
        status: str,
        *,
        from_statuses: tuple[str, ...] = OPEN_INTENT_STATUSES,
        broker_order_id: str | None = None,
        broker_status: str | None = None,
        detail: str | None = None,
    ) -> bool:
        """Move an open intent to status; False when it had already been resolved."""
        values: dict = {"status": status}
        if broker_order_id:
            values["broker_order_id"] = broker_order_id
        if broker_status:
            values["broker_status"] = broker_status
        if detail:
            values["detail"] = detail[:2000]
        result = await self.session.execute(
            update(OrderIntent)
            .where(OrderIntent.id == intent_id, OrderIntent.status.in_(from_statuses))
            .values(**values)
            .returning(OrderIntent.id)
        )
        return result.scalar_one_or_none() is not None

    async def entry_intent(self, trade_id: uuid.UUID) -> OrderIntent | None:
        result = await self.session.execute(
            select(OrderIntent).where(OrderIntent.trade_id == trade_id, OrderIntent.leg == "ENTRY")
        )
        return result.scalar_one_or_none()

    async def open_intents(self, created_before: datetime) -> list[OrderIntent]:
        """Intents not yet resolved, created before the given time, oldest first."""
        result = await self.session.execute(
            select(OrderIntent)
            .where(
                OrderIntent.status.in_(OPEN_INTENT_STATUSES),
                OrderIntent.created_at < created_before,
            )
            .order_by(OrderIntent.created_at)
        )
        return list(result.scalars().all())

    async def intents_for(self, trade_id: uuid.UUID) -> list[OrderIntent]:
        result = await self.session.execute(
            select(OrderIntent).where(OrderIntent.trade_id == trade_id).order_by(OrderIntent.created_at)
        )
        return list(result.scalars().all())

    async def decisions_for(self, trade_id: uuid.UUID) -> list[EntryDecision]:
        result = await self.session.execute(
            select(EntryDecision).where(EntryDecision.trade_id == trade_id)
        )
        return list(result.scalars().all())

    async def add_reconcile_run(
        self, *, started_at: datetime, finished_at: datetime, skipped: str | None, counts: dict
    ) -> None:
        self.session.add(ReconcileRun(
            started_at=started_at, finished_at=finished_at, skipped=skipped, counts=counts,
        ))
        await self.session.flush()
