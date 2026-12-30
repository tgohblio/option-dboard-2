"""Integration: real registry -> real providers -> real ``ChainService`` (§7/§8/§9/§11).

The backend track pinned each layer down in isolation (registry unit tests,
per-provider fixture tests, façade tests over doubles).  What was missing is
the stack itself: proof that *switching the selection reroutes the app's data
path to the selected provider* and that both real providers emit records
conforming to the frozen §4 model.

Everything here runs the **real** classes — :func:`build_default_registry`,
:class:`IbOptionsProvider`, :class:`YahooFinanceProvider`, :class:`ChainService`.
Only the wire edges are fake: the IB gateway is a param-aware in-memory
transport (the ``FakeTransport`` pattern of ``tests/test_ib_provider.py``) and
the Yahoo client is the scripted :class:`FakeYahooClient` double.  A socket
guard (:mod:`tests.offline_guard`) makes any accidental network access fail
the test loudly.

Also covers the ``OptionsDataProvider`` ABC contract itself (abstract
enforcement, ``info()`` derivation, lifecycle defaults) and re-pins the IB
provider's normalized output on a **second recorded month** (OCT21) beyond the
JUL15 golden — work-item 2's "output is unchanged" evidence.
"""

from __future__ import annotations

import asyncio
from datetime import date
from types import SimpleNamespace

import pytest

from otp_tracker.market.config import IbConfig
from otp_tracker.providers import (
    CHAIN_FLAGS,
    CODE_EMPTY_CHAIN,
    CODE_UNKNOWN_PROVIDER,
    CODE_UNKNOWN_TICKER,
    OptionsChain,
    OptionsDataProvider,
    OptionsProviderError,
    ProviderConfig,
    ProviderInfo,
    QUOTE_STATES,
    RECORD_FLAGS,
    USER_MESSAGES,
    ChainService,
    YahooFinanceProvider,
    build_default_registry,
)
from otp_tracker.providers.registry import IB_DESCRIPTION, YAHOO_DESCRIPTION
from tests import offline_guard
from tests.test_ib_provider import (
    JUL15,
    JUL22,
    OCT21,
    make_adapter,
    make_provider as make_ib_provider,
    make_transport,
)
from tests.test_yahoo_provider import EXPIRY, EXPIRY_ISO, FakeYahooClient, payload_from


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    offline_guard.install(monkeypatch)


# --------------------------------------------------------------------------- #
# The OptionsDataProvider ABC contract (§5)
# --------------------------------------------------------------------------- #
class PartialProvider(OptionsDataProvider):
    """Implements only one abstract method — must stay un-instantiable."""

    provider_id = "partial"

    def list_expirations(self, ticker: str):
        return ()


class MiniProvider(OptionsDataProvider):
    """Smallest legal provider; exercises the concrete-class defaults."""

    provider_id = "mini"
    display_name = "Mini"
    description = "Minimal concrete double for contract tests."

    def __init__(self, *, available: bool = True, reason: str | None = None) -> None:
        self._available = available
        self._reason = reason

    def is_available(self):
        return self._available, self._reason

    def list_expirations(self, ticker: str):
        return (date(2030, 1, 18),)

    def get_chain(self, ticker: str, expiry: date):
        raise OptionsProviderError(
            f"empty chain for {ticker}", code=CODE_EMPTY_CHAIN, provider_id=self.provider_id
        )


def test_provider_abc_enforces_the_interface() -> None:
    with pytest.raises(TypeError):
        OptionsDataProvider()  # type: ignore[abstract]
    with pytest.raises(TypeError):
        PartialProvider()  # type: ignore[abstract]
    assert MiniProvider() is not None  # fully implemented -> instantiable


def test_provider_info_derives_from_class_vars_and_availability() -> None:
    mini = MiniProvider()
    info = mini.info()
    assert isinstance(info, ProviderInfo)
    assert (info.id, info.display_name, info.description) == ("mini", "Mini", MiniProvider.description)
    assert info.available is True
    assert info.unavailable_reason is None

    gone = MiniProvider(available=False, reason="gateway down")
    info_gone = gone.info()
    assert info_gone.available is False
    assert info_gone.unavailable_reason == "gateway down"


def test_provider_lifecycle_defaults_are_no_op_calls() -> None:
    mini = MiniProvider()
    mini.clear_cache()  # default: nothing to drop
    mini.close()  # default: no-op
    with pytest.raises(OptionsProviderError):
        mini.get_chain("MINI", date(2030, 1, 18))  # contract-honest failure path


