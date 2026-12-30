"""IbOptionsProvider over the existing market layer, fully offline (§8, §13.1).

Built with the ``FakeTransport`` pattern of ``tests/test_ib_adapter.py``, extended
with param-aware routes so month/strike/right branching works.  No socket is
opened: ``IbRestAdapter`` gets an in-memory contract cache and a no-op sleeper.
"""

from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from otp_tracker.market.config import IbConfig
from otp_tracker.market.contracts import ContractCache
from otp_tracker.market.errors import (
    IbContractUnresolved,
    IbForbidden,
    IbGatewayUnreachable,
    IbProtocolError,
    IbRateLimited,
    IbSessionRequired,
    IbTimeout,
)
from otp_tracker.market.fixtures import FixtureAdapter, NullAdapter
from otp_tracker.market.ib_adapter import IbRestAdapter
from otp_tracker.providers.cache import TTLCache
from otp_tracker.providers.config import ProviderConfig
from otp_tracker.providers.errors import (
    CODE_EMPTY_CHAIN,
    CODE_FORBIDDEN,
    CODE_INVALID_TICKER,
    CODE_NETWORK,
    CODE_NO_OPTIONS,
    CODE_NOT_AUTHENTICATED,
    CODE_PROTOCOL,
    CODE_RATE_LIMITED,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_TICKER,
    OptionsProviderError,
)
from otp_tracker.providers.ib_provider import IbOptionsProvider

FIXTURES = Path(__file__).parent / "fixtures" / "ib"
UNDERLYING_CONID = 4391
JUL15 = date(2022, 7, 15)
JUL22 = date(2022, 7, 22)
OCT21 = date(2022, 10, 21)
FIXED_CLOCK = 1_700_000_000.0

# Maturities the fake gateway advertises per month token (drives expirations).
MATURITIES_BY_MONTH = {
    "JUL22": ("20220715", "20220722"),
    "OCT22": ("20221021",),
}


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


class ParamTransport:
    """Routes keyed by path; callable routes receive the request params."""

    def __init__(self, routes: dict) -> None:
        self.routes = dict(routes)
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, path, params=None):
        self.calls.append(("GET", path, dict(params or {})))
        if path not in self.routes:
            raise AssertionError(f"unexpected call to {path}")
        entry = self.routes[path]
        return entry(dict(params or {})) if callable(entry) else entry

    def post(self, path, body=None):
        self.calls.append(("POST", path, dict(body or {})))
        raise AssertionError(f"unexpected POST to {path}")

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p, _ in self.calls if m == method and p == path)


def synthetic_conid(month: str, strike: str, right: str) -> int:
    month_index = list(MATURITIES_BY_MONTH).index(month)
    return 740_000_000 + month_index * 1_000_000 + int(float(strike)) * 10 + (1 if right == "C" else 2)


def info_handler(*, omit_strikes: frozenset = frozenset(), low_multiplier_strikes: frozenset = frozenset()):
    """Param-aware /iserver/secdef/info: fixture for JUL22 85C, synthesized otherwise."""

    def handle(params: dict):
        month = params.get("month")
        strike = str(params.get("strike"))
        right = params.get("right")
        if month == "JUL22" and strike == "85" and right == "C":
            return load_fixture("info_amd_jul22_85c.json")
        if strike in omit_strikes:
            return []
        maturities = MATURITIES_BY_MONTH.get(month, ())
        multiplier = "10" if strike in low_multiplier_strikes else "100"
        return [
            {
                "conid": synthetic_conid(month, strike, right),
                "maturityDate": maturity,
                "multiplier": multiplier,
                "strike": strike,
                "right": right,
                "exchange": "SMART",
            }
            for maturity in maturities
        ]

    return handle


def snapshot_handler(*, omit_conids: frozenset = frozenset(), omit_fields: frozenset = frozenset()):
    """Param-aware /iserver/marketdata/snapshot rows (preflight results are discarded
    by the adapter, so returning full rows every time is harmless)."""

    def handle(params: dict):
        rows = []
        for conid in params.get("conids") or []:
            conid = int(conid)
            if conid in omit_conids:
                continue
            if conid == UNDERLYING_CONID:
                row = {"conid": conid, "31": "187.50", "6509": "R", "55": ""}
            else:
                row = {
                    "conid": conid,
                    "31": "1.20",
                    "84": "0.48",
                    "85": "410",
                    "86": "0.54",
                    "88": "1,300",
                    "7635": "0.51",
                    "7633": "41.7%",
                    "6509": "RpB",
                    "_updated": 1_795_842_000_000,
                }
                if "oi" not in omit_fields:
                    row["7638"] = "1,234"
            rows.append(row)
        return rows

    return handle


