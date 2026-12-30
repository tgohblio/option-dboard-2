"""``YFinanceClient`` / ``YahooFinanceProvider`` with **yfinance itself mocked** (§9, §13.1).

The backend track pinned the provider logic down at the ``YahooClient`` seam
(``tests/test_yahoo_provider.py`` drives a scripted double).  That leaves the
real client — the only code that touches ``yfinance``/``pandas``/``curl_cffi``
— verified solely by the opt-in live smoke.  These tests close that gap:

* fake ``yfinance`` / ``yfinance.exceptions`` / ``pandas`` /
  ``curl_cffi.requests.exceptions`` modules are injected into ``sys.modules``
  (restored automatically by ``monkeypatch``), so the **real** ``YFinanceClient``
  runs end to end with zero network and zero dependence on whether the real
  dependencies happen to be installed;
* the exception-translation table (§6.3 yahoo row), the lazy ``_load`` contract,
  frame cleaning (``_frame_rows`` / ``_clean_value``) and the client surface
  (``expirations`` / ``chain`` / ``info``) are asserted against the frozen
  ``PROVIDER_*`` codes;
* a parity check proves the real client + provider stack normalizes a recorded
  fixture identically to the seam-tested path — the seam abstraction is not
  hiding real-client behaviour;
* every module installs :mod:`tests.offline_guard`: any IPv4/IPv6 socket
  attempt fails the test loudly instead of passing against a live service.
"""

from __future__ import annotations

import copy
import importlib.machinery
import importlib.util
import math
import sys
import types
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from time import monotonic as time_monotonic
from types import ModuleType, SimpleNamespace

import pytest

import otp_tracker.providers.yahoo_provider as yahoo_provider_mod
from otp_tracker.providers.config import ProviderConfig
from otp_tracker.providers.errors import (
    CODE_EMPTY_CHAIN,
    CODE_INVALID_TICKER,
    CODE_NETWORK,
    CODE_NO_OPTIONS,
    CODE_PROTOCOL,
    CODE_RATE_LIMITED,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_TICKER,
    USER_MESSAGES,
    OptionsProviderError,
)
from otp_tracker.providers.models import OptionsChain
from otp_tracker.providers.yahoo_provider import (
    YFinanceClient,
    YahooChainPayload,
    YahooFinanceProvider,
)
from tests import offline_guard
from tests.test_yahoo_provider import (
    EXPIRY,
    EXPIRY_ISO,
    FakeClock,
    FakeYahooClient,
    load_fixture,
    payload_from,
)


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    offline_guard.install(monkeypatch)


# --------------------------------------------------------------------------- #
# Fake dependency modules.  The exception classes live at module level so their
# identity is stable across injections (isinstance checks in _translate rely on
# the very classes _load captured).
# --------------------------------------------------------------------------- #
class _YFException(Exception):
    pass


class _YFRateLimitError(_YFException):
    pass


class _YFDataException(_YFException):
    pass


class _CxConnectionError(Exception):
    pass


class _CxConnectTimeout(_CxConnectionError):
    pass


class _CxReadTimeout(_CxConnectionError):
    pass


class _CxTimeout(Exception):
    pass


class _CxSSLError(_CxConnectionError):
    pass


class _CxChunkedEncodingError(_CxConnectionError):
    pass


class _CxRemoteDisconnected(_CxConnectionError):
    pass


_CX_NAMES = {
    "ConnectionError": _CxConnectionError,
    "ConnectTimeout": _CxConnectTimeout,
    "ReadTimeout": _CxReadTimeout,
    "Timeout": _CxTimeout,
    "SSLError": _CxSSLError,
    "ChunkedEncodingError": _CxChunkedEncodingError,
    "RemoteDisconnected": _CxRemoteDisconnected,
}


def _module(name: str) -> ModuleType:
    mod = ModuleType(name)
    # A valid spec keeps importlib.util.find_spec happy when a test probes for
    # the dependency's presence (YahooFinanceProvider._dependency_installed).
    mod.__spec__ = importlib.machinery.ModuleSpec(name, None)
    return mod


