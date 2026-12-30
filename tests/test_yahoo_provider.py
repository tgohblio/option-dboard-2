"""YahooFinanceProvider against a fake YahooClient (§9, §13.1).

Every test is offline: the real ``YFinanceClient`` is never instantiated by the
data-path tests (a scripted double implements the frozen ``YahooClient``
protocol), and pacing is disabled via ``yahoo_min_interval_seconds=0`` except
where pacing itself is measured.
"""

from __future__ import annotations

import copy
import importlib.util
import json
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest

from otp_tracker.providers.config import ProviderConfig
from otp_tracker.providers.errors import (
    CODE_EMPTY_CHAIN,
    CODE_INVALID_TICKER,
    CODE_NETWORK,
    CODE_NO_OPTIONS,
    CODE_RATE_LIMITED,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_TICKER,
    OptionsProviderError,
)
from otp_tracker.providers.yahoo_provider import (
    YahooChainPayload,
    YahooFinanceProvider,
)

FIXTURES = Path(__file__).parent / "fixtures" / "yahoo"
EXPIRY = date(2027, 1, 15)
EXPIRY_ISO = "2027-01-15"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def payload_from(fixture_name: str) -> YahooChainPayload:
    data = load_fixture(fixture_name)
    return YahooChainPayload(
        calls=data["calls"], puts=data["puts"], underlying=data["underlying"]
    )


class FakeYahooClient:
    """Scripted ``YahooClient`` double; records every call."""

    def __init__(self, *, expirations=(), chains=None, infos=None, errors=None):
        self.expirations_value = tuple(expirations)
        self.chains: dict[str, YahooChainPayload] = dict(chains or {})
        self.infos: dict[str, dict] = dict(infos or {})
        #: keys ("expirations"|"chain"|"info", ticker[, expiry_iso]) -> exception.
        self.errors: dict[tuple, BaseException] = dict(errors or {})
        self.calls: list[tuple] = []

    def _error(self, *keys):
        for key in keys:
            error = self.errors.get(key)
            if error is not None:
                return error
        return None

    def expirations(self, ticker: str):
        self.calls.append(("expirations", ticker))
        error = self._error(("expirations", ticker), ("expirations", None))
        if error is not None:
            raise error
        return self.expirations_value

    def chain(self, ticker: str, expiry_iso: str):
        self.calls.append(("chain", ticker, expiry_iso))
        error = self._error(
            ("chain", ticker, expiry_iso), ("chain", ticker, None), ("chain", None, None)
        )
        if error is not None:
            raise error
        payload = self.chains.get(expiry_iso)
        if payload is None:
            raise AssertionError(f"unscripted chain call for {expiry_iso!r}")
        return payload

    def info(self, ticker: str):
        self.calls.append(("info", ticker))
        error = self._error(("info", ticker), ("info", None))
        if error is not None:
            raise error
        return self.infos.get(ticker, {})

    def call_count(self, method: str) -> int:
        return sum(1 for call in self.calls if call[0] == method)


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def make_provider(client, *, clock=None, **config_overrides) -> YahooFinanceProvider:
    defaults = {"yahoo_min_interval_seconds": 0.0}  # pacing off unless measured
    defaults.update(config_overrides)
    config = ProviderConfig(**defaults)
    return YahooFinanceProvider(client=client, config=config, clock=clock or time.monotonic)


def rate_limited(retry_after: float | None = None) -> OptionsProviderError:
    return OptionsProviderError(
        "Too Many Requests.", code=CODE_RATE_LIMITED, provider_id="yahoo",
        retry_after=retry_after,
    )


# ------------------------------------------------------------------ availability
def test_availability_disabled_config() -> None:
    client = FakeYahooClient()
    provider = make_provider(client, yahoo_enabled=False)
    assert provider.is_available() == (False, YahooFinanceProvider.REASON_DISABLED)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.code == CODE_UNAVAILABLE


def test_availability_injected_client_needs_no_dependency() -> None:
    provider = make_provider(FakeYahooClient())
    assert provider.is_available() == (True, None)


def test_availability_without_client_mirrors_find_spec() -> None:
    installed = importlib.util.find_spec("yfinance") is not None
    provider = YahooFinanceProvider(config=ProviderConfig(yahoo_min_interval_seconds=0.0))
    available, reason = provider.is_available()
    assert available is installed
    if not installed:
        assert reason == YahooFinanceProvider.REASON_MISSING_DEPENDENCY


def test_invalid_ticker_never_touches_the_client() -> None:
    client = FakeYahooClient(expirations=(EXPIRY_ISO,))
    provider = make_provider(client)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("bad ticker")
    assert excinfo.value.code == CODE_INVALID_TICKER
    with pytest.raises(OptionsProviderError):
        provider.get_chain("", EXPIRY)
    assert client.calls == []


