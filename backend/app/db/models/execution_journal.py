"""Append-style execution journal: entry decisions, broker order intents and reconcile runs."""

import uuid
from datetime import datetime
from decimal import Decimal

from sqlalchemy import TIMESTAMP, CheckConstraint, ForeignKey, Numeric, String, Text, func
from sqlalchemy.dialects.postgresql import JSONB, UUID
from sqlalchemy.orm import Mapped, mapped_column

from app.db.base import Base

INTENT_STATUSES = (
    "PENDING", "SENDING", "SENT", "REJECTED", "UNKNOWN", "FAILED", "ABANDONED", "NOT_FOUND",
)
OPEN_INTENT_STATUSES = ("PENDING", "SENDING", "UNKNOWN")


class EntryDecision(Base):
    """One entry proposal and its decision, with the inputs and risk policy it was judged on."""

    __tablename__ = "entry_decisions"
    __table_args__ = (
        CheckConstraint("decision IN ('APPROVED','REJECTED')", name="ck_entry_decisions_decision"),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trade_id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), nullable=False, index=True)
    symbol: Mapped[str] = mapped_column(String(10), nullable=False)
    strategy_id: Mapped[uuid.UUID | None] = mapped_column(UUID(as_uuid=True), nullable=True)
    decision: Mapped[str] = mapped_column(String(8), nullable=False)
    reason: Mapped[str | None] = mapped_column(Text, nullable=True)
    proposal: Mapped[dict] = mapped_column(JSONB, nullable=False)
    inputs: Mapped[dict] = mapped_column(JSONB, nullable=False)
    policy: Mapped[dict] = mapped_column(JSONB, nullable=False)
    policy_sha256: Mapped[str] = mapped_column(String(64), nullable=False)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )


class OrderIntent(Base):
    """A broker order the bot decided to send (the outbox row), and what became of it."""

    __tablename__ = "order_intents"
    __table_args__ = (
        CheckConstraint("leg IN ('ENTRY','STOP','EXIT')", name="ck_order_intents_leg"),
        CheckConstraint(
            "status IN ('PENDING','SENDING','SENT','REJECTED','UNKNOWN','FAILED','ABANDONED','NOT_FOUND')",
            name="ck_order_intents_status",
        ),
    )

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    trade_id: Mapped[uuid.UUID] = mapped_column(
        UUID(as_uuid=True), ForeignKey("trades.id", ondelete="CASCADE"), nullable=False, index=True
    )
    leg: Mapped[str] = mapped_column(String(5), nullable=False)
    order_ref: Mapped[str] = mapped_column(String(80), nullable=False)
    side: Mapped[str] = mapped_column(String(4), nullable=False)
    quantity: Mapped[Decimal] = mapped_column(Numeric(precision=18, scale=8), nullable=False)
    order_type: Mapped[str] = mapped_column(String(8), nullable=False)
    stop_price: Mapped[Decimal | None] = mapped_column(Numeric(precision=18, scale=8), nullable=True)
    status: Mapped[str] = mapped_column(String(10), nullable=False, index=True)
    broker_order_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    broker_status: Mapped[str | None] = mapped_column(String(16), nullable=True)
    detail: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now()
    )
    updated_at: Mapped[datetime] = mapped_column(
        TIMESTAMP(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now()
    )


class ReconcileRun(Base):
    """One reconciler run: when it ran, whether it was skipped, and what it did."""

    __tablename__ = "reconcile_runs"

    id: Mapped[uuid.UUID] = mapped_column(UUID(as_uuid=True), primary_key=True, default=uuid.uuid4)
    started_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False, index=True)
    finished_at: Mapped[datetime] = mapped_column(TIMESTAMP(timezone=True), nullable=False)
    skipped: Mapped[str | None] = mapped_column(Text, nullable=True)
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False)