@dataclass
class ChainScript:
    """What ``Ticker.option_chain(iso)`` hands back."""

    calls: object = None  # _Frame | list-of-dicts | None
    puts: object = None
    underlying: object = None


class _Frame:
    """DataFrame stand-in: ``to_dict('records')`` -> the stored rows."""

    def __init__(self, rows) -> None:
        self._rows = list(rows)

    def to_dict(self, orient=None):
        if orient != "records":
            raise ValueError(f"unsupported orient {orient!r}")
        return [dict(row) if isinstance(row, dict) else row for row in self._rows]


class BrokenFrame(list):
    """Iterable frame whose ``to_dict`` explodes — forces the duck-typed fallback."""

    def to_dict(self, orient=None):  # noqa: D102 - deliberate breakage
        raise RuntimeError("no to_dict for you")


class PyScalar:
    """numpy-scalar stand-in exposing ``.item()`` (cleaned like numpy values)."""

    def __init__(self, value) -> None:
        self._value = value

    def item(self):
        return self._value


@dataclass
class YFScript:
    """Everything the fake ``yfinance.Ticker`` knows how to answer."""

    expirations: tuple = ()
    #: expiry iso -> ChainScript | BaseException (raise instead of answering)
    chains: dict = field(default_factory=dict)
    #: ticker -> Mapping | BaseException
    infos: dict = field(default_factory=dict)
    #: ("expirations"|"chain"|"info", ticker[, iso]) -> exception or list thereof
    #: (a list is consumed front-to-back: one failure then recovery).
    errors: dict = field(default_factory=dict)
    #: symbols passed to Ticker(...) — proves freshness / zero-call guarantees.
    built: list = field(default_factory=list)
    #: ("expirations"|"chain"|"info", ticker[, iso]) recordings.
    calls: list = field(default_factory=list)

    def error(self, *keys):
        for key in keys:
            value = self.errors.get(key)
            if isinstance(value, list):
                # Consumed front-to-back: one scripted failure per entry,
                # then the slot answers normally again (recovery tests).
                if not value:
                    continue
                return value.pop(0)
            if value is not None:
                return value
        return None


class _FakeTicker:
    def __init__(self, symbol: str, script: YFScript) -> None:
        self.symbol = symbol
        self._script = script

    @property
    def options(self):
        self._script.calls.append(("expirations", self.symbol))
        error = self._script.error(("expirations", self.symbol), ("expirations", None))
        if error is not None:
            raise error
        return self._script.expirations

    def option_chain(self, expiry_iso: str):
        self._script.calls.append(("chain", self.symbol, expiry_iso))
        error = self._script.error(
            ("chain", self.symbol, expiry_iso),
            ("chain", self.symbol, None),
            ("chain", None, None),
        )
        if error is not None:
            raise error
        spec = self._script.chains.get(expiry_iso)
        if spec is None:
            raise AssertionError(f"unscripted chain call for {expiry_iso!r}")
        if isinstance(spec, BaseException):
            raise spec
        return SimpleNamespace(calls=spec.calls, puts=spec.puts, underlying=spec.underlying)

    @property
    def info(self):
        self._script.calls.append(("info", self.symbol))
        error = self._script.error(("info", self.symbol), ("info", None))
        if error is not None:
            raise error
        value = self._script.infos.get(self.symbol, {})
        if isinstance(value, BaseException):
            raise value
        return value


