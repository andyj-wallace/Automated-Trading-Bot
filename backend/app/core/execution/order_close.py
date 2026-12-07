from __future__ import annotations

import contextlib
import json
import uuid
from collections.abc import Awaitable, Callable
from decimal import Decimal
from enum import Enum

from app.brokers.base import OrderRequest, OrderResult
from app.core.events import envelope, publish_system_alert
from app.monitoring.logger import error_logger, trading_logger

# Redis channel for trade events — consumed by WebSocket handler and PositionMonitor
TRADE_EVENTS_CHANNEL = "trade_events"


class CloseOutcome(str, Enum):
    CLOSED = "CLOSED"
    PENDING_EXIT = "PENDING_EXIT"  # exit order is working at the broker
    FAILED = "FAILED"  # trade stays CLOSING; the reconciler retries
    NOT_OPEN = "NOT_OPEN"
    MARKET_CLOSED = "MARKET_CLOSED"
    NOT_LEADER = "NOT_LEADER"  # this process does not hold the engine lock; nothing changed


class OrderCloseMixin:
    """Close-path methods mixed into OrderManager: exit orders and exit bookkeeping."""

    async def close_position(
        self,
        trade_id: uuid.UUID,
        reason: str,  # an ExitReason value: "STOP_LOSS" | "TAKE_PROFIT" | "MANUAL" | "STALE_TIMEOUT" | "EXTERNAL" | "TIME_EXIT" | "SIGNAL_EXIT"
        *,
        allow_from_closing: bool = False,
    ) -> CloseOutcome:
        """
        Close a position with one market order, at most once per trade.

        OPEN -> CLOSING (atomic, stores the intended exit_reason) -> order ref
        "<id>:exit" -> CLOSED only after the fill journal shows every share out.
        Sells only the shares still open. Raises ValueError for an unknown reason
        string. Never touches state while the market is closed.
        """
        if not self._session_factory:
            raise RuntimeError("close_position requires a session_factory")

        from app.db.models.trade import ExitReason, TradeDirection
        from app.db.repositories.trade_repo import TradeRepo

        exit_reason = ExitReason(reason)

        async with self._trade_lock(trade_id):
            if not self._is_market_open():
                return CloseOutcome.MARKET_CLOSED
            if not await self.may_mutate_broker():
                return CloseOutcome.NOT_LEADER

            async with self._session_factory() as session:
                trade = await TradeRepo(session).begin_close(
                    trade_id, exit_reason, allow_from_closing=allow_from_closing
                )
                await session.commit()
            if trade is None:
                trading_logger.warning(
                    "close_position: trade not found or not eligible to close",
                    extra={"trade_id": str(trade_id), "exit_reason": reason},
                )
                return CloseOutcome.NOT_OPEN

            symbol = trade.symbol
            close_direction = "SELL" if trade.direction == TradeDirection.BUY else "BUY"
            exit_ref = f"{trade_id}:exit"

            async def fail(alert_type: str, message: str, **details) -> CloseOutcome:
                await publish_system_alert(
                    self._cache,
                    alert_type,
                    message,
                    trade_id=str(trade_id),
                    symbol=symbol,
                    exit_reason=reason,
                    **details,
                )
                return CloseOutcome.FAILED

            return await self._close_open_trade(
                trade_id, exit_reason, trade, symbol, close_direction, exit_ref, fail
            )

    async def _close_open_trade(
        self,
        trade_id: uuid.UUID,
        exit_reason,
        trade,
        symbol: str,
        close_direction: str,
        exit_ref: str,
        fail: Callable[..., Awaitable[CloseOutcome]],
    ) -> CloseOutcome:
        """Cancel the entry and stop, journal their fills, then sell only what is still open."""
        entry_ref = f"{trade_id}:entry"
        try:
            entry = await self._broker.find_order_by_ref(entry_ref)
            if entry is not None and entry.status == "WORKING":
                entry = await self._cancel_and_wait(entry_ref)
        except Exception as exc:
            return await fail(
                "CLOSE_FAILED",
                f"Could not cancel entry order for {symbol}; exit not sent",
                error=str(exc),
            )

        # Look the stop up by ref, not by the saved id: a failed id write can leave that id stale or empty.
        try:
            stop = await self._cancel_and_wait(f"{trade_id}:stop", trade.stop_order_id)
        except Exception as exc:
            return await fail(
                "CLOSE_FAILED",
                f"Could not cancel protective stop for {symbol}; exit not sent",
                error=str(exc),
            )
        if stop is not None and not stop.is_terminal:
            return await fail(
                "CLOSE_FAILED",
                f"Protective stop for {symbol} is still live after cancel; exit not sent",
                status=stop.status,
            )

        try:
            totals, fresh = await self._sync_close_state(trade_id)
        except Exception as exc:
            return await fail(
                "CLOSE_FAILED",
                f"Could not journal fills for {symbol}; exit not sent",
                error=str(exc),
            )

        try:
            existing = await self._broker.find_order_by_ref(exit_ref)
        except Exception as exc:
            return await fail(
                "CLOSE_FAILED",
                f"Could not query broker for existing exit of {symbol}; exit not sent",
                error=str(exc),
            )
        if existing is not None and existing.status == "WORKING":
            await self._record_exit_order(trade_id, existing.broker_order_id)
            return CloseOutcome.PENDING_EXIT

        open_qty = self.open_quantity(fresh, totals)
        fallback = await self._fallback_price(symbol, fresh)
        if open_qty <= 0:
            if entry is None or entry.is_terminal:
                reason = self._exit_reason_for(totals, exit_reason)
                done = await self.finalize_close(trade_id, reason, None, fallback)
                return CloseOutcome.CLOSED if done else CloseOutcome.FAILED
            return await fail(
                "CLOSE_FAILED",
                f"Entry for {symbol} is still live; trade left CLOSING",
            )

        return await self._send_close_order(
            trade_id,
            exit_reason,
            fresh,
            symbol,
            close_direction,
            open_qty,
            exit_ref,
            entry,
            fail,
            fallback,
            previous_exit_id=existing.broker_order_id if existing is not None else None,
        )

    async def _send_close_order(
        self,
        trade_id: uuid.UUID,
        exit_reason,
        trade,
        symbol: str,
        close_direction: str,
        open_qty: Decimal,
        exit_ref: str,
        entry: OrderResult | None,
        fail: Callable[..., Awaitable[CloseOutcome]],
        fallback: Decimal,
        previous_exit_id: str | None = None,
    ) -> CloseOutcome:
        """Sell min(open, broker-held) whole shares, then finalize, wait or report the result."""
        from app.db.models.trade import TradeDirection

        try:
            held = sum(
                (p.quantity for p in await self._broker.get_positions() if p.symbol.upper() == symbol.upper()),
                Decimal("0"),
            )
        except Exception as exc:
            return await fail(
                "CLOSE_FAILED",
                f"Could not read the broker position for {symbol}; exit not sent",
                error=str(exc),
            )
        if trade.direction != TradeDirection.BUY:
            held = -held
        if held <= 0:
            # IBKR reports today's fills only, so a stop that filled on an earlier day looks unfilled
            # here; selling would open a short. The reconciler books the exit from the broker instead.
            return await fail(
                "CLOSE_FAILED",
                f"Broker holds no {symbol}; nothing sold. The reconciler will book the exit.",
            )
        sell_qty = Decimal(int(min(open_qty, held)))
        if sell_qty <= 0:
            return await fail(
                "CLOSE_FAILED",
                f"Open quantity for {symbol} is under one whole share; nothing sold",
            )

        close_request = OrderRequest(
            trade_id=trade_id,
            symbol=symbol,
            direction=close_direction,
            quantity=sell_qty,
            order_type="MKT",
            order_ref=exit_ref,
        )
        # A retry reuses the exit ref, so a lookup after a failed submit must not adopt the old exit.
        order_result, broker_error = await self._place_order_with_retry(
            close_request,
            context="close order",
            exclude_order_ids=frozenset({previous_exit_id}) if previous_exit_id else frozenset(),
            leg="EXIT",
        )
        if order_result is None:
            return await fail(
                "CLOSE_FAILED",
                f"Exit order for {symbol} failed after all retries; trade left CLOSING",
                attempts=self._order_retry_attempts,
                error=str(broker_error),
            )

        try:
            totals, fresh = await self._sync_close_state(trade_id)
        except Exception as exc:
            return await fail(
                "CLOSE_FAILED",
                f"Exit for {symbol} was sent but its fills could not be journaled; trade left CLOSING",
                error=str(exc),
            )
        if self.open_quantity(fresh, totals) <= 0 and (entry is None or entry.is_terminal):
            reason = self._exit_reason_for(totals, exit_reason)
            done = await self.finalize_close(trade_id, reason, None, fallback)
            return CloseOutcome.CLOSED if done else CloseOutcome.FAILED
        if order_result.status == "WORKING":
            await self._record_exit_order(trade_id, order_result.broker_order_id)
            return CloseOutcome.PENDING_EXIT
        if order_result.filled_quantity > 0:
            return await fail(
                "CLOSE_PARTIAL",
                f"Exit for {symbol} only partly filled; trade left CLOSING",
                filled_quantity=str(order_result.filled_quantity),
            )
        return await fail(
            "CLOSE_FAILED",
            f"Exit order for {symbol} was {order_result.status}; trade left CLOSING",
            error=order_result.error_message,
        )

    async def _sync_close_state(self, trade_id: uuid.UUID):
        """Journal the broker's executions, then re-read the trade (sync_fills uses its own session)."""
        from app.db.repositories.trade_repo import TradeRepo

        totals = await self.sync_fills(trade_id)
        async with self._session_factory() as session:
            fresh = await TradeRepo(session).get_by_id(trade_id)
        if fresh is None:
            raise RuntimeError(f"trade {trade_id} not found")
        return totals, fresh

    @staticmethod
    def _exit_reason_for(totals, requested):
        """STOP_LOSS when a protective stop filled any shares, else the requested reason."""
        from app.db.models.trade import ExitReason

        return ExitReason.STOP_LOSS if totals["STOP"].quantity > 0 else requested

    async def _fallback_price(self, symbol: str, trade) -> Decimal:
        """Cached last price for the symbol, else the entry price; values shares with no exit fill."""
        with contextlib.suppress(Exception):
            if self._cache is not None:
                raw = await self._cache.get(f"price:{symbol.upper()}")
                if raw:
                    return Decimal(str(json.loads(raw)["price"]))
        return trade.entry_fill_price or trade.entry_price

    async def finalize_close(
        self,
        trade_id: uuid.UUID,
        exit_reason,
        fill: OrderResult | None,
        fallback_price: Decimal,
    ) -> bool:
        """
        Record a confirmed exit: PnL, CLOSED row, circuit breaker, event, snapshot.

        Never places an order and ignores market hours. Returns True only if this
        call moved the trade CLOSING -> CLOSED, so PnL is recorded exactly once.
        """
        if not self._session_factory:
            raise RuntimeError("finalize_close requires a session_factory")

        from app.db.models.trade import TradeDirection, TradeStatus
        from app.db.repositories.trade_repo import TradeRepo

        totals = await self._journal_totals(trade_id)
        exited = totals["STOP"].quantity + totals["EXIT"].quantity

        async with self._session_factory() as session:
            repo = TradeRepo(session)
            trade = await repo.get_by_id(trade_id)
            if trade is None:
                error_logger.error(
                    "finalize_close: trade not found", extra={"trade_id": str(trade_id)}
                )
                return False
            if trade.status == TradeStatus.OPEN:
                trade = await repo.begin_close(trade_id, exit_reason)
                if trade is None:
                    await session.commit()
                    return False
            elif trade.status != TradeStatus.CLOSING:
                return False

            if exited > 0:
                # Journal path: average every exit leg; shares with no exit fill are valued at fallback.
                unaccounted = max(self.entry_quantity(trade) - exited, Decimal("0"))
                total_qty = exited + unaccounted
                exit_notional = (
                    totals["STOP"].notional
                    + totals["EXIT"].notional
                    + unaccounted * fallback_price
                )
                exit_price = exit_notional / total_qty
                exit_commission = totals["STOP"].commission + totals["EXIT"].commission
                entry_px = trade.entry_fill_price or trade.entry_price
                entry_comm = trade.entry_commission or Decimal("0")
                entry_cost = entry_px * total_qty
                if trade.direction == TradeDirection.BUY:
                    pnl = exit_notional - entry_cost - entry_comm - exit_commission
                else:
                    pnl = entry_cost - exit_notional - entry_comm - exit_commission
            else:
                exit_price, pnl, exit_commission = self._close_pnl(trade, fill, fallback_price)

            closed = await repo.finish_close(
                trade_id,
                exit_price,
                pnl,
                fill.broker_order_id if fill else None,
                exit_reason=exit_reason,
                exit_commission=exit_commission,
            )
            await session.commit()
        if closed is None:
            return False

        if self._readiness is not None:
            self._readiness.stop_ok(trade_id)
        await self._after_close(trade_id, exit_reason, closed, exit_price, pnl)
        return True

    @staticmethod
    def _close_pnl(
        trade, fill: OrderResult | None, fallback_price: Decimal
    ) -> tuple[Decimal, Decimal, Decimal]:
        """Return (exit_price, pnl, exit_commission) for a close; entry and exit fees come off PnL."""
        from app.db.models.trade import TradeDirection

        if fill is not None:
            shares, exit_price = fill.filled_quantity, fill.avg_fill_price
        else:
            shares = trade.filled_quantity if trade.filled_quantity else trade.quantity
            exit_price = fallback_price
        entry = trade.entry_fill_price if trade.entry_fill_price else trade.entry_price
        exit_commission = fill.commission if fill is not None else Decimal("0")
        fees = (trade.entry_commission or Decimal("0")) + exit_commission
        if trade.direction == TradeDirection.BUY:
            pnl = (exit_price - entry) * shares - fees
        else:
            pnl = (entry - exit_price) * shares - fees
        return exit_price, pnl, exit_commission

    async def _after_close(
        self,
        trade_id: uuid.UUID,
        exit_reason,
        closed,
        exit_price: Decimal,
        pnl: Decimal,
    ) -> None:
        """Feed the circuit breaker, log the close, publish trade_closed, and snapshot metrics."""
        if self._circuit_breaker is not None:
            events = self._circuit_breaker.record_closed_trade(
                pnl=pnl,
                account_balance=closed.account_balance_at_entry,
                strategy_id=closed.strategy_id,
            )
            await self._handle_breaker_events(events, closed.strategy_id)

        trading_logger.info(
            "Position closed",
            extra={
                "trade_id": str(trade_id),
                "symbol": closed.symbol,
                "reason": exit_reason.value,
                "exit_price": str(exit_price),
                "pnl": str(pnl),
            },
        )
        if self._cache:
            try:
                await self._cache.publish(
                    TRADE_EVENTS_CHANNEL,
                    envelope(
                        "trade_closed",
                        {
                            "trade_id": str(trade_id),
                            "symbol": closed.symbol,
                            "reason": exit_reason.value,
                            "exit_price": str(exit_price),
                            "pnl": str(pnl),
                        },
                    ),
                )
            except Exception as exc:
                trading_logger.warning(
                    "OrderManager: trade_closed publish failed",
                    extra={"trade_id": str(trade_id), "error": str(exc)},
                )

        try:
            from app.core.metrics.collector import MetricsCollector

            async with self._session_factory() as session:
                await MetricsCollector().record_snapshot(session, self._broker)
        except Exception as exc:
            trading_logger.warning(
                "OrderManager: MetricsCollector snapshot failed on close",
                extra={"trade_id": str(trade_id), "error": str(exc)},
            )

    async def _handle_breaker_events(self, events: list[str], strategy_id: uuid.UUID | None) -> None:
        """Alert on a new daily halt; durably disable a strategy the breaker just killed."""
        for event in events:
            if event == "DAILY_HALT":
                await publish_system_alert(
                    self._cache,
                    "CIRCUIT_BREAKER_HALT",
                    "Daily loss limit reached: new trades are halted for the rest of the trading day",
                )
            elif event == "STRATEGY_KILLED" and strategy_id is not None:
                try:
                    from app.db.repositories.strategy_repo import StrategyRepo

                    async with self._session_factory() as session:
                        await StrategyRepo(session).set_enabled(strategy_id, False)
                        await session.commit()
                except Exception as exc:
                    error_logger.error(
                        "OrderManager: could not disable killed strategy",
                        extra={"strategy_id": str(strategy_id), "error": str(exc)},
                    )
                await publish_system_alert(
                    self._cache,
                    "STRATEGY_AUTO_DISABLED",
                    "Strategy disabled after too many consecutive losses",
                    strategy_id=str(strategy_id),
                )