# ------------------------------------------------------------- pre-open fixture
def test_preopen_fixture_applies_sentinel_rules() -> None:
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_preopen.json")}
    )
    chain = make_provider(client).get_chain("AAPL", EXPIRY)

    assert chain.underlying == "AAPL"
    assert chain.source == "yahoo"
    assert chain.as_of is not None and chain.as_of.tzinfo is not None
    assert chain.underlying_price == pytest.approx(187.42)
    assert chain.underlying_price_time == datetime.fromtimestamp(
        1795842000, tz=timezone.utc
    )
    assert "UNQUOTED_CHAIN" in chain.flags
    assert "MARKET_CLOSED" in chain.flags  # marketState PRE

    for record in chain.rows():
        # bid==ask==0.0 placeholders are missing, never $0.00.
        assert record.bid is None and record.ask is None and record.mark is None
        assert record.iv is None  # sentinels rejected on unquoted rows
        assert "NO_QUOTE" in record.flags
        assert "IV_PLACEHOLDER" in record.flags
        assert record.quote_state == "UNRESOLVED"  # never LIVE, unquoted -> UNRESOLVED
        assert record.multiplier == 100
        assert record.currency == "USD"
        assert record.contract_symbol  # copied from contractSymbol

    # lastPrice maps to `last` (it is a last trade, never a mark) — even the
    # penny wing prints.
    deep_itm = next(r for r in chain.calls if r.strike == 5.0)
    assert deep_itm.last == pytest.approx(0.01)
    assert deep_itm.mark is None

    # STALE_TRADE follows the rule, whenever the suite runs.
    stale_call = next(r for r in chain.calls if r.strike == 300.0)
    expected_stale = (
        stale_call.last_trade_at is not None
        and (chain.as_of - stale_call.last_trade_at) > timedelta(days=5)
    )
    assert ("STALE_TRADE" in stale_call.flags) is expected_stale

    # OI handling per row.
    assert deep_itm.open_interest == 1234
    far_otm = next(r for r in chain.calls if r.strike == 300.0)
    assert far_otm.open_interest is None
    assert "OI_MISSING" in far_otm.flags


# -------------------------------------------------------------- intraday fixture
def test_intraday_fixture_maps_quoted_rows() -> None:
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_intraday.json")}
    )
    chain = make_provider(client).get_chain("AAPL", EXPIRY)

    assert "MARKET_CLOSED" not in chain.flags  # REGULAR session
    assert "UNQUOTED_CHAIN" not in chain.flags
    assert chain.underlying_price == pytest.approx(201.0)

    call200 = next(r for r in chain.calls if r.strike == 200.0)
    assert call200.bid == pytest.approx(1.2) and call200.ask == pytest.approx(1.3)
    assert call200.mark == pytest.approx(1.25)  # midpoint, never lastPrice
    assert call200.last == pytest.approx(1.25)
    assert call200.iv == pytest.approx(25.0)  # 0.25 fraction -> percent points
    assert call200.volume == 12
    assert call200.open_interest is None and "OI_MISSING" in call200.flags
    assert call200.in_the_money is False
    assert call200.quote_state == "DELAYED"  # REGULAR + quoted; never LIVE
    assert "NO_QUOTE" not in call200.flags
    assert "IV_PLACEHOLDER" not in call200.flags
    assert call200.contract_symbol == "AAPL270115C000200000"

    # Blank contractSymbol falls back to the OCC formatter.
    call205 = next(r for r in chain.calls if r.strike == 205.0)
    assert call205.contract_symbol == "AAPL270115C00205000"
    assert call205.iv == pytest.approx(42.0)
    assert call205.volume is None
    assert call205.open_interest == 321

    put200 = next(r for r in chain.puts if r.strike == 200.0)
    assert put200.mark == pytest.approx(12.2)
    assert put200.in_the_money is True  # 200 strike under a 201 underlying
    assert put200.right == "PUT"

    # Strike ordering per side is guaranteed by the provider.
    assert [r.strike for r in chain.calls] == sorted(r.strike for r in chain.calls)
    assert chain.strikes == (200.0, 205.0)


def test_non_standard_contract_size_is_flagged_not_parsed() -> None:
    data = copy.deepcopy(load_fixture("chain_intraday.json"))
    data["calls"][0]["contractSize"] = "ADJUSTED"
    payload = YahooChainPayload(calls=data["calls"], puts=data["puts"], underlying=data["underlying"])
    client = FakeYahooClient(expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload})
    chain = make_provider(client).get_chain("AAPL", EXPIRY)
    special = next(r for r in chain.calls if r.strike == 200.0)
    assert special.multiplier == 100  # classification string, never a number
    assert "NON_STANDARD_CONTRACT_SIZE" in special.flags