def search_route(results=None, *, exc: BaseException | None = None):
    def handle(params: dict):
        if exc is not None:
            raise exc
        if results is None:
            return load_fixture("search_amd.json")
        return results

    return handle


def strikes_route(payload=None, *, by_month=None, exc: BaseException | None = None):
    def handle(params: dict):
        if exc is not None:
            raise exc
        if by_month is not None:
            month = params.get("month")
            if month not in by_month:
                raise AssertionError(f"unscripted month {month!r}")
            return by_month[month]
        if payload is not None:
            return payload
        return load_fixture("strikes_amd_jul22.json")

    return handle


def make_transport(**overrides) -> ParamTransport:
    routes = {
        "/iserver/secdef/search": overrides.pop("search", search_route()),
        "/iserver/secdef/strikes": overrides.pop("strikes", strikes_route(by_month={
            "JUL22": load_fixture("strikes_amd_jul22.json"),
            "OCT22": load_fixture("strikes_amd_oct22.json"),
        })),
        "/iserver/secdef/info": overrides.pop("info", info_handler()),
        "/iserver/accounts": load_fixture("accounts.json"),
        "/iserver/marketdata/snapshot": overrides.pop("snapshot", snapshot_handler()),
    }
    routes.update(overrides)
    return ParamTransport(routes)


def make_adapter(transport: ParamTransport, **config_overrides) -> IbRestAdapter:
    config = IbConfig(**config_overrides)
    return IbRestAdapter(
        config,
        transport=transport,
        cache=ContractCache(None, clock=lambda: FIXED_CLOCK),
        clock=lambda: FIXED_CLOCK,
        sleeper=lambda _seconds: None,
    )


def make_provider(transport: ParamTransport, *, adapter=None, cache=None, **config_overrides):
    adapter = adapter if adapter is not None else make_adapter(transport, **config_overrides)
    return IbOptionsProvider(adapter, provider_config=ProviderConfig(), cache=cache)


def calls_to(transport: ParamTransport, path: str) -> list[dict]:
    return [params for method, p, params in transport.calls if method == "GET" and p == path]


# ------------------------------------------------------------------- availability
def test_availability_matrix() -> None:
    live = make_provider(make_transport())
    assert live.is_available() == (True, None)

    assert IbOptionsProvider(None).is_available() == (False, IbOptionsProvider.REASON_GATEWAY)

    off = IbOptionsProvider(NullAdapter(IbConfig(mode="off")))
    assert off.is_available() == (False, IbOptionsProvider.REASON_OFF)

    fixture = IbOptionsProvider(FixtureAdapter(IbConfig(mode="fixture"), data={}))
    assert fixture.is_available() == (False, IbOptionsProvider.REASON_FIXTURE)


def test_unavailable_provider_raises_on_both_data_methods() -> None:
    provider = IbOptionsProvider(None)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AMD")
    assert excinfo.value.code == CODE_UNAVAILABLE
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AMD", JUL15)
    assert excinfo.value.code == CODE_UNAVAILABLE


# --------------------------------------------------------------- list_expirations
def test_list_expirations_unions_probes_and_sorts() -> None:
    transport = make_transport()
    provider = make_provider(transport)
    expirations = provider.list_expirations("amd")
    assert expirations == (JUL15, JUL22, OCT21)

    # Budget: 1 search + 2 months × (1 strikes + 2 info probes) = 7 GETs.
    assert len(transport.calls) == 7
    search_params = calls_to(transport, "/iserver/secdef/search")[0]
    assert search_params == {"symbol": "AMD", "secType": "STK"}
    probe_months = {p["month"] for p in calls_to(transport, "/iserver/secdef/strikes")}
    assert probe_months == {"JUL22", "OCT22"}


def test_list_expirations_cache_hit_adds_no_calls() -> None:
    transport = make_transport()
    provider = make_provider(transport)
    first = provider.list_expirations("AMD")
    call_count = len(transport.calls)
    second = provider.list_expirations(" AMD ")
    assert second == first
    assert len(transport.calls) == call_count


def test_list_expirations_invalid_ticker_never_calls_the_gateway() -> None:
    transport = make_transport()
    provider = make_provider(transport)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("bad ticker")
    assert excinfo.value.code == CODE_INVALID_TICKER
    assert transport.calls == []


