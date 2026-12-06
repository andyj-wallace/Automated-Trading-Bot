"""TradingState: the automation pause and the account-wide entry halt, stored in Redis."""

from __future__ import annotations

from app.monitoring.logger import system_logger

PAUSED_KEY = "trading:paused"
HALT_KEY = "trading:entry_halt"
UNREACHABLE = "Redis unreachable"


class TradingState:
    """Pause blocks automation only. The halt blocks every new entry, manual too. Exits never."""

    def __init__(self, cache) -> None:
        self._cache = cache

    async def is_paused(self) -> bool:
        """True when paused, or when Redis is unreachable (fail safe for entries)."""
        try:
            return (await self._cache.get(PAUSED_KEY)) == "1"
        except Exception as exc:
            system_logger.warning(
                "TradingState: Redis unreachable, treating as paused", extra={"error": str(exc)}
            )
            return True

    async def pause(self, reason: str = "") -> None:
        await self._cache.set(PAUSED_KEY, "1")
        system_logger.warning("Automated trading paused", extra={"reason": reason})

    async def resume(self) -> None:
        await self._cache.delete(PAUSED_KEY)
        system_logger.warning("Automated trading resumed")

    async def entry_halt(self) -> str | None:
        """The halt reason while all new entries are halted, else None; halted if Redis is down."""
        try:
            return await self._cache.get(HALT_KEY) or None
        except Exception as exc:
            system_logger.warning(
                "TradingState: Redis unreachable, treating entries as halted",
                extra={"error": str(exc)},
            )
            return UNREACHABLE

    async def halt_entries(self, reason: str = "") -> None:
        await self._cache.set(HALT_KEY, reason or "manual halt")
        system_logger.warning("All new entries halted", extra={"reason": reason})

    async def clear_entry_halt(self) -> None:
        await self._cache.delete(HALT_KEY)
        system_logger.warning("Entry halt cleared")
