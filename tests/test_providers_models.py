"""Normalized chain model, ticker/expiry coercion, error contract (§4, §6, §4.3).

All offline: no network, no yfinance, no IB gateway.  The import-purity test
runs a subprocess so it cannot be polluted by other tests importing flet.
"""

from __future__ import annotations

import subprocess
import sys
from datetime import date, datetime
from pathlib import Path

import pytest

from otp_tracker import symbology
from otp_tracker.providers import (
    CHAIN_FLAGS,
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
    RECORD_FLAGS,
    USER_MESSAGES,
    OptionQuoteRecord,
    OptionsChain,
    OptionsProviderError,
    ProviderInfo,
    coerce_expiry,
    normalize_ticker,
)

SRC = str(Path(__file__).resolve().parents[1] / "src")

ALL_CODES = (
    CODE_INVALID_TICKER,
    CODE_UNKNOWN_TICKER,
    CODE_NO_OPTIONS,
    CODE_UNKNOWN_EXPIRY,
    CODE_EMPTY_CHAIN,
    CODE_RATE_LIMITED,
    CODE_NETWORK,
    CODE_NOT_AUTHENTICATED,
    CODE_FORBIDDEN,
    CODE_PROTOCOL,
    CODE_UNAVAILABLE,
    CODE_UNSUPPORTED,
    CODE_UNKNOWN_PROVIDER,
)


def make_record(**overrides) -> OptionQuoteRecord:
    base = dict(
        contract_symbol="AMD220715C00085000",
        underlying="AMD",
        expiry=date(2022, 7, 15),
        right="CALL",
        strike=85.0,
        bid=0.48,
        ask=0.54,
        source="ib",
    )
    base.update(overrides)
    return OptionQuoteRecord(**base)


# ------------------------------------------------------------- normalize_ticker
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (" aapl ", "AAPL"),
        ("brk-b", "BRK-B"),
        ("^spx", "^SPX"),
        ("000001.ss", "000001.SS"),
        ("A", "A"),
        ("abcdefghijkl", "ABCDEFGHIJKL"),  # exactly 12 chars is fine
    ],
)
def test_normalize_ticker_accepts_and_upper_cases(raw: str, expected: str) -> None:
    assert normalize_ticker(raw) == expected


@pytest.mark.parametrize(
    "raw",
    ["", "   ", "bad ticker", "aapl!", "abcdefghijklm", "$SPY", None, 123, object()],
)
def test_normalize_ticker_rejects_malformed(raw) -> None:
    with pytest.raises(OptionsProviderError) as excinfo:
        normalize_ticker(raw)
    assert excinfo.value.code == CODE_INVALID_TICKER
    assert excinfo.value.user_message == USER_MESSAGES[CODE_INVALID_TICKER]


# --------------------------------------------------------------- coerce_expiry
def test_coerce_expiry_passes_date_through() -> None:
    assert coerce_expiry(date(2027, 1, 15)) == date(2027, 1, 15)


def test_coerce_expiry_collapses_datetime_to_date() -> None:
    assert coerce_expiry(datetime(2027, 1, 15, 9, 30)) == date(2027, 1, 15)


def test_coerce_expiry_parses_iso_string() -> None:
    assert coerce_expiry("2027-01-15") == date(2027, 1, 15)
    assert coerce_expiry(" 2027-01-15 ") == date(2027, 1, 15)


@pytest.mark.parametrize("raw", [42, None, "next friday", "2027-13-99", "15/01/2027", True])
def test_coerce_expiry_rejects_garbage(raw) -> None:
    with pytest.raises(OptionsProviderError) as excinfo:
        coerce_expiry(raw)
    assert excinfo.value.code == CODE_UNKNOWN_EXPIRY


# ---------------------------------------------------------------- record flags
def test_is_quoted_matrix() -> None:
    assert make_record().is_quoted is True
    assert make_record(bid=None).is_quoted is False
    assert make_record(ask=None).is_quoted is False
    assert make_record(bid=0.0).is_quoted is False
    assert make_record(ask=0.0).is_quoted is False
    assert make_record(bid=-1.0).is_quoted is False


def test_with_cached_marks_quote_state_and_flag_once() -> None:
    record = make_record(quote_state="DELAYED", flags=("NO_QUOTE",))
    cached = record.with_cached()
    assert cached.quote_state == "CACHED"
    assert cached.flags == ("NO_QUOTE", "CACHED")
    twice = cached.with_cached()
    assert twice.flags.count("CACHED") == 1
    assert twice.quote_state == "CACHED"


def test_with_flags_dedupes_and_preserves_order() -> None:
    record = make_record(flags=("OI_MISSING",))
    extended = record.with_flags("NO_QUOTE", "OI_MISSING", "STALE_TRADE")
    assert extended.flags == ("OI_MISSING", "NO_QUOTE", "STALE_TRADE")
    for flag in extended.flags:
        assert flag in RECORD_FLAGS


def test_chain_flag_helpers() -> None:
    chain = _sample_chain()
    flagged = chain.with_flags("UNQUOTED_CHAIN", "UNQUOTED_CHAIN", "PARTIAL")
    assert flagged.flags == ("UNQUOTED_CHAIN", "PARTIAL")

    cached = chain.with_cached()
    assert "CACHED" in cached.flags
    assert all(record.quote_state == "CACHED" for record in cached.rows())


