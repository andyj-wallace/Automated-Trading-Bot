"""
RiskMonitor — tracks aggregate open exposure, emits log alerts, and publishes
risk_alert events to the Redis `risk_updates` pub/sub channel (Layer 14.1).

Alert thresholds (relative to max_aggregate_risk_pct):
  WARNING  → aggregate exposure ≥ 75% of max  (default: 3.75%)
  CRITICAL → aggregate exposure ≥ 90% of max  (default: 4.50%)

Alerts are edge-triggered: a WARNING/CRITICAL event is only logged at that
severity and published to Redis when the alert level *changes* (e.g.
NONE → WARNING, WARNING → CRITICAL, CRITICAL → WARNING), or when the same
elevated level has persisted for at least `renotify_interval_seconds`
(default 15 minutes). This avoids re-paging on every poll cycle while a
known, unchanged elevated-risk condition persists. Every check is still
logged at INFO level regardless, so the full history remains in system.log.

When a WARNING or CRITICAL alert fires, a JSON event is published to the
`risk_updates` Redis channel so the WebSocket endpoint can push it to the
dashboard in real time:

    {
        "event": "risk_alert",
        "payload": {
            "alert_level": "WARNING",
            "aggregate_risk_pct": "0.0375",
            "aggregate_risk_amount": "3750.00",
            "open_trade_count": 3,
            "account_balance": "100000",
            "warning_threshold_pct": "0.0375",
            "critical_threshold_pct": "0.045"
        },
        "timestamp": "2026-04-01T12:00:00+00:00"
    }

Depends on: TradeRepo (Layer 3.7), RedisCache (Layer 5.1, optional).
"""

from __future__ import annotations

import asyncio
import json
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal

from sqlalchemy.ext.asyncio import AsyncSession

from app.core.risk.exposure import reserved_risk
from app.db.repositories.trade_repo import TradeRepo
from app.monitoring.logger import risk_logger

_RISK_UPDATES_CHANNEL = "risk_updates"

# Hard ceiling: aggregate portfolio risk must never exceed 10% of account balance.
# This constant is shared with RiskManager (which has its own copy) and enforced
# here so RiskMonitorConfig cannot be configured beyond this value.
MAX_PORTFOLIO_RISK_HARD_LIMIT = Decimal("0.10")

# Default maximum aggregate risk: 5% = up to 5 concurrent trades × 1% each.
DEFAULT_MAX_AGGREGATE_RISK_PCT = Decimal("0.05")

# Alert thresholds as fractions of the configured maximum.
_WARNING_FRACTION = Decimal("0.75")
_CRITICAL_FRACTION = Decimal("0.90")

# Default polling interval when running as a background loop.
DEFAULT_POLL_INTERVAL_SECONDS = 30

# How long an unchanged WARNING/CRITICAL level must persist before we
# re-notify at that same severity (avoids paging every poll cycle).
DEFAULT_RENOTIFY_INTERVAL_SECONDS = 900


@dataclass
class RiskMonitorConfig:
    """Configurable thresholds for RiskMonitor."""

    max_aggregate_risk_pct: Decimal = field(default=DEFAULT_MAX_AGGREGATE_RISK_PCT)
    warning_fraction: Decimal = field(default=_WARNING_FRACTION)
    critical_fraction: Decimal = field(default=_CRITICAL_FRACTION)
    poll_interval_seconds: int = field(default=DEFAULT_POLL_INTERVAL_SECONDS)
    renotify_interval_seconds: int = field(default=DEFAULT_RENOTIFY_INTERVAL_SECONDS)

    def __post_init__(self) -> None:
        if self.max_aggregate_risk_pct > MAX_PORTFOLIO_RISK_HARD_LIMIT:
            raise ValueError(
                f"max_aggregate_risk_pct {self.max_aggregate_risk_pct} exceeds "
                f"hard limit {MAX_PORTFOLIO_RISK_HARD_LIMIT}. "
                "The portfolio risk ceiling is non-negotiable."
            )

    @property
    def warning_threshold(self) -> Decimal:
        return self.max_aggregate_risk_pct * self.warning_fraction

    @property
    def critical_threshold(self) -> Decimal:
        return self.max_aggregate_risk_pct * self.critical_fraction


@dataclass
class ExposureStatus:
    """Result of a single exposure check."""

    aggregate_risk_amount: Decimal
    aggregate_risk_pct: Decimal
    open_trade_count: int
    account_balance: Decimal
    alert_level: str  # "NONE", "WARNING", "CRITICAL"