# --------------------------------------------------------------------------- #
# The real stack: build_default_registry + ChainService over real providers
# --------------------------------------------------------------------------- #
@pytest.fixture()
def stack():
    """Real registry/service; fake IB transport + scripted Yahoo client."""
    transport = make_transport()
    ib_adapter = make_adapter(transport)  # IbConfig(mode="cpgw"), source_name "ib"
    yahoo_client = FakeYahooClient(
        expirations=(EXPIRY_ISO,),
        chains={EXPIRY_ISO: payload_from("chain_intraday.json")},
    )
    provider_config = ProviderConfig(yahoo_min_interval_seconds=0.0)  # pacing off
    registry = build_default_registry(
        ib_config=IbConfig(mode="cpgw"),
        ib_adapter=ib_adapter,
        provider_config=provider_config,
        yahoo_client=yahoo_client,
    )
    service = ChainService(registry, active_id=None, config=provider_config, persist=False)
    return SimpleNamespace(
        registry=registry,
        service=service,
        transport=transport,
        yahoo=yahoo_client,
        provider_config=provider_config,
    )


def test_stack_enumerates_both_providers_with_frozen_metadata(stack) -> None:
    service = stack.service
    assert stack.registry.ids() == ("ib", "yahoo")  # frozen registration order
    assert service.active_id == "ib"  # default selection preserves today's behaviour
    assert service.warnings == ()

    infos = service.list_providers()
    assert tuple(info.id for info in infos) == ("ib", "yahoo")
    assert [info.display_name for info in infos] == ["Interactive Brokers", "Yahoo Finance"]
    assert [info.description for info in infos] == [IB_DESCRIPTION, YAHOO_DESCRIPTION]
    # cpgw config over an "ib"-source adapter => available; injected Yahoo client => available.
    assert all(info.available for info in infos)
    assert all(info.unavailable_reason is None for info in infos)


def test_switching_provider_reroutes_the_data_path(stack) -> None:
    service = stack.service

    # --- phase 1: active "ib" serves from the real IbOptionsProvider --------
    expirations = asyncio.run(service.list_expirations("AMD"))
    assert expirations == (JUL15, JUL22, OCT21)  # sorted union of probes

    ib_chain = asyncio.run(service.get_chain("AMD", JUL15))
    assert isinstance(ib_chain, OptionsChain)
    assert ib_chain.source == "ib"
    assert [record.strike for record in ib_chain.calls] == [75.0, 80.0, 85.0, 90.0, 100.0]
    call85 = next(record for record in ib_chain.calls if record.strike == 85.0)
    assert call85.mark == pytest.approx(0.51)
    assert call85.iv == pytest.approx(41.7)  # percent points, never a fraction
    assert call85.quote_state == "LIVE"
    assert ib_chain.underlying_price == pytest.approx(187.5)
    assert stack.yahoo.calls == []  # nothing touched Yahoo yet

    ib_calls_after_first = len(stack.transport.calls)

    # --- phase 2: switch to "yahoo"; the same fetch path now answers Yahoo --
    info = service.set_active_provider("yahoo")
    assert isinstance(info, ProviderInfo)
    assert (info.id, info.display_name) == ("yahoo", "Yahoo Finance")
    assert service.active_id == "yahoo"

    yahoo_expirations = asyncio.run(service.list_expirations("AAPL"))
    assert yahoo_expirations == (EXPIRY,)

    yahoo_chain = asyncio.run(service.get_chain("AAPL", EXPIRY))
    assert yahoo_chain.source == "yahoo"
    assert [record.strike for record in yahoo_chain.calls] == [200.0, 205.0]
    assert [record.strike for record in yahoo_chain.puts] == [200.0]
    assert yahoo_chain.underlying_price == pytest.approx(201.0)
    assert yahoo_chain.flags == ()  # quoted rows exist; marketState REGULAR
    # Recorded intraday fixture: every row carries a two-sided quote...
    for record in yahoo_chain.rows():
        assert record.is_quoted
        assert "NO_QUOTE" not in record.flags
    oi_holed_call = next(record for record in yahoo_chain.calls if record.strike == 200.0)
    assert "OI_MISSING" in oi_holed_call.flags  # openInterest null in the fixture
    assert oi_holed_call.mark == pytest.approx(1.25)  # (1.2 + 1.3) / 2
    assert oi_holed_call.iv == pytest.approx(25.0)  # 0.25 fraction -> percent points
    assert oi_holed_call.quote_state == "DELAYED"
    symbolless_call = next(record for record in yahoo_chain.calls if record.strike == 205.0)
    assert symbolless_call.contract_symbol == "AAPL270115C00205000"  # format_osi fallback
    assert symbolless_call.mark == pytest.approx(0.95)
    assert symbolless_call.iv == pytest.approx(42.0)
    assert ("expirations", "AAPL") in stack.yahoo.calls
    assert ("chain", "AAPL", EXPIRY_ISO) in stack.yahoo.calls
    assert len(stack.transport.calls) == ib_calls_after_first  # IB idle since the switch

    # --- phase 3: switching back returns the path to IB ---------------------
    service.set_active_provider("ib")
    assert asyncio.run(service.list_expirations("AMD")) == expirations
    assert len(stack.yahoo.calls) > 0  # unchanged below
    yahoo_calls_at_switch_back = len(stack.yahoo.calls)
    asyncio.run(service.get_chain("AMD", JUL15))
    assert len(stack.yahoo.calls) == yahoo_calls_at_switch_back  # Yahoo untouched


