"""D1-D3 and E3/E6 backend: trading controls, manual close/order, active trades, signals, bars."""

import uuid
from datetime import UTC, date, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.api.v1 import signals, symbols, trades, trading
from app.brokers.base import BrokerConnectionInfo, OrderResult
from app.core.execution.entry_inputs import EntryInputError
from app.core.execution.order_entry import EntryStateUnknownError
from app.core.execution.order_manager import CloseOutcome
from app.core.risk.growth import GrowthPolicy
from app.core.risk.manager import RiskManager, RiskRejectionError
from app.core.trading_state import TradingState
from app.dependencies import get_db, get_engine
from tests.unit.execution.test_entry_inputs import BAD_QUOTES
from tests.unit.execution.test_entry_inputs import _inputs as _quote_inputs

NOW = datetime(2026, 10, 19, 15, 0, tzinfo=UTC)


class FakeCache:
    def __init__(self, fail: bool = False):
        self.data: dict[str, str] = {}
        self.fail = fail

    async def get(self, key):
        if self.fail:
            raise ConnectionError("redis down")
        return self.data.get(key)

    async def set(self, key, value, ttl=None):
        self.data[key] = value

    async def delete(self, key):
        self.data.pop(key, None)


def trade_row(symbol="AAPL", status="OPEN"):
    return SimpleNamespace(
        id=uuid.uuid4(), strategy_id=None, symbol=symbol, direction="BUY",
        quantity=Decimal("10"), entry_price=Decimal("150"), stop_loss_price=Decimal("148"),
        take_profit_price=Decimal("154"), reward_to_risk_ratio=Decimal("2"), exit_price=None,
        exit_reason=None, status=status, risk_amount=Decimal("20"),
        account_balance_at_entry=Decimal("100000"), entry_fill_price=None, filled_quantity=None,
        current_stop_price=None, close_attempts=0, pnl=None, executed_at=NOW, closed_at=None,
        created_at=NOW,
    )


@pytest.fixture
def env(monkeypatch):
    cache = FakeCache()
    order_manager = SimpleNamespace(
        close_position=AsyncMock(return_value=CloseOutcome.CLOSED),
        submit_order=AsyncMock(return_value=(None, _broker_result())),
        wait_for_entries_idle=AsyncMock(return_value=True),
        adopt_entry_fill=AsyncMock(return_value=True),
    )
    engine = SimpleNamespace(
        trading_state=TradingState(cache),
        order_manager=order_manager,
        scheduler=SimpleNamespace(last_cycle_at=NOW),
        risk_manager=RiskManager(),
        circuit_breaker=SimpleNamespace(is_halted=lambda: False),
        entry_readiness=SimpleNamespace(blocked_reasons=lambda: []),
        broker=SimpleNamespace(
            is_connected=lambda: True,
            connection_info=lambda: BrokerConnectionInfo(state="connected"),
            get_account_summary=AsyncMock(
                return_value=SimpleNamespace(net_liquidation=Decimal("100000"))
            ),
            find_order_by_ref=AsyncMock(return_value=None),
            cancel_order=AsyncMock(return_value=True),
        ),
        settings=SimpleNamespace(
            trading_capital_limit=None, commission_plan="ibkr_fixed", account_type="cash"
        ),
        growth=GrowthPolicy(True, Decimal("2000"), 2, frozenset({"SCHB"})),
        get_equity=AsyncMock(return_value=Decimal("100")),
        paper_ledger=None,
        is_leader=True,
        market_open=lambda: True,
        in_eval_window=lambda: False,
        entry_inputs=SimpleNamespace(
            quote=AsyncMock(return_value=SimpleNamespace(price=Decimal("150")))
        ),
    )
    order_manager.cancel_order = engine.broker.cancel_order
    app = FastAPI()
    for module in (trading, trades, signals, symbols):
        app.include_router(module.router, prefix="/api/v1")
    db = AsyncMock()
    app.dependency_overrides[get_engine] = lambda: engine
    app.dependency_overrides[get_db] = lambda: db
    return SimpleNamespace(
        client=TestClient(app), engine=engine, cache=cache, monkeypatch=monkeypatch, app=app
    )


