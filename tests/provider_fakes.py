"""Test doubles for the providers track (§13.3).

``FakeProvider`` is a fully in-memory :class:`OptionsDataProvider`: canned
expirations/chains, scripted errors, call recording (including the worker
thread identity, so ChainService's ``to_thread`` contract is testable).  UI
widget tests define their own local ``StubProviderService`` per §13.3 and must
not import the real :class:`ChainService`.
"""

from __future__ import annotations

import threading
import time
from datetime import date
from typing import Any

from otp_tracker.providers.base import OptionsDataProvider
from otp_tracker.providers.errors import CODE_EMPTY_CHAIN, CODE_NO_OPTIONS, OptionsProviderError
from otp_tracker.providers.models import OptionQuoteRecord, OptionsChain


def make_record(contract_symbol: str = "TEST220715C00100000", **overrides) -> OptionQuoteRecord:
    """A quoted record good enough for render/UI tests."""
    base: dict[str, Any] = dict(
        contract_symbol=contract_symbol,
        underlying="TEST",
        expiry=date(2022, 7, 15),
        right="CALL",
        strike=100.0,
        bid=1.90,
        ask=2.10,
        last=2.00,
        mark=2.00,
        volume=10,
        open_interest=1_000,
        iv=41.7,
        in_the_money=False,
        multiplier=100,
        currency="USD",
        quote_state="DELAYED",
        source="fake",
    )
    base.update(overrides)
    return OptionQuoteRecord(**base)


def make_chain(
    underlying: str = "TEST",
    expiry: date = date(2022, 7, 15),
    *,
    n_calls: int = 2,
    n_puts: int = 2,
    source: str = "fake",
) -> OptionsChain:
    calls = tuple(
        make_record(f"{underlying}220715C{strike:08d}", strike=float(strike))
        for strike in range(95, 95 + n_calls)
    )
    puts = tuple(
        make_record(
            f"{underlying}220715P{strike:08d}",
            right="PUT",
            strike=float(strike),
        )
        for strike in range(95, 95 + n_puts)
    )
    return OptionsChain(
        underlying=underlying,
        expiry=expiry,
        calls=calls,
        puts=puts,
        underlying_price=100.0,
        as_of=None,
        source=source,
    )


class FakeProvider(OptionsDataProvider):
    """In-memory provider double; records every call and its thread."""

    provider_id = "fake"
    display_name = "Fake Provider"
    description = "In-memory test double for provider/chain-service tests."

    def __init__(
        self,
        expirations: tuple[date, ...] | list[date] = (),
        chains: dict[tuple[str, date], OptionsChain] | None = None,
        errors: dict[tuple, BaseException] | None = None,
        *,
        available: bool = True,
        unavailable_reason: str | None = None,
    ) -> None:
        self._expirations = tuple(expirations)
        self._chains: dict[tuple[str, date], OptionsChain] = dict(chains or {})
        #: keys: ("exp", ticker) / ("chain", ticker, expiry); ``None`` matches any.
        self._errors: dict[tuple, BaseException] = dict(errors or {})
        self._available = available
        self._unavailable_reason = unavailable_reason
        self.calls: list[tuple] = []
        self.call_threads: list[threading.Thread] = []
        self.clears = 0
        self.closes = 0
        #: Seconds each data method sleeps before answering (single-flight tests).
        self.delay = 0.0

    # ------------------------------------------------------------------ availability
    def is_available(self) -> tuple[bool, str | None]:
        return self._available, self._unavailable_reason

    # -------------------------------------------------------------------------- data
    def list_expirations(self, ticker: str) -> tuple[date, ...]:
        self.calls.append(("exp", ticker))
        self.call_threads.append(threading.current_thread())
        if self.delay:
            time.sleep(self.delay)
        error = self._errors.get(("exp", ticker)) or self._errors.get(("exp", None))
        if error is not None:
            raise error
        if not self._expirations:
            raise OptionsProviderError(
                f"No listed options for {ticker}",
                code=CODE_NO_OPTIONS,
                provider_id=self.provider_id,
            )
        return self._expirations

    def get_chain(self, ticker: str, expiry: date) -> OptionsChain:
        self.calls.append(("chain", ticker, expiry))
        self.call_threads.append(threading.current_thread())
        if self.delay:
            time.sleep(self.delay)
        error = (
            self._errors.get(("chain", ticker, expiry))
            or self._errors.get(("chain", ticker, None))
            or self._errors.get(("chain", None, None))
        )
        if error is not None:
            raise error
        chain = self._chains.get((str(ticker).upper(), expiry))
        if chain is None:
            raise OptionsProviderError(
                f"Empty chain for {ticker} {expiry}",
                code=CODE_EMPTY_CHAIN,
                provider_id=self.provider_id,
            )
        return chain

    # --------------------------------------------------------------------- lifecycle
    def clear_cache(self) -> None:
        self.clears += 1

    def close(self) -> None:
        self.closes += 1


def make_chain_service(
    *providers: FakeProvider, active_id: str | None = None, **kwargs
):
    """A real :class:`ChainService` over a registry of :class:`FakeProvider`s.

    Convenience for backend-side integration checks (§13.3).  Persistence is
    off by default so tests never write config files; the UI track may instead
    define its own local ``StubProviderService`` and must not import the real
    service in widget tests.
    """
    from otp_tracker.providers import (
        ChainService,
        ProviderConfig,
        ProviderRegistry,
        ProviderSpec,
    )

    if not providers:
        raise ValueError("make_chain_service needs at least one provider")
    registry = ProviderRegistry()
    for provider in providers:
        registry.register(
            ProviderSpec(
                id=provider.provider_id,
                display_name=provider.display_name,
                factory=lambda p=provider: p,
            )
        )
    kwargs.setdefault("persist", False)
    kwargs.setdefault(
        "config",
        ProviderConfig(active_provider=active_id or providers[0].provider_id),
    )
    return ChainService(registry, active_id=active_id, **kwargs)