def test_provider_id_pin_overrides_the_active_selection(stack) -> None:
    service = stack.service
    assert service.active_id == "ib"

    pinned = asyncio.run(service.get_chain("AAPL", EXPIRY, provider_id="yahoo"))
    assert pinned.source == "yahoo"  # the pin routes; the active selection does not

    unpinned = asyncio.run(service.get_chain("AMD", JUL15))
    assert unpinned.source == "ib"  # without a pin, the active provider still serves
    assert service.active_id == "ib"


def test_unknown_provider_errors_at_every_layer(stack) -> None:
    with pytest.raises(OptionsProviderError) as excinfo:
        stack.registry.get("binance")
    assert excinfo.value.code == CODE_UNKNOWN_PROVIDER
    assert excinfo.value.provider_id == "binance"
    assert excinfo.value.user_message == USER_MESSAGES[CODE_UNKNOWN_PROVIDER]

    with pytest.raises(OptionsProviderError) as excinfo:
        stack.service.set_active_provider("binance")
    assert excinfo.value.code == CODE_UNKNOWN_PROVIDER
    assert stack.service.active_id == "ib"  # selection untouched by the rejection
    assert stack.service.warnings == ()


def test_provider_error_propagates_unchanged_through_the_stack(stack) -> None:
    raw = OptionsProviderError(
        "upstream lookup failed",
        code=CODE_UNKNOWN_TICKER,
        provider_id="yahoo",
        detail="HTTP Error 404 ... ZZZZNOPE99",
    )
    stack.yahoo.errors[("expirations", "BADTICK")] = raw

    # Pinned to yahoo: without the pin the request would route to the active
    # ("ib") provider instead — this test is about the error journey, not routing.
    with pytest.raises(OptionsProviderError) as excinfo:
        asyncio.run(stack.service.list_expirations("BADTICK", provider_id="yahoo"))
    error = excinfo.value
    assert error is raw  # §6.2 rule 4: the identical object survives the whole stack
    assert error.user_message == USER_MESSAGES[CODE_UNKNOWN_TICKER]
    assert "ZZZZNOPE99" in error.detail  # kept for logs...
    assert "ZZZZNOPE99" not in error.user_message  # ...never shown to users


def test_clear_cache_reaches_both_real_providers(stack) -> None:
    service = stack.service
    # NOTE: the stack's active selection is "ib"; every Yahoo call below is
    # pinned with provider_id= so routing stays explicit and test-local.

    first_ib = asyncio.run(service.get_chain("AMD", JUL15))
    assert "CACHED" not in first_ib.flags
    ib_calls_baseline = len(stack.transport.calls)

    y1 = asyncio.run(service.get_chain("AAPL", EXPIRY, provider_id="yahoo"))
    assert "CACHED" not in y1.flags
    yahoo_calls_after_first = len(stack.yahoo.calls)

    y2 = asyncio.run(service.get_chain("AAPL", EXPIRY, provider_id="yahoo"))
    assert "CACHED" in y2.flags  # served from the provider's TTL cache
    assert len(stack.yahoo.calls) == yahoo_calls_after_first  # zero refetch

    service.clear_cache()  # §11: drops every registered provider's cache

    y3 = asyncio.run(service.get_chain("AAPL", EXPIRY, provider_id="yahoo"))
    assert "CACHED" not in y3.flags
    assert len(stack.yahoo.calls) > yahoo_calls_after_first  # Yahoo really refetched

    ib2 = asyncio.run(service.get_chain("AMD", JUL15))
    assert "CACHED" not in ib2.flags
    assert len(stack.transport.calls) > ib_calls_baseline  # IB really refetched


