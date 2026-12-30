"""Provider registry and the default factory wiring (§7).

Keyed by a stable lowercase id (``"ib"``, ``"yahoo"``); instances are lazy
singletons guarded by a lock, enumeration never raises, and there is **no
module-level global registry** — ``main.py`` builds one and owns it, tests
build their own (§7.1).  Construction performs no network I/O and imports
``yfinance`` only inside the yahoo client on first use.
"""

from __future__ import annotations

import re
import threading
import time
from contextlib import suppress
from dataclasses import dataclass
from typing import Any, Callable

from .base import OptionsDataProvider
from .errors import CODE_UNAVAILABLE, CODE_UNKNOWN_PROVIDER, OptionsProviderError
from .models import ProviderInfo

__all__ = ["ProviderSpec", "ProviderRegistry", "build_default_registry"]

_ID_RE = re.compile(r"^[a-z0-9_]+$")

#: Frozen display strings (§7) — the dropdown shows ``display_name``, never the id.
IB_DISPLAY_NAME = "Interactive Brokers"
IB_DESCRIPTION = (
    "Live option chains through the IBKR Client Portal Gateway "
    "(needs a logged-in session)."
)
YAHOO_DISPLAY_NAME = "Yahoo Finance"
YAHOO_DESCRIPTION = (
    "Delayed option chains from Yahoo Finance via yfinance (no login required)."
)

_REASON_LIMIT = 120


@dataclass(frozen=True)
class ProviderSpec:
    id: str                              # stable id: lowercase [a-z0-9_]+
    display_name: str
    description: str = ""
    factory: Callable[[], OptionsDataProvider] | None = None


class ProviderRegistry:
    """Id -> provider. Lazy singletons; enumeration never raises."""

    def __init__(self) -> None:
        self._specs: dict[str, ProviderSpec] = {}
        self._instances: dict[str, OptionsDataProvider] = {}
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ registration
    def register(self, spec: ProviderSpec, *, replace: bool = False) -> None:
        """Register ``spec``. Duplicate id without ``replace=True`` -> ValueError."""
        if not _ID_RE.match(spec.id or ""):
            raise ValueError(
                f"provider id {spec.id!r} must be lowercase [a-z0-9_]+"
            )
        with self._lock:
            if spec.id in self._specs and not replace:
                raise ValueError(f"options provider {spec.id!r} is already registered")
            self._specs[spec.id] = spec
            if replace:
                self._instances.pop(spec.id, None)

    def ids(self) -> tuple[str, ...]:
        """Registered ids in registration order."""
        return tuple(self._specs)

    def has(self, provider_id: str) -> bool:
        return provider_id in self._specs

    # -------------------------------------------------------------------- instantiation
    def get(self, provider_id: str) -> OptionsDataProvider:
        """Cached instance; built lazily on first call (the factory runs at most
        once per id, even when threads race). Unknown id -> CODE_UNKNOWN_PROVIDER."""
        with self._lock:
            spec = self._specs.get(provider_id)
            if spec is None:
                raise OptionsProviderError(
                    f"Unknown options data provider {provider_id!r}",
                    code=CODE_UNKNOWN_PROVIDER,
                    provider_id=provider_id,
                )
            instance = self._instances.get(provider_id)
            if instance is None:
                instance = self._buildLocked(spec)
                self._instances[provider_id] = instance
            return instance

    def create(self, provider_id: str) -> OptionsDataProvider:
        """Fresh instance from the factory (not cached). Unknown id -> CODE_UNKNOWN_PROVIDER."""
        with self._lock:
            spec = self._specs.get(provider_id)
            if spec is None:
                raise OptionsProviderError(
                    f"Unknown options data provider {provider_id!r}",
                    code=CODE_UNKNOWN_PROVIDER,
                    provider_id=provider_id,
                )
            return self._buildLocked(spec)

    def _buildLocked(self, spec: ProviderSpec) -> OptionsDataProvider:
        if spec.factory is None:
            raise OptionsProviderError(
                f"Options provider {spec.id!r} has no factory",
                code=CODE_UNAVAILABLE,
                provider_id=spec.id,
            )
        return spec.factory()

    # -------------------------------------------------------------------- enumeration
    def list_providers(self) -> tuple[ProviderInfo, ...]:
        """One ProviderInfo per registered spec, in registration order. NEVER raises:
        a factory that raises yields available=False + unavailable_reason.

        Identity metadata (id/display_name/description) always comes from the
        frozen :class:`ProviderSpec`; the live instance only contributes its
        availability verdict (§5.2)."""
        infos: list[ProviderInfo] = []
        for spec in list(self._specs.values()):
            try:
                if spec.factory is None:
                    infos.append(
                        ProviderInfo(
                            id=spec.id,
                            display_name=spec.display_name,
                            description=spec.description,
                        )
                    )
                    continue
                provider = spec.factory()
                live = provider.info()
                infos.append(
                    ProviderInfo(
                        id=spec.id,
                        display_name=spec.display_name,
                        description=spec.description,
                        available=bool(live.available),
                        unavailable_reason=live.unavailable_reason,
                    )
                )
            except OptionsProviderError as exc:
                infos.append(
                    ProviderInfo(
                        id=spec.id,
                        display_name=spec.display_name,
                        description=spec.description,
                        available=False,
                        unavailable_reason=(exc.message or exc.code)[:_REASON_LIMIT],
                    )
                )
            except Exception as exc:  # noqa: BLE001 - enumeration must never raise
                reason = f"{type(exc).__name__}: {exc}"
                infos.append(
                    ProviderInfo(
                        id=spec.id,
                        display_name=spec.display_name,
                        description=spec.description,
                        available=False,
                        unavailable_reason=reason[:_REASON_LIMIT],
                    )
                )
        return tuple(infos)

    def clear(self) -> None:
        """Drop cached instances (tests / provider switch). Specs stay registered."""
        with self._lock:
            instances = list(self._instances.values())
            self._instances.clear()
        for instance in instances:
            with suppress(Exception):
                instance.close()


