from __future__ import annotations

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from app.brokers.base import OrderResult
from app.core.execution.entry_inputs import Quote
from app.core.risk.manager import RiskRejectionError, TradeRequest, ValidationResult
from app.monitoring.logger import risk_logger


class OrderRecordsMixin:
    """Trade-row (DB) helpers mixed into OrderManager: create, check and record rows."""

    # ------------------------------------------------------------------
    # DB helpers
    # ------------------------------------------------------------------

    async def _create_pending(
        self,
        request: TradeRequest,
        validation: ValidationResult,
        quote: Quote | None = None,
    ) -> None:
        """Commit the PENDING trade, its APPROVED decision and its ENTRY intent together."""
        from app.db.models.trade import TradeDirection
        from app.db.repositories.trade_repo import TradeRepo

        async with self._session_factory() as session:
            repo = TradeRepo(session)
            await repo.create(
                trade_id=request.trade_id,
                symbol=request.symbol,
                direction=TradeDirection(request.direction),
                quantity=request.quantity,
                entry_price=request.entry_price,
                stop_loss_price=request.stop_loss_price,  # type: ignore[arg-type]
                take_profit_price=validation.take_profit_price,
                reward_to_risk_ratio=validation.reward_to_risk_ratio,
                risk_amount=validation.risk_amount,
                account_balance_at_entry=validation.account_balance_at_entry,
                strategy_id=request.strategy_id,
                exit_deadline=request.exit_deadline,
            )
            await self._journal_pending(session, request, quote, validation)
            await session.commit()

    async def _check_account_rules(self, request: TradeRequest, active_trades: list) -> None:
        """Cash accounts pay only with settled cash; margin accounts need funds and a spare day trade."""
        from app.db.models.trade import TradeStatus

        try:
            summary = await self._broker.get_account_summary()
            if self._paper_ledger is not None:
                summary = await self._paper_ledger.apply(summary)
        except Exception as exc:
            self._reject_entry(request, "ACCOUNT_UNAVAILABLE", f"could not read the account: {exc}")
        if not (summary.net_liquidation.is_finite() and summary.net_liquidation > 0):
            self._reject_entry(
                request, "ACCOUNT_FACT_MISSING",
                f"account net liquidation is {summary.net_liquidation}",
            )
        margin = self._account_type == "margin"
        if margin:
            if summary.day_trades_remaining is None:
                self._reject_entry(
                    request, "ACCOUNT_FACT_MISSING", "IBKR did not report day trades remaining"
                )
            if summary.day_trades_remaining == 0:  # -1 means unlimited
                self._reject_entry(
                    request, "NO_DAY_TRADES_LEFT",
                    "IBKR reports 0 day trades left; a same-day stop-out would flag the account",
                )
            funds, label = summary.available_funds, "available funds"
        else:
            funds, label = summary.settled_cash, "settled cash"
        if funds is None or not funds.is_finite():
            self._reject_entry(request, "ACCOUNT_FACT_MISSING", f"IBKR did not report {label}")
        # IBKR refreshes account values about every 3 minutes, so reserve orders it may not have counted yet.
        # The paper ledger counts fills at once, so it only needs the unfilled orders reserved.
        recent_fill_cutoff = datetime.now(UTC) - timedelta(minutes=5)
        reserve_recent_fills = self._paper_ledger is None
        reserved = sum(
            (
                (t.filled_quantity or t.quantity) * (t.entry_fill_price or t.entry_price)
                for t in active_trades
                if t.status in (TradeStatus.PENDING, TradeStatus.SUBMITTED)
                or (reserve_recent_fills and t.executed_at >= recent_fill_cutoff)
            ),
            Decimal("0"),
        )
        fee = self._cost_model.commission(request.quantity, request.entry_price) if self._cost_model else Decimal("0")
        needed = request.quantity * request.entry_price + fee
        if needed > funds - reserved:
            self._reject_entry(
                request, "INSUFFICIENT_FUNDS" if margin else "INSUFFICIENT_SETTLED_CASH",
                f"needs {needed:.2f}; {label} {funds:.2f} minus {reserved:.2f} reserved",
            )

    @staticmethod
    def _reject_entry(request: TradeRequest, code: str, detail: str) -> None:
        risk_logger.warning(
            "OrderManager: entry rejected",
            extra={"trade_id": str(request.trade_id), "symbol": request.symbol, "reason": code, "detail": detail},
        )
        raise RiskRejectionError(reason=f"{code}: {detail}", request=request)

    async def _record_entry_fill(self, trade_id: uuid.UUID, result: OrderResult) -> None:
        from app.db.repositories.trade_repo import TradeRepo

        async with self._session_factory() as session:
            await TradeRepo(session).record_entry_fill(
                trade_id, result.broker_order_id, result.avg_fill_price, result.filled_quantity,
                commission=result.commission,
            )
            await session.commit()

    async def _record_exit_order(self, trade_id: uuid.UUID, order_id: str) -> None:
        from app.db.repositories.trade_repo import TradeRepo

        async with self._session_factory() as session:
            await TradeRepo(session).set_exit_order(trade_id, order_id)
            await session.commit()

    async def _record_stop_order(
        self, trade_id: uuid.UUID, order_id: str, stop_price: Decimal
    ) -> None:
        from app.db.repositories.trade_repo import TradeRepo

        async with self._session_factory() as session:
            await TradeRepo(session).set_stop_order(trade_id, order_id, stop_price)
            await session.commit()
        if self._readiness is not None:
            self._readiness.stop_ok(trade_id)

    async def _record_entry_order(self, trade_id: uuid.UUID, order_id: str) -> None:
        from app.db.repositories.trade_repo import TradeRepo

        async with self._session_factory() as session:
            await TradeRepo(session).set_entry_order(trade_id, order_id)
            await session.commit()
