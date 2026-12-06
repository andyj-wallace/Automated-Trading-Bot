"""
Maps raw ib_async objects to internal Pydantic broker models.

All conversions from IBKR-specific types live here, keeping IBKRClient
free of mapping logic and making the translations easy to test in isolation.
"""

import datetime as dt
from datetime import datetime
from decimal import Decimal, InvalidOperation
from uuid import UUID

from ib_async import AccountValue, BarData, Trade
from ib_async import Position as IBPosition

from app.brokers.base import AccountSummary, Execution, OrderResult, Position, PriceBar

# ---------------------------------------------------------------------------
# AccountSummary
# ---------------------------------------------------------------------------

# IBKR AccountValue tags we care about.  Full list:
# https://ibkrcampus.com/ibkr-api-page/trader-workstation-api/#account-summary-tags
_TAG_NET_LIQUIDATION = "NetLiquidation"
_TAG_CASH_BALANCE = "CashBalance"
_TAG_BUYING_POWER = "BuyingPower"
_TAG_GROSS_POSITION_VALUE = "GrossPositionValue"
_TAG_UNREALIZED_PNL = "UnrealizedPnL"
_TAG_REALIZED_PNL = "RealizedPnL"
_TAG_SETTLED_CASH = "SettledCash"
_TAG_AVAILABLE_FUNDS = "AvailableFunds"
_TAG_DAY_TRADES_REMAINING = "DayTradesRemaining"


def _to_decimal(value: str | None) -> Decimal:
    """Convert a string value to Decimal, returning 0 when missing, unreadable or not finite."""
    number = _optional_decimal(value)
    return Decimal("0") if number is None else number


def _optional_decimal(value: str | None) -> Decimal | None:
    if value in (None, ""):
        return None
    try:
        number = Decimal(str(value))
    except InvalidOperation:
        return None
    return number if number.is_finite() else None


# Which row wins when IBKR reports a tag more than once: USD over the base-currency
# summary; any other currency is ignored because the bot trades only in USD.
_CURRENCY_RANK = {"USD": 2, "BASE": 1, "": 1}


def map_account_summary(account_values: list[AccountValue]) -> AccountSummary:
    """
    Aggregate a list of AccountValue entries into a single AccountSummary.

    IBKR returns one AccountValue per tag per account. We collect the tags
    we need and discard the rest.
    """
    if not account_values:
        raise ValueError("Cannot map empty account_values list to AccountSummary")

    account_id = account_values[0].account
    tag_map: dict[str, str] = {}
    ranks: dict[str, int] = {}
    for av in account_values:
        rank = _CURRENCY_RANK.get(av.currency)
        if av.account != account_id or rank is None or rank < ranks.get(av.tag, 0):
            continue
        tag_map[av.tag], ranks[av.tag] = av.value, rank

    return AccountSummary(
        account_id=account_id,
        net_liquidation=_to_decimal(tag_map.get(_TAG_NET_LIQUIDATION)),
        cash_balance=_to_decimal(tag_map.get(_TAG_CASH_BALANCE)),
        buying_power=_to_decimal(tag_map.get(_TAG_BUYING_POWER)),
        gross_position_value=_to_decimal(tag_map.get(_TAG_GROSS_POSITION_VALUE)),
        unrealized_pnl=_to_decimal(tag_map.get(_TAG_UNREALIZED_PNL)),
        realized_pnl=_to_decimal(tag_map.get(_TAG_REALIZED_PNL)),
        currency="USD",
        settled_cash=_optional_decimal(tag_map.get(_TAG_SETTLED_CASH)),
        available_funds=_optional_decimal(tag_map.get(_TAG_AVAILABLE_FUNDS)),
        day_trades_remaining=(
            int(v) if (v := _optional_decimal(tag_map.get(_TAG_DAY_TRADES_REMAINING))) is not None else None
        ),
    )


# ---------------------------------------------------------------------------
# Position
# ---------------------------------------------------------------------------


def map_position(ib_position: IBPosition) -> Position:
    """
    Map an ib_async Position namedtuple to the internal Position model.

    ib_async Position fields: account, contract, position, avgCost
    Note: market_price and market_value are not always present in position
    data — they are populated separately by the market data feed (Layer 5).
    """
    quantity = _to_decimal(str(ib_position.position))
    avg_cost = _to_decimal(str(ib_position.avgCost))
    market_value = quantity * avg_cost  # best estimate without live price

    return Position(
        account_id=ib_position.account,
        symbol=ib_position.contract.symbol,
        quantity=quantity,
        average_cost=avg_cost,
        market_price=Decimal("0"),  # populated by MarketDataFeed (Layer 5)
        market_value=market_value,
        unrealized_pnl=Decimal("0"),  # populated by MarketDataFeed (Layer 5)
    )


# ---------------------------------------------------------------------------
# OrderResult
# ---------------------------------------------------------------------------

# Full IBKR status reference:
# https://ibkrcampus.com/ibkr-api-page/trader-workstation-api/#order-status
_WORKING = {"PendingSubmit", "PreSubmitted", "Submitted", "ApiPending", "PendingCancel"}
_CANCELLED = {"Cancelled", "ApiCancelled", "Inactive"}