async def test_redis_down_is_treated_as_paused():
    assert await TradingState(FakeCache(fail=True)).is_paused() is True


async def test_pause_resume_roundtrip():
    state = TradingState(FakeCache())
    assert await state.is_paused() is False
    await state.pause("test")
    assert await state.is_paused() is True
    await state.resume()
    assert await state.is_paused() is False


def test_status_shape(env):
    env.monkeypatch.setattr(trading.TradeRepo, "get_open_trades", AsyncMock(return_value=[trade_row()]))
    data = env.client.get("/api/v1/trading/status").json()["data"]
    assert data == {
        "paused": False, "market_open": True, "in_eval_window": False,
        "broker_connected": True, "engine_lock_held": True,
        "scheduler_last_cycle_at": NOW.isoformat(), "open_trade_count": 1,
        "circuit_breaker_halted": False,
        "entries_blocked_reasons": [],
        "entry_halt": None,
        "paper_ledger": None,
        "broker": {
            "state": "connected", "down_since": None, "last_connected_at": None,
            "last_error": None, "hint": None,
        },
        "growth_mode": {
            "enabled": True, "active": True, "equity": "100", "exit_equity": "2000",
            "progress_pct": "5.0", "max_open_positions": 2, "universe": ["SCHB"],
            "commission_plan": "ibkr_fixed", "account_type": "cash", "capital_limit": None,
        },
    }


def test_status_reports_broker_outage_and_hint(env):
    env.monkeypatch.setattr(trading.TradeRepo, "get_open_trades", AsyncMock(return_value=[]))
    env.engine.broker.is_connected = lambda: False
    env.engine.broker.connection_info = lambda: BrokerConnectionInfo(
        state="down", down_since=NOW, last_error="Connect call failed", hint="Check IBKR Mobile"
    )
    env.engine.get_equity = AsyncMock(return_value=Decimal("0"))
    data = env.client.get("/api/v1/trading/status").json()["data"]
    assert data["growth_mode"]["active"] is None
    assert data["broker_connected"] is False
    assert data["broker"]["state"] == "down"
    assert data["broker"]["down_since"].startswith("2026-10-19T15:00:00")
    assert data["broker"]["hint"] == "Check IBKR Mobile"


def test_pause_and_resume_endpoints(env):
    assert env.client.post("/api/v1/trading/pause", json={"reason": "x"}).json()["data"] == {"paused": True}
    assert env.cache.data["trading:paused"] == "1"
    assert env.client.post("/api/v1/trading/pause").status_code == 200
    assert env.client.post("/api/v1/trading/resume").json()["data"] == {"paused": False}
    assert "trading:paused" not in env.cache.data


def test_flatten_requires_confirm(env):
    assert env.client.post("/api/v1/trading/flatten", json={"confirm": "yes"}).status_code == 422
    assert env.client.post("/api/v1/trading/flatten", json={}).status_code == 422
    assert "trading:paused" not in env.cache.data
    env.engine.order_manager.close_position.assert_not_awaited()


def test_flatten_closes_all_and_leaves_paused(env):
    rows = [trade_row("AAPL"), trade_row("MSFT")]
    env.monkeypatch.setattr(trading.TradeRepo, "get_active_trades", AsyncMock(return_value=[]))
    env.monkeypatch.setattr(trading.TradeRepo, "get_open_trades", AsyncMock(return_value=rows))
    env.engine.order_manager.close_position.side_effect = [
        CloseOutcome.CLOSED, CloseOutcome.PENDING_EXIT
    ]
    resp = env.client.post("/api/v1/trading/flatten", json={"confirm": "FLATTEN"})
    data = resp.json()["data"]
    assert [r["outcome"] for r in data["results"]] == ["CLOSED", "PENDING_EXIT"]
    assert env.cache.data["trading:paused"] == "1"
    assert env.cache.data["trading:entry_halt"] == "flatten"
    calls = env.engine.order_manager.close_position.await_args_list
    assert all(c.args[1] == "MANUAL" for c in calls)