def install_fake_yfinance(monkeypatch, script: YFScript, *, config_knob: bool = True):
    """Inject fake ``yfinance``/``pandas``/``curl_cffi`` modules into sys.modules.

    Returns ``(yf_module, cx_exceptions_module)`` so tests can reach the fake
    objects (e.g. assert the retries knob was set).  Everything is restored by
    monkeypatch teardown.
    """
    yf = _module("yfinance")
    if config_knob:
        yf.config = SimpleNamespace(network=SimpleNamespace(retries=None))
    yf.Ticker = lambda symbol: (script.built.append(symbol), _FakeTicker(symbol, script))[1]

    exceptions = _module("yfinance.exceptions")
    exceptions.YFException = _YFException
    exceptions.YFRateLimitError = _YFRateLimitError
    exceptions.YFDataException = _YFDataException
    yf.exceptions = exceptions

    pandas = _module("pandas")
    pandas.isna = lambda value: value is None or (isinstance(value, float) and math.isnan(value))

    curl_cffi = _module("curl_cffi")
    requests_mod = _module("curl_cffi.requests")
    cx_exceptions = _module("curl_cffi.requests.exceptions")
    for name, cls in _CX_NAMES.items():
        setattr(cx_exceptions, name, cls)
    requests_mod.exceptions = cx_exceptions
    curl_cffi.requests = requests_mod

    for name, mod in (
        ("yfinance", yf),
        ("yfinance.exceptions", exceptions),
        ("pandas", pandas),
        ("curl_cffi", curl_cffi),
        ("curl_cffi.requests", requests_mod),
        ("curl_cffi.requests.exceptions", cx_exceptions),
    ):
        monkeypatch.setitem(sys.modules, name, mod)
    return yf, cx_exceptions


def make_client(**kwargs) -> YFinanceClient:
    client = YFinanceClient(**kwargs)
    client._load()
    return client


def make_provider(client=None, *, clock=None, **config_overrides) -> YahooFinanceProvider:
    defaults = {"yahoo_min_interval_seconds": 0.0}  # pacing off unless measured
    defaults.update(config_overrides)
    # ``client`` is passed through verbatim: None must stay None so the provider
    # builds its own YFinanceClient internally and ``_client_injected`` remains
    # False — the availability probes depend on that distinction.
    return YahooFinanceProvider(
        client=client,
        config=ProviderConfig(**defaults),
        clock=clock or time_monotonic,
    )


# --------------------------------------------------------------------------- #
# _load: lazy imports, retry knob, missing-dependency contract
# --------------------------------------------------------------------------- #
def test_load_sets_the_retry_knob_and_captures_exception_classes(monkeypatch) -> None:
    script = YFScript()
    yf, _cx = install_fake_yfinance(monkeypatch, script)
    assert yf.config.network.retries is None  # pristine before _load

    client = make_client()
    assert client._loaded is True
    assert yf.config.network.retries == 2  # best-effort knob set once
    assert client._rate_limit_cls is _YFRateLimitError
    assert client._data_exception_cls is _YFDataException

    # Idempotent: a second _load changes nothing and raises nothing.
    client._load()
    assert client._loaded is True


def test_load_survives_a_missing_config_knob(monkeypatch) -> None:
    script = YFScript()
    install_fake_yfinance(monkeypatch, script, config_knob=False)
    client = YFinanceClient()
    client._load()  # AttributeError on the knob is swallowed (§9.2 best-effort)
    assert client._loaded is True


def test_load_without_yfinance_raises_unavailable_with_install_hint(monkeypatch) -> None:
    script = YFScript()
    install_fake_yfinance(monkeypatch, script)
    monkeypatch.setitem(sys.modules, "yfinance", None)  # halts `import yfinance`

    client = YFinanceClient()
    with pytest.raises(OptionsProviderError) as excinfo:
        client._load()
    error = excinfo.value
    assert error.code == CODE_UNAVAILABLE
    assert "yfinance is not installed" in error.message
    assert "uv add yfinance==1.9.0" in error.message
    assert error.provider_id == "yahoo"
    assert error.retryable is False  # UNAVAILABLE is not in the retryable table
    assert client._loaded is False


def test_load_without_pandas_raises_unavailable(monkeypatch) -> None:
    script = YFScript()
    install_fake_yfinance(monkeypatch, script)
    monkeypatch.setitem(sys.modules, "pandas", None)

    client = YFinanceClient()
    with pytest.raises(OptionsProviderError) as excinfo:
        client._load()
    assert excinfo.value.code == CODE_UNAVAILABLE
    assert "pandas is not installed" in excinfo.value.message


