"""
Execution-journal writes mixed into OrderManager: entry decisions and order intents.

An entry's PENDING trade row, its APPROVED decision and its ENTRY intent are committed
in one transaction, and the intent must be marked SENDING before the broker call; if
either write fails, nothing is sent. Stop and exit intents are recorded on a best-effort
basis: a failed journal write is logged and never holds up an order that reduces risk.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import uuid

from app.brokers.base import OrderRequest, OrderResult
from app.core.execution.entry_inputs import Quote
from app.core.risk.manager import RiskRejectionError, TradeRequest, ValidationResult
from app.monitoring.logger import error_logger

# Best-effort journal writes give up after this long so they can't delay an exit.
JOURNAL_TIMEOUT_SECONDS = 2.0


def intent_outcome(
    result: OrderResult | None, error: BaseException | None, state_unknown: bool = False
) -> tuple[str, dict]:
    """The intent status and fields for a broker call's result."""
    if result is None:
        status = "UNKNOWN" if state_unknown else "FAILED"
        return status, {"detail": str(error) if error else None}
    fields = {
        "broker_order_id": result.broker_order_id or None,
        "broker_status": result.status,
        "detail": result.error_message,
    }
    if state_unknown:
        return "UNKNOWN", fields
    if result.status == "REJECTED":
        return "REJECTED", fields
    if result.status == "ERROR" and not result.broker_order_id:
        return "FAILED", fields
    return "SENT", fields