# ----------------------------------------------------------------- empty chains
def test_calls_none_payload_is_an_empty_chain() -> None:
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_empty.json")}
    )
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(client).get_chain("AAPL", EXPIRY)
    assert excinfo.value.code == CODE_EMPTY_CHAIN
    assert excinfo.value.retryable is True


def test_both_frames_empty_is_an_empty_chain() -> None:
    payload = YahooChainPayload(calls=[], puts=[], underlying=None)
    client = FakeYahooClient(expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload})
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(client).get_chain("AAPL", EXPIRY)
    assert excinfo.value.code == CODE_EMPTY_CHAIN


def test_all_rows_skipped_is_an_empty_chain() -> None:
    bad_rows = [{"strike": None}, {"strike": -1.0}, {"strike": 0.0}, {"nope": 1}]
    payload = YahooChainPayload(calls=bad_rows, puts=bad_rows, underlying=None)
    client = FakeYahooClient(expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload})
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(client).get_chain("AAPL", EXPIRY)
    assert excinfo.value.code == CODE_EMPTY_CHAIN
    assert excinfo.value.retryable is True


# ------------------------------------------- unknown ticker vs no options (.info)
def test_empty_expirations_with_unknown_info_raises_unknown_ticker() -> None:
    client = FakeYahooClient(
        expirations=(), infos={"TWTR": load_fixture("info_unknown.json")}
    )
    provider = make_provider(client)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("TWTR")
    assert excinfo.value.code == CODE_UNKNOWN_TICKER
    assert client.call_count("info") == 1

    # The .info verdict is cached (TTL 3600 s): a repeat does not refetch it.
    with pytest.raises(OptionsProviderError):
        provider.list_expirations("TWTR")
    assert client.call_count("info") == 1
    assert client.call_count("expirations") == 2


def test_empty_expirations_with_real_info_raises_no_options() -> None:
    client = FakeYahooClient(
        expirations=(), infos={"VFIAX": load_fixture("info_mutualfund.json")}
    )
    with pytest.raises(OptionsProviderError) as excinfo:
        make_provider(client).list_expirations("VFIAX")
    assert excinfo.value.code == CODE_NO_OPTIONS


def test_info_is_never_called_for_a_healthy_ticker() -> None:
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_intraday.json")}
    )
    provider = make_provider(client)
    provider.list_expirations("AAPL")
    provider.get_chain("AAPL", EXPIRY)
    assert client.call_count("info") == 0


# ------------------------------------------------------------------- expirations
def test_unlisted_expiry_never_reaches_the_chain_call() -> None:
    client = FakeYahooClient(expirations=(EXPIRY_ISO,))
    provider = make_provider(client)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AAPL", date(2027, 6, 18))
    assert excinfo.value.code == CODE_UNKNOWN_EXPIRY
    assert "2027-06-18" in excinfo.value.message
    assert client.call_count("chain") == 0


def test_string_expiry_and_ticker_are_coerced() -> None:
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_intraday.json")}
    )
    chain = make_provider(client).get_chain(" aapl ", EXPIRY_ISO)
    assert chain.underlying == "AAPL"
    assert client.calls[0] == ("expirations", "AAPL")
    assert client.calls[1] == ("chain", "AAPL", EXPIRY_ISO)


# ------------------------------------------------------------------------ cache
def test_cache_hit_is_tagged_cached_and_ttl_forces_refetch() -> None:
    clock = FakeClock()
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_intraday.json")}
    )
    provider = make_provider(
        client, clock=clock, yahoo_chain_ttl_seconds=5.0, yahoo_expirations_ttl_seconds=5.0
    )

    first = provider.get_chain("AAPL", EXPIRY)
    assert "CACHED" not in first.flags
    assert client.call_count("chain") == 1

    clock.advance(6.0)  # both TTLs expired -> refetch, then re-cache
    second = provider.get_chain("AAPL", EXPIRY)
    assert client.call_count("chain") == 2
    assert "CACHED" not in second.flags

    third = provider.get_chain("AAPL", EXPIRY)  # fresh again -> free
    assert client.call_count("chain") == 2
    assert "CACHED" in third.flags
    assert all(record.quote_state == "CACHED" for record in third.rows())


