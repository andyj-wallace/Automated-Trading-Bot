"""Add entry_decisions, order_intents and reconcile_runs

Revision ID: 0014
Revises: 0013
Create Date: 2026-12-06
"""

from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy.dialects import postgresql

from alembic import op

revision: str = "0014"
down_revision: str | None = "0013"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.create_table(
        "entry_decisions",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("trade_id", postgresql.UUID(as_uuid=True), nullable=False),
        sa.Column("symbol", sa.String(10), nullable=False),
        sa.Column("strategy_id", postgresql.UUID(as_uuid=True), nullable=True),
        sa.Column("decision", sa.String(8), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("proposal", postgresql.JSONB(), nullable=False),
        sa.Column("inputs", postgresql.JSONB(), nullable=False),
        sa.Column("policy", postgresql.JSONB(), nullable=False),
        sa.Column("policy_sha256", sa.String(64), nullable=False),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint(
            "decision IN ('APPROVED','REJECTED')", name="ck_entry_decisions_decision"
        ),
    )
    op.create_index("ix_entry_decisions_trade_id", "entry_decisions", ["trade_id"])

    op.create_table(
        "order_intents",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column(
            "trade_id",
            postgresql.UUID(as_uuid=True),
            sa.ForeignKey("trades.id", ondelete="CASCADE"),
            nullable=False,
        ),
        sa.Column("leg", sa.String(5), nullable=False),
        sa.Column("order_ref", sa.String(80), nullable=False),
        sa.Column("side", sa.String(4), nullable=False),
        sa.Column("quantity", sa.Numeric(18, 8), nullable=False),
        sa.Column("order_type", sa.String(8), nullable=False),
        sa.Column("stop_price", sa.Numeric(18, 8), nullable=True),
        sa.Column("status", sa.String(10), nullable=False),
        sa.Column("broker_order_id", sa.String(32), nullable=True),
        sa.Column("broker_status", sa.String(16), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.TIMESTAMP(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.CheckConstraint("leg IN ('ENTRY','STOP','EXIT')", name="ck_order_intents_leg"),
        sa.CheckConstraint(
            "status IN ('PENDING','SENDING','SENT','REJECTED','UNKNOWN','FAILED','ABANDONED','NOT_FOUND')",
            name="ck_order_intents_status",
        ),
    )
    op.create_index("ix_order_intents_trade_id", "order_intents", ["trade_id"])
    op.create_index("ix_order_intents_status", "order_intents", ["status"])

    op.create_table(
        "reconcile_runs",
        sa.Column("id", postgresql.UUID(as_uuid=True), primary_key=True),
        sa.Column("started_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("finished_at", sa.TIMESTAMP(timezone=True), nullable=False),
        sa.Column("skipped", sa.Text(), nullable=True),
        sa.Column("counts", postgresql.JSONB(), nullable=False),
    )
    op.create_index("ix_reconcile_runs_started_at", "reconcile_runs", ["started_at"])


def downgrade() -> None:
    op.drop_index("ix_reconcile_runs_started_at", table_name="reconcile_runs")
    op.drop_table("reconcile_runs")
    op.drop_index("ix_order_intents_status", table_name="order_intents")
    op.drop_index("ix_order_intents_trade_id", table_name="order_intents")
    op.drop_table("order_intents")
    op.drop_index("ix_entry_decisions_trade_id", table_name="entry_decisions")
    op.drop_table("entry_decisions")