@pytest.mark.parametrize(
    ("exc", "expected_code"),
    [
        (IbSessionRequired("logged out"), CODE_NOT_AUTHENTICATED),
        (IbForbidden("no entitlement"), CODE_FORBIDDEN),
        (IbRateLimited("slow down", retry_after=45.0), CODE_RATE_LIMITED),
        (IbGatewayUnreachable("refused"), CODE_NETWORK),
        (IbTimeout("timed out"), CODE_NETWORK),
        (IbProtocolError("bad json"), CODE_PROTOCOL),
    ],
)
def test_ib_errors_map_to_the_generic_contract(exc: BaseException, expected_code: str) -> None:
    transport = make_transport(search=search_route(exc=exc))
    provider = make_provider(transport)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AMD")
    mapped = excinfo.value
    assert mapped.code == expected_code
    assert mapped.provider_id == "ib"
    assert mapped.detail  # sanitised upstream text kept for logs only


def test_rate_limited_maps_retry_after() -> None:
    transport = make_transport(search=search_route(exc=IbRateLimited("429", retry_after=75.0)))
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(transport).list_expirations("AMD")
    assert excinfo.value.retry_after == pytest.approx(75.0)
    assert excinfo.value.retryable is True


def test_unknown_ticker_when_search_is_empty() -> None:
    transport = make_transport(search=search_route([]))
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(transport).list_expirations("NOPE")
    assert excinfo.value.code == CODE_UNKNOWN_TICKER


def test_unknown_ticker_when_search_raises_unresolved() -> None:
    transport = make_transport(
        search=search_route(exc=IbContractUnresolved("IB knows no stock contract"))
    )
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(transport).list_expirations("NOPE")
    assert excinfo.value.code == CODE_UNKNOWN_TICKER


def test_no_options_when_the_stock_has_no_opt_section() -> None:
    results = [
        {
            "conid": "4391",
            "symbol": "AMD",
            "sections": [{"secType": "STK", "exchange": "SMART"}],
        }
    ]
    transport = make_transport(search=search_route(results))
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(transport).list_expirations("AMD")
    assert excinfo.value.code == CODE_NO_OPTIONS


def test_unresolved_outside_search_maps_to_no_options() -> None:
    transport = make_transport(
        strikes=strikes_route(exc=IbContractUnresolved("no OPT section"))
    )
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(transport).list_expirations("AMD")
    assert excinfo.value.code == CODE_NO_OPTIONS


# --------------------------------------------------------------------- get_chain
def test_get_chain_normalizes_the_amd_jul15_chain() -> None:
    transport = make_transport()
    provider = make_provider(transport)
    chain = provider.get_chain("AMD", JUL15)

    assert chain.underlying == "AMD"
    assert chain.expiry == JUL15
    assert chain.source == "ib"
    assert chain.as_of is not None and chain.as_of.tzinfo is not None

    assert [record.strike for record in chain.calls] == [75.0, 80.0, 85.0, 90.0, 100.0]
    assert [record.strike for record in chain.puts] == [75.0, 80.0, 85.0, 90.0, 100.0]

    call85 = next(record for record in chain.calls if record.strike == 85.0)
    assert call85.contract_symbol == "AMD220715C00085000"
    assert call85.right == "CALL"
    assert call85.bid == pytest.approx(0.48)
    assert call85.ask == pytest.approx(0.54)
    assert call85.mark == pytest.approx(0.51)  # field 7635 via decode.resolve_mark
    assert call85.last == pytest.approx(1.20)
    assert call85.iv == pytest.approx(41.7)  # percent points, never format_cell('percent')
    assert call85.quote_state == "LIVE"  # 6509 "RpB" -> R -> live
    assert call85.open_interest == 1234
    assert call85.volume is None  # field 87 undecoded today (§17)
    assert call85.multiplier == 100
    assert call85.currency == "USD"
    assert call85.source == "ib"
    assert call85.in_the_money is True  # 187.50 underlying over a 85 call

    put85 = next(record for record in chain.puts if record.strike == 85.0)
    assert put85.contract_symbol == "AMD220715P00085000"
    assert put85.in_the_money is False

    assert chain.underlying_price == pytest.approx(187.5)
    assert "PARTIAL" not in chain.flags
    assert "UNQUOTED_CHAIN" not in chain.flags


def test_get_chain_rejects_an_unlisted_expiry() -> None:
    provider = make_provider(make_transport())
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AMD", date(2022, 9, 16))
    assert excinfo.value.code == CODE_UNKNOWN_EXPIRY
    assert "2022-09-16" in excinfo.value.message
    assert "AMD" in excinfo.value.message