def test_flatten_cancels_working_entry_and_closes_open(env):
    a = trade_row("AAPL", status="OPEN")
    b = trade_row("MSFT", status="SUBMITTED")
    env.monkeypatch.setattr(
        trading.TradeRepo, "get_active_trades", AsyncMock(return_value=[a, b])
    )
    env.monkeypatch.setattr(trading.TradeRepo, "get_open_trades", AsyncMock(return_value=[a]))
    working = OrderResult(
        trade_id=b.id, broker_order_id="B1", status="WORKING", filled_quantity=Decimal("0"),
        avg_fill_price=Decimal("0"), timestamp=NOW,
    )
    rejected = working.model_copy(update={"status": "REJECTED"})
    env.engine.broker.find_order_by_ref.side_effect = [working, rejected]
    resp = env.client.post("/api/v1/trading/flatten", json={"confirm": "FLATTEN"})
    assert resp.status_code == 200
    data = resp.json()["data"]
    assert data["paused"] is True
    outcomes = {r["trade_id"]: r["outcome"] for r in data["results"]}
    assert outcomes[str(b.id)] == "ENTRY_CANCELLED"
    assert outcomes[str(a.id)] == "CLOSED"
    env.engine.broker.cancel_order.assert_awaited_once_with("B1")
    env.engine.order_manager.close_position.assert_awaited_once_with(a.id, "MANUAL")


@pytest.mark.parametrize(
    "outcome,status",
    [
        (CloseOutcome.CLOSED, 200), (CloseOutcome.PENDING_EXIT, 202),
        (CloseOutcome.NOT_OPEN, 409), (CloseOutcome.MARKET_CLOSED, 409),
        (CloseOutcome.FAILED, 502), (CloseOutcome.NOT_LEADER, 503),
    ],
)
def test_manual_close_maps_outcome(env, outcome, status):
    row = trade_row()
    env.monkeypatch.setattr(trades.TradeRepo, "get_by_id", AsyncMock(return_value=row))
    env.engine.order_manager.close_position.return_value = outcome
    resp = env.client.post(f"/api/v1/trades/{row.id}/close")
    assert resp.status_code == status
    env.engine.order_manager.close_position.assert_awaited_with(row.id, "MANUAL")
    if status < 400:
        assert resp.json()["data"]["symbol"] == "AAPL"
    else:
        assert resp.json()["error"]["code"] == outcome.value


def _broker_result(status="FILLED", filled="10", broker_id="1", error=None) -> OrderResult:
    return OrderResult(
        trade_id=uuid.uuid4(), broker_order_id=broker_id, status=status,
        filled_quantity=Decimal(filled), avg_fill_price=Decimal("150"), error_message=error,
        timestamp=datetime.now(UTC),
    )


def _manual(env, **over):
    body = {"symbol": "aapl", "stop_loss_price": "148"}
    body.update(over)
    return env.client.post("/api/v1/trades", json=body)


def test_manual_order_opens_trade_with_default_quantity(env):
    row = trade_row()
    env.monkeypatch.setattr(trades.TradeRepo, "get_by_id", AsyncMock(return_value=row))
    resp = _manual(env)
    assert resp.status_code == 201
    req = env.engine.order_manager.submit_order.await_args.args[0]
    assert req.symbol == "AAPL" and req.strategy_id is None
    assert req.entry_price == Decimal("150") and req.quantity == Decimal("500")


@pytest.mark.parametrize(
    "reason,code",
    [
        ("INVALID_STOP_LOSS: bad", "INVALID_STOP_LOSS"),
        ("RISK_LIMIT_EXCEEDED: too big", "RISK_LIMIT_EXCEEDED"),
        ("SYMBOL_ALREADY_ACTIVE: AAPL already has an active trade", "SYMBOL_ALREADY_ACTIVE"),
    ],
)
def test_manual_order_risk_rejection_is_422(env, reason, code):
    env.engine.order_manager.submit_order.side_effect = RiskRejectionError(reason, MagicMock())
    resp = _manual(env, quantity=1)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == code


def test_manual_order_stop_above_entry_is_422(env):
    resp = _manual(env, stop_loss_price="155")
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "INVALID_STOP_LOSS"
    env.engine.order_manager.submit_order.assert_not_awaited()