# --------------------------------------------------------------------------- #
# Client surface: expirations / chain / info
# --------------------------------------------------------------------------- #
def test_expirations_filters_blanks_and_builds_a_fresh_ticker_per_call(monkeypatch) -> None:
    script = YFScript(expirations=("2027-01-15", "", "   ", "2027-02-19"))
    install_fake_yfinance(monkeypatch, script)
    client = make_client()

    assert client.expirations("AAPL") == ("2027-01-15", "2027-02-19")
    # yfinance caches .options forever per Ticker instance — the client must
    # therefore build a new Ticker per call (§9.2).
    assert client.expirations("AAPL") == ("2027-01-15", "2027-02-19")
    assert script.built == ["AAPL", "AAPL"]
    assert script.calls == [("expirations", "AAPL"), ("expirations", "AAPL")]


def test_info_returns_a_dict_copy_and_enforces_the_shape(monkeypatch) -> None:
    script = YFScript(infos={"GOOD": {"quoteType": "EQUITY", "shortName": "Acme"}})
    install_fake_yfinance(monkeypatch, script)
    client = make_client()

    info = client.info("GOOD")
    assert info == {"quoteType": "EQUITY", "shortName": "Acme"}
    info["mutated"] = True
    assert "mutated" not in script.infos["GOOD"]  # a copy, not the scripted dict

    script.infos["BAD"] = ["not", "a", "mapping"]
    with pytest.raises(OptionsProviderError) as excinfo:
        client.info("BAD")
    assert excinfo.value.code == CODE_PROTOCOL
    assert "unexpected shape" in excinfo.value.message

    script.infos["BOOM"] = _YFDataException("weird payload")
    with pytest.raises(OptionsProviderError) as excinfo:
        client.info("BOOM")
    assert excinfo.value.code == CODE_PROTOCOL


def test_chain_converts_frames_and_keeps_none_distinct(monkeypatch) -> None:
    script = YFScript()
    rows = [{"strike": 100.0, "bid": 1.0, "ask": 1.2}]
    install_fake_yfinance(monkeypatch, script)
    client = make_client()

    # to_dict('records') path + Mapping underlying -> dict copy.
    script.chains[EXPIRY_ISO] = ChainScript(
        calls=_Frame(rows), puts=None, underlying={"regularMarketPrice": 99.5}
    )
    payload = client.chain("AAPL", EXPIRY_ISO)
    assert isinstance(payload, YahooChainPayload)
    assert payload.calls == [{"strike": 100.0, "bid": 1.0, "ask": 1.2}]
    assert payload.puts is None  # None stays None — distinct from an empty frame
    assert payload.underlying == {"regularMarketPrice": 99.5}

    # Duck-typed iterable (no to_dict) takes the fallback path; junk rows are
    # skipped, every Mapping row survives cleaning.
    script.chains["2027-02-19"] = ChainScript(
        calls=BrokenFrame([rows[0], "junk", 42, {"strike": 105.0}]), puts=[], underlying=None
    )
    payload = client.chain("AAPL", "2027-02-19")
    assert payload.calls == [
        {"strike": 100.0, "bid": 1.0, "ask": 1.2},
        {"strike": 105.0},
    ]  # "junk" and 42 never reached the output
    assert payload.puts == []
    assert payload.underlying is None

    # A non-Mapping underlying never leaks through.
    script.chains["2027-03-19"] = ChainScript(calls=rows, puts=rows, underlying=["junk"])
    payload = client.chain("AAPL", "2027-03-19")
    assert payload.underlying is None
    assert payload.calls == rows  # plain rows clean to themselves


