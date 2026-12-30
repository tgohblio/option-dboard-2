"""Pluggable options-chain data providers (architecture spec §3–§11).

The package is framework-free: no ``flet``, no ``app_state``, and no module-level
``yfinance``/``pandas`` import — the app must start (and the UI track be testable)
without the Yahoo dependency installed (§3.1 layer rules).

Public surface (§18.1, frozen): normalized records/chains, the provider ABC,
the registry, the selection config, the async :class:`ChainService` façade and
the two providers (``ib``, ``yahoo``).  Exports grow with each implementation
step; this module never re-exports anything outside the frozen list.
"""

from __future__ import annotations

from .base import OptionsDataProvider
from .config import (
    DEFAULT_PROVIDER_ID,
    ENV_ACTIVE_PROVIDER,
    PROVIDER_CONFIG_PATH,
    ProviderConfig,
    load_provider_config,
    provider_config_path,
    save_active_provider,
)
from .errors import (
    CODE_EMPTY_CHAIN,
    CODE_FORBIDDEN,
    CODE_INVALID_TICKER,
    CODE_NETWORK,
    CODE_NO_OPTIONS,
    CODE_NOT_AUTHENTICATED,
    CODE_PROTOCOL,
    CODE_RATE_LIMITED,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_PROVIDER,
    CODE_UNKNOWN_TICKER,
    CODE_UNAVAILABLE,
    CODE_UNSUPPORTED,
    USER_MESSAGES,
    OptionsProviderError,
)
from .ib_provider import IbOptionsProvider
from .models import (
    CHAIN_FLAGS,
    QUOTE_STATES,
    RECORD_FLAGS,
    STALE_TRADE_DAYS,
    OptionQuoteRecord,
    OptionsChain,
    ProviderInfo,
    coerce_expiry,
    normalize_ticker,
)
from .registry import (
    ProviderRegistry,
    ProviderSpec,
    build_default_registry,
)
from .service import ChainService
from .yahoo_provider import YahooFinanceProvider

__all__ = [
    # models
    "OptionQuoteRecord",
    "OptionsChain",
    "ProviderInfo",
    "QUOTE_STATES",
    "RECORD_FLAGS",
    "CHAIN_FLAGS",
    "STALE_TRADE_DAYS",
    "normalize_ticker",
    "coerce_expiry",
    # interface + registry
    "OptionsDataProvider",
    "ProviderSpec",
    "ProviderRegistry",
    "build_default_registry",
    # selection config
    "ProviderConfig",
    "load_provider_config",
    "save_active_provider",
    "provider_config_path",
    "PROVIDER_CONFIG_PATH",
    "ENV_ACTIVE_PROVIDER",
    "DEFAULT_PROVIDER_ID",
    # async façade
    "ChainService",
    # providers
    "IbOptionsProvider",
    "YahooFinanceProvider",
    # errors
    "OptionsProviderError",
    "USER_MESSAGES",
    "CODE_INVALID_TICKER",
    "CODE_UNKNOWN_TICKER",
    "CODE_NO_OPTIONS",
    "CODE_UNKNOWN_EXPIRY",
    "CODE_EMPTY_CHAIN",
    "CODE_RATE_LIMITED",
    "CODE_NETWORK",
    "CODE_NOT_AUTHENTICATED",
    "CODE_FORBIDDEN",
    "CODE_PROTOCOL",
    "CODE_UNAVAILABLE",
    "CODE_UNSUPPORTED",
    "CODE_UNKNOWN_PROVIDER",
]