def test_manual_order_market_closed_and_no_price_are_409(env):
    env.engine.market_open = lambda: False
    assert _manual(env).status_code == 409
    env.engine.market_open = lambda: True
    env.engine.entry_inputs.quote.side_effect = EntryInputError("QUOTE_STALE", "AAPL 300s old")
    resp = _manual(env)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "QUOTE_STALE"
    env.engine.order_manager.submit_order.assert_not_awaited()


@pytest.mark.parametrize(("payload", "kwargs", "code"), [c[1:] for c in BAD_QUOTES],
                         ids=[c[0] for c in BAD_QUOTES])
def test_manual_order_refuses_every_bad_quote_with_its_code(env, payload, kwargs, code):
    env.engine.entry_inputs = _quote_inputs(payload, **kwargs)
    resp = _manual(env)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == code
    env.engine.order_manager.submit_order.assert_not_awaited()


@pytest.mark.parametrize("net_liq", ["0", "NaN"])
def test_manual_order_without_account_equity_is_409(env, net_liq):
    env.engine.broker.get_account_summary.return_value = SimpleNamespace(
        net_liquidation=Decimal(net_liq)
    )
    resp = _manual(env)
    assert resp.status_code == 409 and resp.json()["error"]["code"] == "ACCOUNT_FACT_MISSING"
    env.engine.order_manager.submit_order.assert_not_awaited()


def test_manual_order_is_sized_from_the_paper_ledger(env):
    env.engine.paper_ledger = SimpleNamespace(
        apply=AsyncMock(return_value=SimpleNamespace(net_liquidation=Decimal("9000")))
    )
    env.monkeypatch.setattr(trades.TradeRepo, "get_by_id", AsyncMock(return_value=trade_row()))
    assert _manual(env).status_code == 201
    request = env.engine.order_manager.submit_order.await_args.args[0]
    assert request.account_balance == Decimal("9000")


def test_manual_order_broker_disconnected_is_409(env):
    env.engine.broker.is_connected = lambda: False
    assert _manual(env).status_code == 409


def test_manual_order_quantity_must_be_positive(env):
    assert _manual(env, quantity=0).status_code == 422


def test_active_trades_route_not_shadowed_by_id(env):
    env.monkeypatch.setattr(
        trades.TradeRepo, "get_active_trades",
        AsyncMock(return_value=[trade_row(status="CLOSING")]),
    )
    data = env.client.get("/api/v1/trades/active").json()["data"]
    assert data[0]["status"] == "CLOSING"


def test_signals_endpoint(env):
    sig = SimpleNamespace(
        id=uuid.uuid4(), strategy_id=uuid.uuid4(), symbol="AAPL", bar_date=date(2026, 10, 16),
        action="BUY", entry_price=Decimal("150"), stop_loss_price=Decimal("148"),
        take_profit_price=None, outcome="SUBMITTED", detail=None, trade_id=None, created_at=NOW,
    )
    lst = AsyncMock(return_value=[sig])
    env.monkeypatch.setattr(signals.SignalRepo, "list", lst)
    data = env.client.get("/api/v1/signals?symbol=aapl&limit=5").json()["data"]
    assert data[0]["outcome"] == "SUBMITTED" and data[0]["bar_date"] == "2026-10-16"
    assert lst.await_args.kwargs["symbol"] == "aapl" and lst.await_args.kwargs["limit"] == 5


def test_bars_endpoint(env):
    bar = SimpleNamespace(
        time=NOW, open=Decimal("1"), high=Decimal("2"), low=Decimal("0.5"),
        close=Decimal("1.5"), volume=1000,
    )
    get_bars = AsyncMock(return_value=[bar])
    env.monkeypatch.setattr(symbols.OHLCVRepo, "get_bars", get_bars)
    data = env.client.get("/api/v1/symbols/aapl/bars?days=30").json()["data"]
    assert data[0]["close"] == "1.5" and data[0]["volume"] == 1000
    assert get_bars.await_args.args[0] == "AAPL"


async def test_entry_halt_roundtrip_and_redis_down_is_halted():
    state = TradingState(FakeCache())
    assert await state.entry_halt() is None
    await state.halt_entries("")
    assert await state.entry_halt() == "manual halt"
    await state.clear_entry_halt()
    assert await state.entry_halt() is None
    assert await TradingState(FakeCache(fail=True)).entry_halt() == "Redis unreachable"