# ------------------------------------------------------------ chain aggregates
def _sample_chain() -> OptionsChain:
    calls = (
        make_record(strike=100.0),
        make_record(strike=90.0),
        make_record(contract_symbol="AMD220715C00095000", strike=95.0),
    )
    puts = (
        make_record(contract_symbol="AMD220715P00110000", right="PUT", strike=110.0),
        make_record(contract_symbol="AMD220715P00080000", right="PUT", strike=80.0),
    )
    return OptionsChain(
        underlying="AMD", expiry=date(2022, 7, 15), calls=calls, puts=puts, source="ib"
    )


def test_chain_strikes_is_sorted_numeric_union() -> None:
    chain = _sample_chain()
    assert chain.strikes == (80.0, 90.0, 95.0, 100.0, 110.0)


def test_chain_rows_are_calls_then_puts() -> None:
    chain = _sample_chain()
    rows = chain.rows()
    assert len(rows) == 5
    assert all(row.right == "CALL" for row in rows[:3])
    assert all(row.right == "PUT" for row in rows[3:])


def test_chain_is_empty() -> None:
    empty = OptionsChain(underlying="AMD", expiry=date(2022, 7, 15), calls=(), puts=())
    assert empty.is_empty is True
    assert empty.strikes == ()
    assert _sample_chain().is_empty is False


def test_chain_flags_vocabulary() -> None:
    for flag in ("CACHED", "STALE", "UNQUOTED_CHAIN", "MARKET_CLOSED", "PARTIAL"):
        assert flag in CHAIN_FLAGS


# ------------------------------------------------------------------ format_osi
def test_format_osi_round_trips_through_parse() -> None:
    expiry = date(2022, 7, 15)
    call = symbology.format_osi("AMD", expiry, "CALL", 85)
    put = symbology.format_osi("amd", expiry, "put", 84.5)
    assert call == "AMD220715C00085000"
    assert put == "AMD220715P00084500"
    assert symbology.parse(call).osi == call
    assert symbology.parse(put).osi == put
    parsed_call = symbology.parse(call)
    assert parsed_call.root == "AMD"
    assert parsed_call.expiry == expiry
    assert parsed_call.right == "CALL"
    assert parsed_call.strike == 85.0


# ------------------------------------------------------- OptionsProviderError
def test_error_str_and_defaults() -> None:
    exc = OptionsProviderError("something broke")
    assert str(exc) == "PROVIDER_ERROR: something broke"
    assert exc.retryable is False
    assert exc.provider_id is None
    assert exc.retry_after is None
    assert exc.detail is None
    assert exc.stale is None


def test_every_code_has_frozen_user_copy() -> None:
    for code in ALL_CODES:
        exc = OptionsProviderError("internal detail", code=code)
        assert exc.user_message == USER_MESSAGES[code]
        assert code in str(exc)


def test_unknown_code_falls_back_to_message() -> None:
    exc = OptionsProviderError("custom text", code="PROVIDER_SOMETHING_NEW")
    assert exc.user_message == "custom text"


@pytest.mark.parametrize(
    ("code", "expected_retryable"),
    [
        (CODE_EMPTY_CHAIN, True),
        (CODE_RATE_LIMITED, True),
        (CODE_NETWORK, True),
        (CODE_UNKNOWN_TICKER, False),
        (CODE_PROTOCOL, False),
        (CODE_UNAVAILABLE, False),
    ],
)
def test_retryability_follows_the_code_table(code: str, expected_retryable: bool) -> None:
    assert OptionsProviderError("x", code=code).retryable is expected_retryable
    # An explicit argument always wins.
    assert OptionsProviderError("x", code=code, retryable=False).retryable is False
    assert OptionsProviderError("x", code=CODE_PROTOCOL, retryable=True).retryable is True


def test_detail_is_redacted_and_capped() -> None:
    blob = 'gateway said Bearer *** and password=*** ' + "y" * 500
    exc = OptionsProviderError("boom", code=CODE_NETWORK, detail=blob)
    assert exc.detail is not None
    assert "sekrit-value" not in exc.detail
    assert "Bearer ***" in exc.detail
    assert len(exc.detail) <= 241  # 240 chars + ellipsis


def test_stale_chain_attaches_without_mutating() -> None:
    chain = _sample_chain()
    exc = OptionsProviderError("network down", code=CODE_NETWORK, stale=chain)
    assert exc.stale is chain
    flagged = exc.stale.with_flags("STALE")
    assert "STALE" in flagged.flags
    assert "STALE" not in chain.flags


# ------------------------------------------------------------- ProviderInfo
def test_provider_info_defaults() -> None:
    info = ProviderInfo(id="yahoo", display_name="Yahoo Finance")
    assert info.available is True
    assert info.unavailable_reason is None
    assert info.description == ""


# ------------------------------------------------------------ import purity
def test_providers_import_pulls_in_no_flet_yfinance_or_pandas() -> None:
    """§18.1: ``import otp_tracker.providers`` must stay framework-free."""
    probe = (
        "import sys;"
        f"sys.path.insert(0, {SRC!r});"
        "import otp_tracker.providers;"
        "banned = [m for m in ('flet', 'yfinance', 'pandas') if m in sys.modules];"
        "assert not banned, banned;"
        "print('clean')"
    )
    result = subprocess.run(
        [sys.executable, "-c", probe], capture_output=True, text=True, timeout=120
    )
    assert result.returncode == 0, result.stderr
    assert "clean" in result.stdout