# --------------------------------------------------------------------------
# Default wiring (§7): registers "ib" then "yahoo" — the order is frozen
# (dropdown order and the "ib"-first fallback).  Factories import their
# provider modules lazily so importing this module stays cheap and offline.
# --------------------------------------------------------------------------
def build_default_registry(
    *,
    ib_config: Any | None = None,          # market.config.IbConfig
    ib_adapter: Any | None = None,         # market.port.MarketDataPort (IbRestAdapter or Null/Fixture)
    provider_config: Any | None = None,    # providers.config.ProviderConfig
    yahoo_client: Any | None = None,       # test seam: providers.yahoo_provider.YahooClient
    clock: Any = time.monotonic,
) -> ProviderRegistry:
    registry = ProviderRegistry()

    def _ib_factory() -> OptionsDataProvider:
        from .ib_provider import IbOptionsProvider

        adapter = ib_adapter
        config = ib_config
        if adapter is None:
            from ..market.errors import IbError
            from ..market.config import load_config as load_ib_config

            if config is None:
                try:
                    config = load_ib_config()
                except IbError as exc:
                    raise OptionsProviderError(
                        f"IB configuration unusable: {exc.code}",
                        code=CODE_UNAVAILABLE,
                        provider_id="ib",
                    ) from exc
            from ..market import build_adapter

            try:
                adapter = build_adapter(config)
            except (IbError, OSError) as exc:
                raise OptionsProviderError(
                    f"Could not build the IB adapter ({type(exc).__name__})",
                    code=CODE_UNAVAILABLE,
                    provider_id="ib",
                ) from exc
        return IbOptionsProvider(
            adapter, config=config, provider_config=provider_config, clock=clock
        )

    def _yahoo_factory() -> OptionsDataProvider:
        from .config import load_provider_config
        from .yahoo_provider import YahooFinanceProvider

        config = provider_config if provider_config is not None else load_provider_config()
        return YahooFinanceProvider(client=yahoo_client, config=config, clock=clock)

    registry.register(
        ProviderSpec(
            id="ib",
            display_name=IB_DISPLAY_NAME,
            description=IB_DESCRIPTION,
            factory=_ib_factory,
        )
    )
    registry.register(
        ProviderSpec(
            id="yahoo",
            display_name=YAHOO_DISPLAY_NAME,
            description=YAHOO_DESCRIPTION,
            factory=_yahoo_factory,
        )
    )
    return registry