def test_clean_value_matrix_through_the_real_client(monkeypatch) -> None:
    """``_frame_rows`` cleaning: NaN/inf -> None, timestamps -> ISO UTC, scalars unwrapped."""
    script = YFScript()
    install_fake_yfinance(monkeypatch, script)
    client = make_client()

    naive = datetime(2026, 12, 30, 15, 4, 5)  # assumed UTC when naive (§9.5)
    aware_plus2 = datetime(2026, 12, 30, 15, 4, 5, tzinfo=timezone(timedelta(hours=2)))
    row = {
        "strike": float("nan"),
        "bid": float("inf"),
        "ask": -float("inf"),
        "lastPrice": 1.5,
        "volume": PyScalar(12),
        "openInterest": " 777 ",
        "impliedVolatility": PyScalar(0.42),
        "inTheMoney": True,
        "contractSize": "  REGULAR ",
        "currency": "   ",
        "lastTradeDate": naive,
        "lastTradeDateTz": aware_plus2,
        "notes": Decimal("1.5"),
        "scalarNull": PyScalar(None),
        "boolScalar": PyScalar(True),
    }
    script.chains[EXPIRY_ISO] = ChainScript(calls=[row], puts=[], underlying={})
    payload = client.chain("AAPL", EXPIRY_ISO)
    cleaned = payload.calls[0]

    assert cleaned["strike"] is None  # NaN is missing, not a number
    assert cleaned["bid"] is None and cleaned["ask"] is None  # inf is not a price
    assert cleaned["lastPrice"] == 1.5
    assert cleaned["volume"] == 12 and isinstance(cleaned["volume"], int)  # .item() unwrapped
    assert cleaned["openInterest"] == "777"  # strings are stripped, not parsed here
    assert cleaned["impliedVolatility"] == pytest.approx(0.42)
    assert cleaned["inTheMoney"] is True  # bools pass through untouched
    assert cleaned["contractSize"] == "REGULAR"
    assert cleaned["currency"] is None  # whitespace-only -> None
    assert cleaned["lastTradeDate"] == "2026-12-30T15:04:05+00:00"  # naive -> UTC
    assert cleaned["lastTradeDateTz"] == "2026-12-30T13:04:05+00:00"  # +02:00 -> UTC
    assert cleaned["notes"] == "1.5"  # unprobeable types degrade to str
    assert cleaned["scalarNull"] is None
    assert cleaned["boolScalar"] is True


# --------------------------------------------------------------------------- #
# The translation table (§6.3 yahoo row) — exercised through expirations()
# --------------------------------------------------------------------------- #
def _translated(monkeypatch, error: BaseException) -> OptionsProviderError:
    """Raise ``error`` from Ticker.options and return the translated contract error."""
    script = YFScript(errors={("expirations", "AAPL"): error})
    install_fake_yfinance(monkeypatch, script)
    client = make_client()
    with pytest.raises(OptionsProviderError) as excinfo:
        client.expirations("AAPL")
    return excinfo.value


@pytest.mark.parametrize(
    "upstream",
    [
        _CxConnectionError("conn refused"),
        _CxConnectTimeout("connect timeout"),
        _CxReadTimeout("read timeout"),
        _CxSSLError("handshake failed"),
        _CxChunkedEncodingError("chunked encoding broken"),
        _CxRemoteDisconnected("peer closed"),
        OSError("connection reset by peer"),  # curl_cffi-less fallback branch
    ],
)
def test_network_family_translates_to_code_network(monkeypatch, upstream) -> None:
    error = _translated(monkeypatch, upstream)
    assert error.code == CODE_NETWORK
    assert error.provider_id == "yahoo"
    assert error.retryable is True  # NETWORK is in RETRYABLE_CODES
    assert str(upstream) in error.detail  # sanitised excerpt kept for logs


def test_curl_cffi_absent_still_maps_oserror_to_network(monkeypatch) -> None:
    # Block the discovery import entirely: _net_types becomes () and the
    # OSError branch must carry the mapping on its own.
    script = YFScript(errors={("expirations", "AAPL"): OSError("network down")})
    install_fake_yfinance(monkeypatch, script)
    for name in ("curl_cffi", "curl_cffi.requests", "curl_cffi.requests.exceptions"):
        monkeypatch.setitem(sys.modules, name, None)
    client = make_client()
    assert client._network_exception_types() == ()
    with pytest.raises(OptionsProviderError) as excinfo:
        client.expirations("AAPL")
    assert excinfo.value.code == CODE_NETWORK


def test_rate_limit_translates_and_detail_is_redacted(monkeypatch) -> None:
    error = _translated(
        monkeypatch, _YFRateLimitError("429 for AAPL token=secretvalue Bearer abc123")
    )
    assert error.code == CODE_RATE_LIMITED
    assert error.retryable is True
    assert error.provider_id == "yahoo"
    assert "secretvalue" not in error.detail
    assert "abc123" not in error.detail
    assert "token=***" in error.detail
    assert "Bearer ***" in error.detail


