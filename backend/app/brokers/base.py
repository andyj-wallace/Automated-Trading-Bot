"""
Broker abstraction layer.

Internal Pydantic models and the BaseBroker abstract interface.
All strategy and execution code depends on these types — never on broker-specific objects.
"""

from abc import ABC, abstractmethod
from collections.abc import Awaitable, Callable
from datetime import datetime
from decimal import Decimal
from typing import Literal
from uuid import UUID

from pydantic import BaseModel

# ---------------------------------------------------------------------------
# Internal Pydantic models
# ---------------------------------------------------------------------------


class AccountSummary(BaseModel):
    account_id: str
    net_liquidation: Decimal
    cash_balance: Decimal
    buying_power: Decimal
    gross_position_value: Decimal
    unrealized_pnl: Decimal
    realized_pnl: Decimal
    currency: str = "USD"
    settled_cash: Decimal | None = None       # spendable without a good-faith violation (cash accounts)
    available_funds: Decimal | None = None
    day_trades_remaining: int | None = None   # IBKR: -1 means unlimited


class Position(BaseModel):
    account_id: str
    symbol: str
    quantity: Decimal
    average_cost: Decimal
    market_price: Decimal
    market_value: Decimal
    unrealized_pnl: Decimal


class OrderRequest(BaseModel):
    trade_id: UUID
    symbol: str
    direction: Literal["BUY", "SELL"]
    quantity: Decimal
    order_type: Literal["MKT", "LMT", "STP"] = "MKT"
    limit_price: Decimal | None = None
    stop_price: Decimal | None = None
    tif: Literal["DAY", "GTC"] = "DAY"
    order_ref: str = ""
    strategy_id: UUID | None = None


class OrderResult(BaseModel):
    """Broker state of one order. WORKING is live at the broker; ERROR is state unknown."""

    trade_id: UUID
    broker_order_id: str
    status: Literal["FILLED", "PARTIAL", "WORKING", "REJECTED", "ERROR"]
    filled_quantity: Decimal  # cumulative
    avg_fill_price: Decimal
    ordered_quantity: Decimal | None = None  # total shares the order asked for
    order_ref: str = ""
    error_message: str | None = None
    commission: Decimal = Decimal("0")
    timestamp: datetime

    @property
    def is_terminal(self) -> bool:
        """True when the order is finished at the broker (no shares left working)."""
        return self.status in ("FILLED", "PARTIAL", "REJECTED")


class Execution(BaseModel):
    """One broker fill (execution) of an order."""

    exec_id: str
    order_ref: str
    broker_order_id: str
    side: Literal["BUY", "SELL"]
    quantity: Decimal
    price: Decimal
    commission: Decimal | None = None  # None until the broker reports it
    executed_at: datetime  # UTC, timezone-aware


class PriceUpdate(BaseModel):
    ticker: str
    price: Decimal
    bid: Decimal | None = None
    ask: Decimal | None = None
    day_change: Decimal | None = None
    day_change_pct: Decimal | None = None
    timestamp: datetime                      # when the bot received the tick
    source_timestamp: datetime | None = None  # exchange time of the last trade
    data_mode: str | None = None             # "live", "frozen", "delayed" or "delayed_frozen"


class PriceBar(BaseModel):
    """One OHLCV bar returned by the broker's historical data feed."""

    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: int
    bar_size: str = "1 day"
    wap: Decimal | None = None  # volume-weighted average price of the bar, when the broker gives it


class BrokerConnectionInfo(BaseModel):
    """Broker connection state for operators: what is wrong and what to do about it."""

    state: Literal["connected", "reconnecting", "down", "account_mismatch"]
    down_since: datetime | None = None
    last_connected_at: datetime | None = None
    last_error: str | None = None
    hint: str | None = None


# ---------------------------------------------------------------------------
# Abstract broker interface
# ---------------------------------------------------------------------------

PriceFeedCallback = Callable[[PriceUpdate], Awaitable[None]]


class BaseBroker(ABC):
    """
    Abstract interface for all broker implementations.

    All business logic must depend on this interface — never on IBKRClient
    or MockBroker directly. The concrete implementation is injected via
    app/dependencies.py::get_broker().
    """

    @abstractmethod
    async def connect(self) -> None:
        """Establish connection to the broker."""

    @abstractmethod
    async def disconnect(self) -> None:
        """Close the broker connection."""

    @abstractmethod
    def is_connected(self) -> bool:
        """Return True if currently connected."""

    async def get_intraday_bars(self, symbol: str) -> list[PriceBar]:
        """Today's completed 5-minute bars (regular hours); brokers without them return []."""
        return []

    def connection_info(self) -> BrokerConnectionInfo:
        """Connection state for operators; brokers with richer state override this."""
        return BrokerConnectionInfo(state="connected" if self.is_connected() else "down")

    @abstractmethod
    async def get_account_summary(self) -> AccountSummary:
        """Return current account balances and P&L summary."""

    @abstractmethod
    async def get_positions(self) -> list[Position]:
        """Return all currently open positions."""

    @abstractmethod
    async def subscribe_price_feed(
        self,
        tickers: list[str],
        callback: PriceFeedCallback,
    ) -> None:
        """
        Subscribe to real-time price updates for the given tickers.
        The callback is invoked for each tick received.
        """

    @abstractmethod
    async def place_order(self, order: OrderRequest) -> OrderResult:
        """
        Submit an order to the broker and return the result.
        Waits for acknowledgment/fill before returning.
        """

    @abstractmethod
    async def cancel_order(self, broker_order_id: str) -> bool:
        """
        Cancel a pending order by broker order ID.
        Returns True if the cancellation was accepted.
        """

    @abstractmethod
    async def find_order_by_ref(self, order_ref: str) -> OrderResult | None:
        """State of the latest order carrying this order_ref, or None if the broker has none."""

    @abstractmethod
    async def get_execution_summary(self, order_ref: str) -> OrderResult | None:
        """
        All fills carrying this order_ref aggregated into one FILLED result
        (total shares, volume-weighted price), or None if there are no fills.
        """

    @abstractmethod
    async def get_executions(self) -> list[Execution]:
        """Every execution the broker currently reports."""

    @abstractmethod
    async def unsubscribe_price_feed(self, ticker: str) -> None:
        """Remove a single ticker from the active price subscription."""

    @abstractmethod
    async def validate_ticker(self, symbol: str) -> bool:
        """
        Return True if the symbol is a valid tradeable security.

        Used by the POST /api/v1/symbols endpoint before persisting a new
        watchlist entry. Implementations that cannot validate (e.g. mock)
        should return True.
        """

    @abstractmethod
    async def get_historical_data(
        self,
        symbol: str,
        duration: str = "1 Y",
        bar_size: str = "1 day",
    ) -> list[PriceBar]:
        """
        Fetch OHLCV bars for the given symbol.

        Args:
            symbol:   Ticker symbol, e.g. "AAPL".
            duration: How far back to fetch. IBKR duration string format:
                      "1 Y", "6 M", "3 M", "1 W", "1 D".
            bar_size: Granularity of each bar. IBKR bar size format:
                      "1 day", "1 hour", "30 mins", "5 mins", "1 min".
        """