def test_halt_and_unhalt_endpoints(env):
    env.monkeypatch.setattr(trading.TradeRepo, "get_open_trades", AsyncMock(return_value=[]))
    resp = env.client.post("/api/v1/trading/halt", json={"reason": "news"})
    assert resp.json()["data"] == {"entry_halt": "news"}
    assert env.client.get("/api/v1/trading/status").json()["data"]["entry_halt"] == "news"
    assert env.client.post("/api/v1/trading/unhalt").json()["data"] == {"entry_halt": None}
    assert "trading:entry_halt" not in env.cache.data


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("post", "/api/v1/trades", {"symbol": "aapl", "stop_loss_price": "148"}),
        ("post", f"/api/v1/trades/{uuid.uuid4()}/close", None),
        ("post", "/api/v1/trading/flatten", {"confirm": "FLATTEN"}),
    ],
)
def test_a_follower_refuses_broker_changes(env, method, path, body):
    env.engine.is_leader = False
    resp = getattr(env.client, method)(path, json=body)
    assert resp.status_code == 503
    env.engine.order_manager.submit_order.assert_not_awaited()
    env.engine.order_manager.close_position.assert_not_awaited()
    env.engine.broker.cancel_order.assert_not_awaited()


def test_a_follower_can_still_pause_and_halt(env):
    env.monkeypatch.setattr(trading.TradeRepo, "get_open_trades", AsyncMock(return_value=[]))
    env.engine.is_leader = False
    assert env.client.post("/api/v1/trading/pause").status_code == 200
    assert env.client.post("/api/v1/trading/halt").status_code == 200
    assert env.client.get("/api/v1/trading/status").status_code == 200


def test_manual_order_refused_for_lost_lock_is_503(env):
    env.engine.order_manager.submit_order.side_effect = RiskRejectionError(
        "NOT_LEADER: this process does not hold the engine lock", None
    )
    resp = _manual(env)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == "NOT_LEADER"


@pytest.mark.parametrize("code", ["AUDIT_WRITE_FAILED", "JOURNAL_WRITE_FAILED"])
def test_manual_order_refused_for_failed_mandatory_record_is_503(env, code):
    env.engine.order_manager.submit_order.side_effect = RiskRejectionError(f"{code}: disk", None)
    resp = _manual(env)
    assert resp.status_code == 503
    assert resp.json()["error"]["code"] == code


@pytest.mark.parametrize(
    ("result", "status_code", "outcome"),
    [
        (_broker_result("FILLED"), 201, "FILLED"),
        (_broker_result("PARTIAL", "4"), 201, "PARTIAL"),
        (_broker_result("WORKING", "0"), 202, "WORKING"),
        (_broker_result("ERROR", "0"), 202, "UNKNOWN"),
    ],
)
def test_manual_order_reports_the_broker_outcome(env, result, status_code, outcome):
    env.monkeypatch.setattr(trades.TradeRepo, "get_by_id", AsyncMock(return_value=trade_row()))
    env.engine.order_manager.submit_order.return_value = (None, result)
    resp = _manual(env)
    assert resp.status_code == status_code
    assert resp.json()["data"]["broker_outcome"] == outcome


def test_manual_order_rejected_by_the_broker_is_422(env):
    env.engine.order_manager.submit_order.return_value = (
        None, _broker_result("REJECTED", "0", error="no trading permissions")
    )
    resp = _manual(env)
    assert resp.status_code == 422
    assert resp.json()["error"]["code"] == "ORDER_REJECTED"
    assert "no trading permissions" in resp.json()["error"]["message"]


def test_manual_order_with_unknown_state_is_202(env):
    env.monkeypatch.setattr(trades.TradeRepo, "get_by_id", AsyncMock(return_value=trade_row()))
    env.engine.order_manager.submit_order.side_effect = EntryStateUnknownError("gateway gone")
    resp = _manual(env)
    assert resp.status_code == 202
    assert resp.json()["data"]["broker_outcome"] == "UNKNOWN"