class RiskMonitor:
    """
    Monitors aggregate open-trade exposure and emits threshold alerts.

    Usage (one-off check):
        monitor = RiskMonitor()
        status = await monitor.check_exposure(session, account_balance=Decimal("100000"))

    Usage (background loop — publishes Redis alerts):
        monitor = RiskMonitor(cache=redis_cache)
        await monitor.run_loop(session_factory, get_account_balance)
    """

    def __init__(
        self,
        config: RiskMonitorConfig | None = None,
        cache=None,  # RedisCache | None — optional, avoids circular import
    ) -> None:
        self._config = config or RiskMonitorConfig()
        self._cache = cache
        self._running = False
        self._last_alert_level: str = "NONE"
        self._last_notified_at: datetime | None = None

    # ------------------------------------------------------------------
    # Single exposure check
    # ------------------------------------------------------------------

    async def check_exposure(
        self,
        session: AsyncSession,
        account_balance: Decimal,
    ) -> ExposureStatus:
        """
        Compute aggregate open exposure and emit alerts if thresholds are crossed.

        Args:
            session:         Active DB session (read-only access to trades table).
            account_balance: Current account equity from the broker.

        Returns:
            ExposureStatus with current aggregate risk and the alert level fired.
        """
        repo = TradeRepo(session)
        open_trades = await repo.get_active_trades()

        aggregate_risk = sum(
            (reserved_risk(t) for t in open_trades), Decimal("0")
        )
        aggregate_pct = (
            aggregate_risk / account_balance if account_balance > 0 else Decimal("0")
        )
        alert_level = self._evaluate_alert(aggregate_pct)

        status = ExposureStatus(
            aggregate_risk_amount=aggregate_risk,
            aggregate_risk_pct=aggregate_pct,
            open_trade_count=len(open_trades),
            account_balance=account_balance,
            alert_level=alert_level,
        )

        should_notify = self._should_notify(alert_level)
        self._log_status(status, should_notify=should_notify)
        if should_notify:
            await self._publish_alert(status)

        self._last_alert_level = alert_level
        if should_notify:
            self._last_notified_at = datetime.now(UTC)

        return status

    def _should_notify(self, alert_level: str) -> bool:
        """
        Edge-triggered notification: notify on a level change, or once the
        same elevated level has persisted past the re-notify cooldown.
        """
        if alert_level == "NONE":
            return alert_level != self._last_alert_level
        if alert_level != self._last_alert_level:
            return True
        if self._last_notified_at is None:
            return True
        elapsed = datetime.now(UTC) - self._last_notified_at
        return elapsed >= timedelta(seconds=self._config.renotify_interval_seconds)

    # ------------------------------------------------------------------
    # Background polling loop
    # ------------------------------------------------------------------

    async def run_loop(
        self,
        session_factory,
        get_account_balance,
    ) -> None:
        """
        Run check_exposure() on a recurring interval until stop() is called.

        Args:
            session_factory:     Callable that returns an async context-manager
                                 yielding an AsyncSession (e.g. AsyncSessionFactory).
            get_account_balance: Async callable → Decimal; fetches current balance
                                 from the broker (e.g. broker.get_account_summary()).
        """
        self._running = True
        while self._running:
            try:
                balance = await get_account_balance()
                async with session_factory() as session:
                    await self.check_exposure(session, balance)
            except Exception as exc:
                risk_logger.error(
                    "RiskMonitor loop error",
                    extra={"error": str(exc)},
                )
            await asyncio.sleep(self._config.poll_interval_seconds)

    def stop(self) -> None:
        """Signal the background loop to exit after the current sleep."""
        self._running = False

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    async def _publish_alert(self, status: ExposureStatus) -> None:
        """
        Publish a risk_alert event to Redis `risk_updates` channel.

        Only publishes for WARNING and CRITICAL levels. NONE is silent.
        Silently skips if no cache is configured or if publish fails.
        """
        if self._cache is None or status.alert_level == "NONE":
            return
        try:
            event = {
                "event": "risk_alert",
                "payload": {
                    "alert_level": status.alert_level,
                    "aggregate_risk_pct": str(status.aggregate_risk_pct),
                    "aggregate_risk_amount": str(status.aggregate_risk_amount),
                    "open_trade_count": status.open_trade_count,
                    "account_balance": str(status.account_balance),
                    "warning_threshold_pct": str(self._config.warning_threshold),
                    "critical_threshold_pct": str(self._config.critical_threshold),
                },
                "timestamp": datetime.now(UTC).isoformat(),
            }
            await self._cache.publish(_RISK_UPDATES_CHANNEL, json.dumps(event))
        except Exception as exc:
            risk_logger.warning(
                "RiskMonitor: failed to publish alert to Redis",
                extra={"error": str(exc)},
            )

    def _evaluate_alert(self, aggregate_pct: Decimal) -> str:
        if aggregate_pct >= self._config.critical_threshold:
            return "CRITICAL"
        if aggregate_pct >= self._config.warning_threshold:
            return "WARNING"
        return "NONE"

    def _log_status(self, status: ExposureStatus, *, should_notify: bool) -> None:
        """
        Log the exposure check. Every check is recorded at INFO level so the
        full history is always in system.log; WARNING/CRITICAL severity is
        only used when `should_notify` is True (level changed, or the same
        elevated level has persisted past the re-notify cooldown) so an
        unchanged elevated reading doesn't re-page on every poll cycle.
        """
        extra = {
            "aggregate_risk_amount": str(status.aggregate_risk_amount),
            "aggregate_risk_pct": f"{status.aggregate_risk_pct:.4%}",
            "open_trade_count": status.open_trade_count,
            "account_balance": str(status.account_balance),
            "warning_threshold": f"{self._config.warning_threshold:.4%}",
            "critical_threshold": f"{self._config.critical_threshold:.4%}",
            "repeat": not should_notify,
        }

        if status.alert_level == "CRITICAL" and should_notify:
            risk_logger.critical(
                "RISK MONITOR: aggregate exposure at CRITICAL level",
                extra=extra,
            )
        elif status.alert_level == "WARNING" and should_notify:
            risk_logger.warning(
                "RISK MONITOR: aggregate exposure at WARNING level",
                extra=extra,
            )
        else:
            risk_logger.info(
                "RISK MONITOR: exposure check",
                extra=extra,
            )