class OrderJournalMixin:
    """Decision and order-intent records mixed into OrderManager."""

    def _policy(self) -> dict:
        """The settings an entry is judged by; its hash is the decision's policy version."""
        return {
            "risk": self._risk_manager.policy(),
            "entry_inputs": None if self._entry_inputs is None else self._entry_inputs.policy(),
            "account_type": self._account_type,
            "protective_stops": self._protective_stops,
            "paper_ledger": None if self._paper_ledger is None else {
                "capital": str(self._paper_ledger.capital),
                "start": self._paper_ledger.start.isoformat(),
            },
        }

    def _decision_fields(
        self,
        request: TradeRequest,
        decision: str,
        reason: str | None,
        quote: Quote | None,
        validation: ValidationResult | None = None,
    ) -> dict:
        policy = self._policy()
        proposal = request.model_dump(mode="json", exclude={"input_refs"})
        if validation is not None:
            proposal["assessment"] = validation.model_dump(
                mode="json", include={"risk_amount", "estimated_costs", "gap_exposure"}
            )
        return {
            "trade_id": request.trade_id,
            "symbol": request.symbol,
            "strategy_id": request.strategy_id,
            "decision": decision,
            "reason": reason,
            "proposal": proposal,
            "inputs": {
                **(quote.audit_fields() if quote else {}),
                "account_balance": str(request.account_balance),
                **request.input_refs,
            },
            "policy": policy,
            "policy_sha256": hashlib.sha256(
                json.dumps(policy, sort_keys=True, default=str).encode()
            ).hexdigest(),
        }

    async def _journal_pending(
        self,
        session,
        request: TradeRequest,
        quote: Quote | None,
        validation: ValidationResult | None = None,
    ) -> None:
        """Add the APPROVED decision and the ENTRY intent to the session creating the trade."""
        from app.db.repositories.journal_repo import JournalRepo

        journal = JournalRepo(session)
        await journal.add_decision(
            **self._decision_fields(request, "APPROVED", None, quote, validation)
        )
        await journal.add_intent(
            trade_id=request.trade_id, leg="ENTRY", order_ref=f"{request.trade_id}:entry",
            side=request.direction, quantity=request.quantity, order_type="MKT",
        )

    async def _record_rejection(
        self, request: TradeRequest, reason: str, quote: Quote | None
    ) -> None:
        """Record a REJECTED decision; a failure is logged, the rejection stands either way."""
        if not self._session_factory:
            return
        from app.db.repositories.journal_repo import JournalRepo

        async def write() -> None:
            async with self._session_factory() as session:
                await JournalRepo(session).add_decision(
                    **self._decision_fields(request, "REJECTED", reason, quote)
                )
                await session.commit()

        try:
            await asyncio.wait_for(write(), JOURNAL_TIMEOUT_SECONDS)
        except Exception as exc:
            error_logger.error(
                "OrderManager: rejected entry decision not recorded",
                extra={"trade_id": str(request.trade_id), "reason": reason, "error": str(exc)},
            )

    async def _set_entry_intent(
        self, trade_id: uuid.UUID, status: str, *, mandatory: bool = False, **fields
    ) -> None:
        """Move the trade's ENTRY intent; a mandatory write raises on failure, others only log."""
        if not self._session_factory:
            return
        from app.db.repositories.journal_repo import JournalRepo

        try:
            async with self._session_factory() as session:
                journal = JournalRepo(session)
                intent = await journal.entry_intent(trade_id)
                if intent is None:
                    raise LookupError(f"trade {trade_id} has no entry intent")
                if not await journal.set_intent(intent.id, status, **fields):
                    raise LookupError(f"entry intent {intent.id} is already {intent.status}")
                await session.commit()
        except Exception as exc:
            if mandatory:
                raise
            error_logger.error(
                "OrderManager: entry intent not updated",
                extra={"trade_id": str(trade_id), "intent_status": status, "error": str(exc)},
            )

    async def _refuse_dispatch(
        self, request: TradeRequest, reason: str, *, fault: bool = False
    ) -> None:
        """Cancel an approved entry before it reaches the broker, then raise its rejection."""
        if fault:
            error_logger.critical(
                "OrderManager: entry not sent, a mandatory record could not be written",
                extra={"trade_id": str(request.trade_id), "symbol": request.symbol, "reason": reason},
            )
        if self._session_factory:
            try:
                await self._transition(request.trade_id, "CANCELLED")
            except Exception as exc:
                error_logger.error(
                    "OrderManager: refused entry left PENDING for the reconciler",
                    extra={"trade_id": str(request.trade_id), "error": str(exc)},
                )
            await self._set_entry_intent(request.trade_id, "ABANDONED", detail=reason)
        raise RiskRejectionError(reason, request)

    async def _open_intent(self, order: OrderRequest, leg: str) -> uuid.UUID | None:
        """Record a stop or exit order as SENDING; None (logged) when the record fails."""
        if not self._session_factory:
            return None
        from app.db.repositories.journal_repo import JournalRepo

        async def write() -> uuid.UUID:
            async with self._session_factory() as session:
                intent_id = await JournalRepo(session).add_intent(
                    trade_id=order.trade_id, leg=leg, order_ref=order.order_ref or "",
                    side=order.direction, quantity=order.quantity, order_type=order.order_type,
                    stop_price=order.stop_price, status="SENDING",
                )
                await session.commit()
                return intent_id

        try:
            return await asyncio.wait_for(write(), JOURNAL_TIMEOUT_SECONDS)
        except Exception as exc:
            error_logger.error(
                f"OrderManager: {leg.lower()} order intent not recorded; sending it anyway",
                extra={"trade_id": str(order.trade_id), "error": str(exc)},
            )
            return None

    async def _finish_intent(
        self,
        intent_id: uuid.UUID,
        result: OrderResult | None,
        error: BaseException | None,
        *,
        state_unknown: bool = False,
    ) -> None:
        """Record what the broker did with a stop or exit order; failures only log."""
        from app.db.repositories.journal_repo import JournalRepo

        status, fields = intent_outcome(result, error, state_unknown)

        async def write() -> None:
            async with self._session_factory() as session:
                if not await JournalRepo(session).set_intent(intent_id, status, **fields):
                    raise LookupError("intent was already resolved, by the reconciler")
                await session.commit()

        try:
            await asyncio.wait_for(write(), JOURNAL_TIMEOUT_SECONDS)
        except Exception as exc:
            error_logger.error(
                "OrderManager: order intent outcome not recorded",
                extra={"intent_id": str(intent_id), "intent_status": status, "error": str(exc)},
            )