# --------------------------------------------------------------- rate limiting
def test_429_ladder_blocks_without_extra_client_calls() -> None:
    clock = FakeClock()
    client = FakeYahooClient(expirations=("stale-data",))
    client.errors[("expirations", None)] = rate_limited()
    provider = make_provider(client, clock=clock)

    # First hit: ladder base 30 s, reported as retry_after.
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    first = excinfo.value
    assert first.code == CODE_RATE_LIMITED
    assert first.retry_after == pytest.approx(30.0)
    assert first.retryable is True
    assert client.call_count("expirations") == 1

    # Impatient re-click inside the block: instant raise, zero client calls.
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.code == CODE_RATE_LIMITED
    assert excinfo.value.retry_after == pytest.approx(30.0)  # unchanged remaining
    assert client.call_count("expirations") == 1

    # After the block: consecutive hits double (60, then 120).
    clock.advance(31.0)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.retry_after == pytest.approx(60.0)
    assert client.call_count("expirations") == 2

    clock.advance(61.0)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.retry_after == pytest.approx(120.0)
    assert client.call_count("expirations") == 3

    # A successful call resets the ladder to 30 s.
    del client.errors[("expirations", None)]
    client.expirations_value = (EXPIRY_ISO,)
    clock.advance(121.0)
    assert provider.list_expirations("AAPL") == (EXPIRY,)
    assert client.call_count("expirations") == 4

    # Fresh ticker (no cache entry) meets the 429 again: back to the base step.
    client.errors[("expirations", None)] = rate_limited()
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("MSFT")
    assert excinfo.value.retry_after == pytest.approx(30.0)
    assert client.call_count("expirations") == 5


def test_server_hint_longer_than_the_ladder_wins() -> None:
    clock = FakeClock()
    client = FakeYahooClient()
    client.errors[("expirations", None)] = rate_limited(retry_after=300.0)
    provider = make_provider(client, clock=clock)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.retry_after == pytest.approx(300.0)


def test_network_failure_retries_once_then_succeeds() -> None:
    class FlakyClient(FakeYahooClient):
        def __init__(self, **kwargs):
            super().__init__(**kwargs)
            self.network_failures = 1

        def expirations(self, ticker):
            self.calls.append(("expirations", ticker))
            if self.network_failures > 0:
                self.network_failures -= 1
                raise OptionsProviderError(
                    "dns blowup", code=CODE_NETWORK, provider_id="yahoo"
                )
            return self.expirations_value

    client = FlakyClient(expirations=(EXPIRY_ISO,))
    provider = make_provider(client)
    started = time.monotonic()
    assert provider.list_expirations("AAPL") == (EXPIRY,)
    elapsed = time.monotonic() - started
    assert client.call_count("expirations") == 2  # one retry, exactly
    assert elapsed >= 0.9  # the single transient retry waits ~1 s


def test_network_failure_raises_after_one_retry() -> None:
    client = FakeYahooClient()
    client.errors[("expirations", None)] = OptionsProviderError(
        "down", code=CODE_NETWORK, provider_id="yahoo"
    )
    provider = make_provider(client)
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.code == CODE_NETWORK
    assert excinfo.value.retryable is True
    assert client.call_count("expirations") == 2  # initial + one retry, no more


# ------------------------------------------------------------------ stale chain
def test_transient_failure_attaches_the_stale_chain() -> None:
    clock = FakeClock()
    client = FakeYahooClient(
        expirations=(EXPIRY_ISO,), chains={EXPIRY_ISO: payload_from("chain_intraday.json")}
    )
    provider = make_provider(
        client, clock=clock, yahoo_chain_ttl_seconds=5.0, yahoo_expirations_ttl_seconds=5.0
    )
    good = provider.get_chain("AAPL", EXPIRY)
    assert good.is_empty is False

    clock.advance(6.0)  # expire the caches
    client.errors[("chain", "AAPL", EXPIRY_ISO)] = rate_limited()
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.get_chain("AAPL", EXPIRY)
    error = excinfo.value
    assert error.code == CODE_RATE_LIMITED
    assert error.stale is not None
    assert "STALE" in error.stale.flags
    assert error.stale.underlying == "AAPL"
    assert error.stale.source == "yahoo"
    assert len(error.stale.rows()) == len(good.rows())


def test_clear_cache_keeps_the_rate_limit_block() -> None:
    clock = FakeClock()
    client = FakeYahooClient()
    client.errors[("expirations", None)] = rate_limited()
    provider = make_provider(client, clock=clock)
    with pytest.raises(OptionsProviderError):
        provider.list_expirations("AAPL")
    provider.clear_cache()  # §9.7: empties data, does NOT reset the ladder/block
    with pytest.raises(OptionsProviderError) as excinfo:
        provider.list_expirations("AAPL")
    assert excinfo.value.code == CODE_RATE_LIMITED
    assert client.call_count("expirations") == 1  # still blocked, no new call


# ---------------------------------------------------------------------- pacing
def test_pacing_reserves_the_configured_interval() -> None:
    client = FakeYahooClient(expirations=(EXPIRY_ISO,))
    provider = make_provider(client, yahoo_min_interval_seconds=0.05)
    started = time.monotonic()
    for symbol in ("AAA", "BBB", "CCC"):  # distinct tickers defeat the cache
        provider.list_expirations(symbol)
    elapsed = time.monotonic() - started
    # Three calls => at least two paced gaps of 0.05 s (loose lower bound).
    assert elapsed >= 0.09
    assert client.call_count("expirations") == 3