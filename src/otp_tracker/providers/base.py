"""The frozen provider interface (§5).

Providers are **synchronous and blocking** — :class:`~otp_tracker.providers.service.ChainService`
owns the async boundary and pushes every call into a worker thread.  Instances are
shared and may be called concurrently; all mutable provider state must be guarded
by a ``threading.Lock`` (§5.1).
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from datetime import date
from typing import ClassVar

from .models import OptionsChain, ProviderInfo

__all__ = ["OptionsDataProvider"]


class OptionsDataProvider(ABC):
    """Blocking, synchronous options-chain source. Called from worker threads."""

    provider_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    description: ClassVar[str] = ""

    # ---- metadata / availability -------------------------------------------------
    def is_available(self) -> tuple[bool, str | None]:
        """(available, human reason when unavailable). Must not do network I/O."""
        return True, None

    def info(self) -> ProviderInfo:
        available, reason = self.is_available()
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            description=self.description,
            available=bool(available),
            unavailable_reason=reason,
        )

    # ---- data --------------------------------------------------------------------
    @abstractmethod
    def list_expirations(self, ticker: str) -> tuple[date, ...]:
        """Listed expiries for ``ticker``, ascending, de-duplicated. Never empty:
        raises OptionsProviderError (UNKNOWN_TICKER / NO_OPTIONS / INVALID_TICKER / …)."""

    @abstractmethod
    def get_chain(self, ticker: str, expiry: date) -> OptionsChain:
        """Full normalized chain for one expiry. Never empty (CODE_EMPTY_CHAIN)."""

    # ---- lifecycle ---------------------------------------------------------------
    def clear_cache(self) -> None:
        """Drop any in-memory cache. Default: nothing to drop."""

    def close(self) -> None:
        """Release resources. Default: no-op."""