def test_get_chain_with_no_listed_strikes_is_an_empty_chain() -> None:
    transport = make_transport()
    provider = make_provider(transport)
    # Cache expirations against the real grid first, so the expiry check passes
    # and the *chain* phase is what meets the empty strike payload.
    provider.list_expirations("AMD")
    transport.routes["/iserver/secdef/strikes"] = strikes_route(payload={"call": [], "put": []})
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AMD", JUL15)
    assert excinfo.value.code == CODE_EMPTY_CHAIN
    assert excinfo.value.retryable is True


def test_get_chain_marks_partial_when_a_strike_has_no_maturity_record() -> None:
    transport = make_transport(info=info_handler(omit_strikes=frozenset({"123"})))
    # Add a phantom strike to the JUL22 grid that resolves to nothing.
    original = load_fixture("strikes_amd_jul22.json")
    transport.routes["/iserver/secdef/strikes"] = strikes_route(
        by_month={
            "JUL22": {"call": [*original["call"], "123"], "put": original["put"]},
            "OCT22": load_fixture("strikes_amd_oct22.json"),
        }
    )
    chain = make_provider(transport).get_chain("AMD", JUL15)
    assert "PARTIAL" in chain.flags
    assert 123.0 not in chain.strikes
    assert 85.0 in chain.strikes  # the rest of the grid still resolved


def test_missing_snapshot_row_still_emits_an_unquoted_record() -> None:
    victim = synthetic_conid("JUL22", "100", "C")
    transport = make_transport(snapshot=snapshot_handler(omit_conids=frozenset({victim})))
    chain = make_provider(transport).get_chain("AMD", JUL15)
    missing = next(record for record in chain.calls if record.strike == 100.0)
    assert missing.bid is None and missing.ask is None and missing.mark is None
    assert missing.quote_state == "UNRESOLVED"
    assert "NO_QUOTE" in missing.flags
    assert "UNQUOTED_CHAIN" not in chain.flags  # other strikes are quoted


def test_non_standard_multiplier_and_missing_oi_flags() -> None:
    transport = make_transport(
        info=info_handler(low_multiplier_strikes=frozenset({"90"})),
        snapshot=snapshot_handler(omit_fields=frozenset({"oi"})),
    )
    chain = make_provider(transport).get_chain("AMD", JUL15)
    special = next(record for record in chain.calls if record.strike == 90.0)
    assert special.multiplier == 10
    assert "NON_STANDARD_CONTRACT_SIZE" in special.flags
    assert special.open_interest is None
    assert "OI_MISSING" in special.flags


def test_chain_cache_hit_is_free_and_tagged_cached() -> None:
    transport = make_transport()
    provider = make_provider(transport)
    first = provider.get_chain("AMD", JUL15)
    assert "CACHED" not in first.flags
    call_count = len(transport.calls)

    second = provider.get_chain("AMD", JUL15)
    assert len(transport.calls) == call_count  # zero new HTTP
    assert "CACHED" in second.flags
    assert all(record.quote_state == "CACHED" for record in second.rows())
    assert second.underlying_price == first.underlying_price


def test_network_failure_attaches_the_stale_chain() -> None:
    class FakeClock:
        def __init__(self) -> None:
            self.now = 1000.0

        def __call__(self) -> float:
            return self.now

    clock = FakeClock()
    transport = make_transport()
    provider = make_provider(
        transport,
        cache=TTLCache(clock=clock),
    )
    provider.provider_config = ProviderConfig(ib_chain_ttl_seconds=5.0)
    provider.get_chain("AMD", JUL15)

    clock.now += 10.0  # expire the chain cache; expirations stay fresh
    transport.routes["/iserver/marketdata/snapshot"] = search_route(
        exc=IbGatewayUnreachable("tunnel down")
    )
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AMD", JUL15)
    error = excinfo.value
    assert error.code == CODE_NETWORK
    assert error.stale is not None
    assert "STALE" in error.stale.flags
    assert error.stale.underlying == "AMD"
    assert error.stale.source == "ib"


def test_provider_does_not_touch_market_files_or_state() -> None:
    """§8.6: the wrapper is read-only — the adapter still behaves identically."""
    transport = make_transport()
    adapter = make_adapter(transport)
    provider = IbOptionsProvider(adapter)
    # The resolver chain used by the app must be untouched by provider use.
    ref = adapter.resolve_option("AMD220715C00085000")
    assert ref.conid == 730679583
    assert provider.list_expirations("AMD")  # provider activity afterwards
    assert adapter.resolve_option("AMD220715C00085000").conid == 730679583