@pytest.mark.parametrize(
    ("message", "expected_code"),
    [
        ("Empty ticker string provided", CODE_INVALID_TICKER),
        ("Expiration 2020-01-17 cannot be found", CODE_UNKNOWN_EXPIRY),
    ],
)
def test_value_error_variants_translate(monkeypatch, message, expected_code) -> None:
    error = _translated(monkeypatch, ValueError(message))
    assert error.code == expected_code
    assert error.user_message == USER_MESSAGES[expected_code]


def test_unmatched_value_error_falls_through_to_generic_protocol(monkeypatch) -> None:
    error = _translated(monkeypatch, ValueError("bad expiration date"))  # near-miss wording
    assert error.code == CODE_PROTOCOL
    assert "ValueError" in error.message


@pytest.mark.parametrize("upstream", [KeyError("strike"), TypeError("bad row")])
def test_keyerror_and_typeerror_translate_to_protocol(monkeypatch, upstream) -> None:
    error = _translated(monkeypatch, upstream)
    assert error.code == CODE_PROTOCOL
    assert error.message.startswith("Unexpected Yahoo response.")


def test_unknown_exception_names_its_type_in_the_generic_protocol(monkeypatch) -> None:
    error = _translated(monkeypatch, RuntimeError("boom"))
    assert error.code == CODE_PROTOCOL
    assert "RuntimeError" in error.message
    assert error.detail == "boom"


def test_detail_is_capped_at_240_chars(monkeypatch) -> None:
    error = _translated(monkeypatch, _YFDataException("x" * 400))
    assert len(error.detail) <= 241  # 240 chars + ellipsis
    assert error.detail.endswith("…")


# --------------------------------------------------------------------------- #
# Provider level: availability, local gates, ladder and retry through the
# real client (raw upstream exceptions -> translation -> provider behaviour)
# --------------------------------------------------------------------------- #
def test_availability_follows_config_and_dependency_presence(monkeypatch) -> None:
    script = YFScript()
    install_fake_yfinance(monkeypatch, script)

    # Injected client => available without probing find_spec (§9.2).
    injected = make_provider(client=YFinanceClient())
    assert injected.is_available() == (True, None)

    # Real client, fake yfinance discoverable via find_spec => available.
    discovered = make_provider()  # client=None -> real YFinanceClient, not injected
    assert discovered.is_available() == (True, None)

    # Hidden dependency => unavailable with the frozen reason string.
    # (Simulated by making find_spec itself report absence: a ``None`` entry in
    # sys.modules is *not* reliable here — find_spec can still resolve the real
    # installed package through meta_path.)
    real_find_spec = importlib.util.find_spec

    def find_spec_hiding_yfinance(name, *args, **kwargs):
        if name == "yfinance":
            raise ModuleNotFoundError("No module named 'yfinance'", name=name)
        return real_find_spec(name, *args, **kwargs)

    monkeypatch.setattr(importlib.util, "find_spec", find_spec_hiding_yfinance)
    hidden = make_provider()
    assert hidden.is_available() == (False, YahooFinanceProvider.REASON_MISSING_DEPENDENCY)

    # Config switch wins over everything.
    disabled = make_provider(yahoo_enabled=False)
    assert disabled.is_available() == (False, YahooFinanceProvider.REASON_DISABLED)
    assert script.built == []  # availability never talks to the client


def test_invalid_ticker_is_rejected_locally_with_zero_client_calls(monkeypatch) -> None:
    script = YFScript(expirations=(EXPIRY_ISO,))
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider()

    for bad in ("bad ticker!!", "", "   ", 123, None, "TOOLONGTICKER13"):
        with pytest.raises(OptionsProviderError) as excinfo:
            provider.get_chain(bad, EXPIRY)
        assert excinfo.value.code == CODE_INVALID_TICKER
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("no dollars!")
    assert excinfo.value.code == CODE_INVALID_TICKER

    assert script.built == []  # normalization precedes every byte of I/O
    assert script.calls == []


