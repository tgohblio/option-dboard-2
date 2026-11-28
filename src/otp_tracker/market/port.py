"""Ports and value objects shared by the live-data service and its adapters.

Deliberately framework-free: no ``flet`` and no ``app_state`` import, so the
whole market package runs headless in tests.  All adapter methods are
synchronous/blocking; :class:`~otp_tracker.market.service.LiveDataService` wraps
them in ``asyncio.to_thread``.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum
from typing import Any, Mapping, Protocol, Sequence, runtime_checkable

__all__ = [
    "ConnectionState",
    "ConnectionStatus",
    "QuoteTarget",
    "RawQuote",
    "ContractRef",
    "RawPosition",
    "AuthStatus",
    "RefreshResult",
    "MarketSink",
    "MarketDataPort",
]


class ConnectionState(str, Enum):
    """Coarse live-data state mirrored into ``AppState.market_status``."""

    DISABLED = "DISABLED"
    CONNECTING = "CONNECTING"
    AUTH_REQUIRED = "AUTH_REQUIRED"
    LIVE = "LIVE"
    DEGRADED = "DEGRADED"
    RATE_LIMITED = "RATE_LIMITED"
    OFFLINE = "OFFLINE"


@dataclass(frozen=True)
class ConnectionStatus:
    """Everything the banner, toolbar badge and IB dialog need to render."""

    state: ConnectionState = ConnectionState.CONNECTING
    code: str | None = None
    message: str = ""
    detail: str | None = None
    retry_in: float | None = None
    fetched: int = 0
    failed: int = 0
    unresolved: int = 0
    stale: int = 0
    updated_at: str | None = None
    last_success_at: str | None = None

    @property
    def is_live(self) -> bool:
        return self.state is ConnectionState.LIVE

    @property
    def needs_login(self) -> bool:
        return self.state is ConnectionState.AUTH_REQUIRED

    @property
    def is_failure(self) -> bool:
        return self.state in {
            ConnectionState.AUTH_REQUIRED,
            ConnectionState.RATE_LIMITED,
            ConnectionState.OFFLINE,
            ConnectionState.DEGRADED,
        }


@dataclass(frozen=True)
class QuoteTarget:
    """One persisted leg that needs a quote."""

    leg_id: str
    osi: str
    conid: int | None = None
    kind: str = "option"
    multiplier: int = 100
    underlying_conid: int | None = None
    #: True when the persisted cache already has a mark for this leg; the
    #: service then keeps the cached value instead of emitting UNRESOLVED.
    has_mark: bool = False
    #: Last persisted quote state (``LIVE``/``CACHED``/…), for diagnostics.
    cached_state: str | None = None


@dataclass(frozen=True)
class RawQuote:
    """One entry of an IBKR snapshot response, still in wire form."""

    conid: int
    fields: Mapping[str, Any] = field(default_factory=dict)

    def get(self, key: str | int, default: Any = None) -> Any:
        return self.fields.get(str(key), default)

    @property
    def updated_ms(self) -> int | None:
        """``_updated`` epoch-milliseconds, when IB supplied it."""
        raw = self.fields.get("_updated")
        if raw is None or raw == "":
            return None
        try:
            return int(float(raw))
        except (TypeError, ValueError):
            return None


@dataclass(frozen=True)
class ContractRef:
    """A resolved IBKR contract (option or underlying)."""

    osi: str
    conid: int
    multiplier: int = 100
    underlying_conid: int | None = None
    root: str = ""
    exchange: str = "SMART"
    resolved_at: datetime | None = None
    source: str = "ib"


@dataclass(frozen=True)
class RawPosition:
    """One row of ``/portfolio/{accountId}/positions/{page}``.

    ``position`` is **shares** (IBKR convention): ``-100`` is one short
    contract at multiplier 100, never "one contract".
    """

    conid: int
    symbol: str
    position: float
    avg_price: float | None = None
    mark_price: float | None = None
    sec_type: str = "OPT"
    currency: str = "USD"


@dataclass(frozen=True)
class AuthStatus:
    """Result of ``/iserver/auth/status`` or ``/iserver/auth/ssodh/init``."""

    authenticated: bool = False
    connected: bool = False
    established: bool | None = None
    competing: bool = False
    message: str | None = None

    @property
    def ready(self) -> bool:
        """True when quotes can be requested without another login/init call."""
        return self.authenticated and self.connected and self.established is not False


@dataclass(frozen=True)
class RefreshResult:
    """Outcome of one refresh iteration (also used by the "Refresh now" button)."""

    fetched: int = 0
    resolved: int = 0
    failed: int = 0
    duration_ms: int = 0
    skipped: bool = False


@runtime_checkable
class MarketSink(Protocol):
    """What the service needs from the UI layer (implemented in ``main.py``)."""

    def quote_targets(self) -> Sequence[QuoteTarget]: ...

    def on_market_update(self, updates: Mapping[str, Any]) -> None: ...

    def on_market_status(self, status: ConnectionStatus) -> None: ...


@runtime_checkable
class MarketDataPort(Protocol):
    """Blocking adapter contract; implemented by IB REST, fixtures and null."""

    def auth_status(self) -> AuthStatus: ...

    def init_brokerage_session(self) -> AuthStatus: ...

    def keepalive(self) -> None: ...

    def accounts(self) -> list[str]: ...

    def resolve_option(self, osi: str) -> ContractRef: ...

    def resolve_underlying(self, ticker: str) -> ContractRef: ...

    def snapshots(
        self, conids: Sequence[int], fields: Sequence[str]
    ) -> Mapping[int, RawQuote]: ...

    def positions(self, account_id: str) -> list[RawPosition]: ...