def map_price_bar(bar: BarData, bar_size: str) -> PriceBar:
    """
    Map an ib_async BarData to the internal PriceBar model.

    bar.date is a datetime.datetime for intraday bars and a datetime.date for
    daily bars. Both are normalised to a timezone-aware UTC datetime.
    """
    raw_date = bar.date
    if isinstance(raw_date, dt.datetime):
        timestamp = raw_date if raw_date.tzinfo else raw_date.replace(tzinfo=dt.UTC)
    elif isinstance(raw_date, dt.date):
        timestamp = dt.datetime(raw_date.year, raw_date.month, raw_date.day, tzinfo=dt.UTC)
    else:
        # Fallback: string in "YYYYMMDD" or "YYYYMMDD HH:MM:SS" format
        raw_str = str(raw_date).strip()
        if " " in raw_str:
            timestamp = dt.datetime.strptime(raw_str, "%Y%m%d %H:%M:%S").replace(
                tzinfo=dt.UTC
            )
        else:
            parsed = dt.datetime.strptime(raw_str[:8], "%Y%m%d")
            timestamp = parsed.replace(tzinfo=dt.UTC)

    return PriceBar(
        timestamp=timestamp,
        open=_to_decimal(str(bar.open)),
        high=_to_decimal(str(bar.high)),
        low=_to_decimal(str(bar.low)),
        close=_to_decimal(str(bar.close)),
        volume=max(0, int(bar.volume)),  # IBKR returns -1 if unavailable
        bar_size=bar_size,
        wap=_to_decimal(str(bar.average)) if (getattr(bar, "average", 0) or 0) > 0 else None,
    )


_UNSET_FLOOR = 1e300  # IB's "unset" sentinel is 1.797e308


def fills_commission(fills) -> Decimal:
    """Sum of reported commissions; fills whose report hasn't arrived count as 0."""
    total = Decimal("0")
    for fill in fills:
        value = getattr(getattr(fill, "commissionReport", None), "commission", 0) or 0
        if 0 < value < _UNSET_FLOOR:
            total += Decimal(str(value))
    return total


def map_order_result(trade_id: UUID, trade: Trade) -> OrderResult:
    """Map an ib_async Trade to OrderResult at whatever state the order is in right now."""
    status = trade.orderStatus.status
    fill = trade.orderStatus
    avg_price = _to_decimal(str(fill.avgFillPrice) if fill.avgFillPrice else None)
    filled_qty = _to_decimal(str(fill.filled) if fill.filled else None)

    if status == "Filled":
        mapped = "FILLED"
    elif status in _CANCELLED:
        mapped = "PARTIAL" if filled_qty > 0 else "REJECTED"
    elif status in _WORKING:
        mapped = "WORKING"
    else:
        mapped = "ERROR"

    error_message: str | None = None
    if trade.log:
        errors = [
            entry.message
            for entry in trade.log
            if "error" in entry.message.lower() or "warning" in entry.message.lower()
        ]
        if errors:
            error_message = "; ".join(errors)

    return OrderResult(
        trade_id=trade_id,
        broker_order_id=str(trade.order.orderId),
        status=mapped,  # type: ignore[arg-type]
        filled_quantity=filled_qty,
        avg_fill_price=avg_price,
        ordered_quantity=Decimal(str(trade.order.totalQuantity)),
        order_ref=trade.order.orderRef or "",
        error_message=error_message,
        commission=fills_commission(getattr(trade, "fills", ())),
        timestamp=datetime.now(dt.UTC),
    )


def _reported_commission(fill) -> Decimal | None:
    value = getattr(getattr(fill, "commissionReport", None), "commission", 0) or 0
    if 0 < value < _UNSET_FLOOR:
        return Decimal(str(value))
    return None


def _utc(value: datetime) -> datetime:
    return value.replace(tzinfo=dt.UTC) if value.tzinfo is None else value.astimezone(dt.UTC)


_SIDES = {"BOT": "BUY", "SLD": "SELL"}


def map_executions(fills: list) -> list[Execution]:
    """Map ib_async Fill objects to Execution models, one per fill."""
    executions = []
    for fill in fills:
        execution = fill.execution
        executed_at = getattr(fill, "time", None) or execution.time
        executions.append(
            Execution(
                exec_id=execution.execId,
                order_ref=execution.orderRef or "",
                broker_order_id=str(execution.orderId),
                side=_SIDES[execution.side],
                quantity=Decimal(str(execution.shares)),
                price=Decimal(str(execution.price)),
                commission=_reported_commission(fill),
                executed_at=_utc(executed_at),
            )
        )
    return executions


def trade_id_from_ref(order_ref: str) -> UUID:
    """Order refs look like "<trade uuid>:<entry|exit|stop>"."""
    return UUID(order_ref.split(":")[0])


def summarize_fills(order_ref: str, fills: list) -> OrderResult | None:
    """Aggregate ib_async Fill objects with this orderRef into one FILLED OrderResult."""
    matching = [f for f in fills if f.execution.orderRef == order_ref]
    if not matching:
        return None
    total = sum((_to_decimal(str(f.execution.shares)) for f in matching), Decimal("0"))
    if total <= 0:
        return None
    notional = sum(
        (_to_decimal(str(f.execution.shares)) * _to_decimal(str(f.execution.price)) for f in matching),
        Decimal("0"),
    )
    return OrderResult(
        trade_id=trade_id_from_ref(order_ref),
        broker_order_id=str(matching[-1].execution.orderId),
        status="FILLED",
        filled_quantity=total,
        avg_fill_price=notional / total,
        order_ref=order_ref,
        commission=fills_commission(matching),
        timestamp=datetime.now(dt.UTC),
    )