# --------------------------------------------------------------------------- #
# Work item 2: the existing (IB) provider's normalized output, re-pinned on a
# second recorded month through the recorded-fixture transport.
# --------------------------------------------------------------------------- #
def test_ib_output_stable_on_a_second_recorded_month_oct21() -> None:
    provider = make_ib_provider(make_transport())

    expirations = provider.list_expirations("AMD")
    assert OCT21 in expirations
    assert expirations == tuple(sorted(expirations))  # ascending, de-duplicated

    chain = provider.get_chain("AMD", OCT21)
    assert chain.source == "ib"
    assert chain.expiry == OCT21
    assert [record.strike for record in chain.calls] == [95.0, 100.0]  # oct22 grid
    assert [record.strike for record in chain.puts] == [95.0, 100.0]
    assert chain.underlying_price == pytest.approx(187.5)
    assert "PARTIAL" not in chain.flags  # every strike resolved to a maturity
    assert "UNQUOTED_CHAIN" not in chain.flags

    expected_symbols = {
        ("CALL", 95.0): "AMD221021C00095000",
        ("CALL", 100.0): "AMD221021C00100000",
        ("PUT", 95.0): "AMD221021P00095000",
        ("PUT", 100.0): "AMD221021P00100000",
    }
    for record in chain.rows():
        assert record.contract_symbol == expected_symbols[(record.right, record.strike)]
        # The shared snapshot handler quotes every synthetic contract identically.
        assert record.bid == pytest.approx(0.48)
        assert record.ask == pytest.approx(0.54)
        assert record.mark == pytest.approx(0.51)
        assert record.last == pytest.approx(1.20)
        assert record.iv == pytest.approx(41.7)
        assert record.open_interest == 1234
        assert record.volume is None  # field 87 undecoded today (§17 deferred list)
        assert record.multiplier == 100
        assert record.currency == "USD"
        assert record.quote_state == "LIVE"  # 6509 "RpB" -> R
        assert record.source == "ib"
        # ITM against the 187.50 underlying: low strikes are calls' friends.
        assert record.in_the_money is (record.right == "CALL")


# --------------------------------------------------------------------------- #
# Contract conformance battery: both providers, frozen vocabularies (§4).
# --------------------------------------------------------------------------- #
def _check_record_conformance(record, source: str) -> None:
    assert record.source == source
    assert record.right in ("CALL", "PUT")
    assert record.strike > 0
    assert set(record.flags) <= set(RECORD_FLAGS)
    assert record.quote_state in QUOTE_STATES
    # §4.1 rule 3 invariant: a two-sided quote always carries a mark.
    if record.is_quoted:
        assert record.mark is not None
        assert record.mark == pytest.approx((record.bid + record.ask) / 2.0)
    else:
        assert "NO_QUOTE" in record.flags


def test_both_providers_emit_contract_conformant_records() -> None:
    ib_chain = make_ib_provider(make_transport()).get_chain("AMD", JUL15)
    assert set(ib_chain.flags) <= set(CHAIN_FLAGS)
    assert ib_chain.rows() == ib_chain.calls + ib_chain.puts
    assert ib_chain.strikes == tuple(sorted(set(ib_chain.strikes)))
    for record in ib_chain.rows():
        _check_record_conformance(record, "ib")

    # The pre-open fixture drives the *unquoted* branch of the invariant:
    # zero bid/ask everywhere, PRE market state, sentinel IVs.
    yahoo_client = FakeYahooClient(
        expirations=(EXPIRY_ISO,),
        chains={EXPIRY_ISO: payload_from("chain_preopen.json")},
    )
    yahoo_chain = YahooFinanceProvider(
        client=yahoo_client, config=ProviderConfig(yahoo_min_interval_seconds=0.0)
    ).get_chain("AAPL", EXPIRY)
    assert set(yahoo_chain.flags) <= set(CHAIN_FLAGS)
    assert "UNQUOTED_CHAIN" in yahoo_chain.flags
    assert "MARKET_CLOSED" in yahoo_chain.flags  # marketState "PRE"
    assert yahoo_chain.rows() == yahoo_chain.calls + yahoo_chain.puts
    assert yahoo_chain.strikes == tuple(sorted(set(yahoo_chain.strikes)))
    for record in yahoo_chain.rows():
        _check_record_conformance(record, "yahoo")
        assert record.is_quoted is False  # zero-or-below prices are missing (§4.1 r.2)
        assert record.mark is None
        assert record.quote_state == "UNRESOLVED"
