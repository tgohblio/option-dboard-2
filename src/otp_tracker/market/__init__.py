"""Live IBKR market data: config, REST adapter, fixture adapter and refresh loop.

The package is framework-free (no ``flet``, no ``app_state``): the domain and the
refresh service must run headless in tests.  ``main.py`` owns the sink that
bridges this package to :class:`otp_tracker.app_state.AppState`.
"""

from __future__ import annotations

from typing import Any

from .config import IbConfig, load_config
from .errors import IbConfigError, IbError
from .fixtures import FixtureAdapter, NullAdapter
from .ib_adapter import IbRestAdapter
from .port import (
    AuthStatus,
    ConnectionState,
    ConnectionStatus,
    ContractRef,
    MarketDataPort,
    MarketSink,
    QuoteTarget,
    RawPosition,
    RawQuote,
    RefreshResult,
)
from .service import DEFAULT_FIELDS, LiveDataService

__all__ = [
    "IbConfig",
    "load_config",
    "IbConfigError",
    "IbError",
    "IbRestAdapter",
    "FixtureAdapter",
    "NullAdapter",
    "LiveDataService",
    "DEFAULT_FIELDS",
    "ConnectionState",
    "ConnectionStatus",
    "ContractRef",
    "MarketDataPort",
    "MarketSink",
    "QuoteTarget",
    "RawPosition",
    "RawQuote",
    "RefreshResult",
    "AuthStatus",
    "build_adapter",
]


def build_adapter(config: IbConfig, **kwargs: Any) -> MarketDataPort:
    """Construct the adapter for ``config.mode`` (``ib``/``fixture``/``off``)."""
    mode = (config.mode or "off").lower()
    if mode == "fixture":
        return FixtureAdapter(config, **kwargs)
    if mode == "off":
        return NullAdapter(config)
    return IbRestAdapter(config, **kwargs)