def test_rate_limit_ladder_runs_through_the_real_translation(monkeypatch) -> None:
    clock = FakeClock(1000.0)
    script = YFScript(
        errors={("expirations", "AAPL"): _YFRateLimitError("429 Too Many Requests")}
    )
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider(clock=clock)

    # First hit: ladder step 0 -> 30 s block; the error carries the effective wait.
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    first = excinfo.value
    assert first.code == CODE_RATE_LIMITED
    assert first.retry_after == pytest.approx(30.0)
    assert first.retryable is True
    assert script.built == ["AAPL"]

    # Impatient re-click: fails fast, never extends the block, never hits yfinance.
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.retry_after == pytest.approx(30.0)
    assert script.built == ["AAPL"]

    # After the block expires: next hit escalates the ladder to 60 s.
    clock.advance(31.0)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.retry_after == pytest.approx(60.0)
    assert script.built == ["AAPL", "AAPL"]

    # clear_cache drops data but deliberately NOT the block (§9.7).
    provider.clear_cache()
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.code == CODE_RATE_LIMITED
    assert script.built == ["AAPL", "AAPL"]


def test_network_error_gets_exactly_one_retry_then_raises(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(
        yahoo_provider_mod, "time", SimpleNamespace(sleep=sleeps.append)
    )  # module-scoped shadow: no real waiting
    script = YFScript(
        errors={("expirations", "AAPL"): [_CxConnectionError("flaky"), _CxConnectionError("down")]}
    )
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider()

    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.code == CODE_NETWORK
    assert sleeps == [1.0]  # one immediate retry after 1 s (§9.6)
    assert script.built == ["AAPL", "AAPL"]  # fresh Ticker per attempt


def test_network_error_recovers_on_the_retry(monkeypatch) -> None:
    sleeps: list[float] = []
    monkeypatch.setattr(yahoo_provider_mod, "time", SimpleNamespace(sleep=sleeps.append))
    script = YFScript(
        expirations=(EXPIRY_ISO,),
        errors={("expirations", "AAPL"): [_CxConnectionError("flaky")]},  # fails once only
    )
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider()

    assert provider.list_expirations("AAPL") == (EXPIRY,)
    assert sleeps == [1.0]
    assert len(script.built) == 2


def test_empty_expirations_classify_via_info_unknown_vs_no_options(monkeypatch) -> None:
    script = YFScript(expirations=())
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider()

    # Empty options + empty info -> UNKNOWN_TICKER (one cached info call disambiguates).
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("ZZZZNOPE99")
    assert excinfo.value.code == CODE_UNKNOWN_TICKER
    assert ("info", "ZZZZNOPE99") in script.calls

    # A real security with no options leg -> NO_OPTIONS.
    script.infos["FUND"] = {"quoteType": "ETF", "shortName": "Some Fund"}
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("FUND")
    assert excinfo.value.code == CODE_NO_OPTIONS


def test_empty_chain_payloads_are_retryable_empty_chains(monkeypatch) -> None:
    script = YFScript(expirations=(EXPIRY_ISO,))
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider()

    for spec in (
        ChainScript(calls=None, puts=None, underlying=None),  # Options(calls=None, ...)
        ChainScript(calls=[], puts=[], underlying={}),  # empty frames
        ChainScript(calls=[{"strike": float("nan")}], puts=[], underlying={}),  # all skipped
    ):
        script.chains[EXPIRY_ISO] = spec
        provider.clear_cache()
        with pytest.raises(OptionsProviderError) as excinfo:
            provider.get_chain("AAPL", EXPIRY)
        assert excinfo.value.code == CODE_EMPTY_CHAIN
        assert excinfo.value.retryable is True


def test_transient_failure_attaches_the_stale_chain_real_stack(monkeypatch) -> None:
    """§9.4 step 8 through the real client: expired-but-retained cache + NETWORK -> .stale."""
    monkeypatch.setattr(yahoo_provider_mod, "time", SimpleNamespace(sleep=lambda _s: None))
    clock = FakeClock(1000.0)
    fixture = load_fixture("chain_intraday.json")
    script = YFScript(
        expirations=(EXPIRY_ISO,),
        chains={
            EXPIRY_ISO: ChainScript(
                calls=copy.deepcopy(fixture["calls"]),
                puts=copy.deepcopy(fixture["puts"]),
                underlying=copy.deepcopy(fixture["underlying"]),
            )
        },
    )
    install_fake_yfinance(monkeypatch, script)
    provider = make_provider(
        clock=clock, yahoo_chain_ttl_seconds=5.0, yahoo_expirations_ttl_seconds=5.0
    )

    good = provider.get_chain("AAPL", EXPIRY)
    assert good.source == "yahoo"

    # The gateway starts refusing; the caches expire but are retained.
    script.errors[("chain", "AAPL", EXPIRY_ISO)] = _CxConnectionError("gateway gone")
    clock.advance(6.0)

    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AAPL", EXPIRY)
    error = excinfo.value
    assert error.code == CODE_NETWORK
    assert error.stale == good.with_flags("STALE")
    assert "STALE" in error.stale.flags
    assert error.stale.calls == good.calls  # the last-known-good contracts survive


# --------------------------------------------------------------------------- #
# Parity: real client + provider  ==  seam double + provider  (recorded fixture)
# --------------------------------------------------------------------------- #
def test_real_client_stack_matches_the_seam_path_on_recorded_data(monkeypatch) -> None:
    """The YahooClient seam may stand in for tests — but it must not *differ*.

    Same recorded rows feed both stacks (including a NaN-bid mutation applied
    identically to both); the normalized :class:`OptionsChain` outputs must be
    equal modulo the wall-clock ``as_of`` stamp.
    """
    fixture = load_fixture("chain_intraday.json")
    calls_rows = copy.deepcopy(fixture["calls"])
    puts_rows = copy.deepcopy(fixture["puts"])
    underlying = copy.deepcopy(fixture["underlying"])
    calls_rows[0]["bid"] = float("nan")  # exercise NaN convergence on both paths

    clock = FakeClock(1000.0)

    # Path A: the real YFinanceClient over the fake yfinance module.
    script = YFScript(
        expirations=(EXPIRY_ISO,),
        chains={
            EXPIRY_ISO: ChainScript(
                calls=_Frame(calls_rows),  # to_dict('records') branch
                puts=puts_rows,  # bare list -> duck-typed fallback branch
                underlying=underlying,
            )
        },
    )
    install_fake_yfinance(monkeypatch, script)
    provider_real = make_provider(clock=clock)

    # Path B: the seam-tested path (scripted YahooClient double).
    seam_client = FakeYahooClient(
        expirations=(EXPIRY_ISO,),
        chains={EXPIRY_ISO: YahooChainPayload(calls=calls_rows, puts=puts_rows, underlying=underlying)},
    )
    provider_seam = make_provider(client=seam_client, clock=clock)

    chain_real = provider_real.get_chain("AAPL", EXPIRY)
    chain_seam = provider_seam.get_chain("AAPL", EXPIRY)

    assert isinstance(chain_real, OptionsChain)
    assert replace(chain_real, as_of=None) == replace(chain_seam, as_of=None)

    # Spot-checks that pin the semantics both paths share (date-safe assertions only).
    assert chain_real.source == "yahoo"
    assert [record.strike for record in chain_real.calls] == [200.0, 205.0]
    assert [record.strike for record in chain_real.puts] == [200.0]
    assert chain_real.underlying_price == pytest.approx(201.0)
    assert chain_real.flags == ()  # quoted rows exist; marketState REGULAR

    nan_bid_call = chain_real.calls[0]
    assert nan_bid_call.bid is None  # NaN converged to missing on both paths
    assert "NO_QUOTE" in nan_bid_call.flags
    assert "OI_MISSING" in nan_bid_call.flags  # openInterest null
    assert nan_bid_call.quote_state == "UNRESOLVED"  # unquoted under REGULAR session

    quoted_call = chain_real.calls[1]
    assert quoted_call.contract_symbol == "AAPL270115C00205000"  # format_osi fallback
    assert quoted_call.mark == pytest.approx(0.95)  # (0.9 + 1.0) / 2
    assert quoted_call.iv == pytest.approx(42.0)  # 0.42 fraction -> percent points
    assert quoted_call.quote_state == "DELAYED"
