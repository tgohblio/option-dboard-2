"""Field decoding: prefixes, separators, quality classes, fallbacks (§8.5)."""

from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

import pytest

from otp_tracker.market import decode
from otp_tracker.market.port import RawQuote


def test_parse_price_strips_c_and_h_prefixes() -> None:
    assert decode.parse_price("C193.18") == 193.18
    assert decode.parse_price("H") is None
    assert decode.parse_price("H0.5") == 0.5
    assert decode.parse_price("0.51") == 0.51
    assert decode.parse_price(None) is None
    assert decode.parse_price("") is None


def test_parse_number_handles_separators_and_suffixes() -> None:
    assert decode.parse_number("1,300") == 1300
    assert decode.parse_number("1.2K") == 1200
    assert decode.parse_number("3M") == 3_000_000
    assert decode.parse_number("$1,234.50") == 1234.5
    assert decode.parse_number("-0.03") == -0.03
    assert decode.parse_number("n/a") is None


def test_parse_iv_normalises_fraction_and_percent() -> None:
    assert decode.parse_iv("41.7%") == 41.7
    assert decode.parse_iv("41.7") == 41.7
    assert decode.parse_iv("0.417") == pytest.approx(41.7)
    assert decode.parse_iv(None) is None


def test_quality_classes() -> None:
    assert decode.quality_class("RpB") == "live"
    assert decode.quality_class("D") == "delayed"
    assert decode.quality_class("Z") == "frozen"
    assert decode.quality_class("Y") == "frozen"
    assert decode.quality_class("N") == "none"
    assert decode.quality_class("I") == "incomplete"
    assert decode.quality_class("v") == "vdr"
    assert decode.quality_class(None) == "unknown"


def test_state_for_quality_maps_to_quote_states() -> None:
    assert decode.state_for_quality("RpB") == "LIVE"
    assert decode.state_for_quality("D") == "DELAYED"
    assert decode.state_for_quality("Z") == "FROZEN"
    assert decode.state_for_quality("N") == "CACHED"
    assert decode.state_for_quality(None, has_price=True) == "LIVE"
    assert decode.state_for_quality(None, has_price=False) == "ENTRY"


def test_mark_fallback_chain() -> None:
    last_only = {"31": "0.50"}
    assert decode.resolve_mark(last_only, "mark") == 0.50
    assert decode.resolve_mark(last_only, "midpoint") == 0.50

    bid_ask = {"84": "0.48", "86": "0.54", "31": "0.50"}
    assert decode.resolve_mark(bid_ask, "mark") == pytest.approx(0.51)
    assert decode.resolve_mark(bid_ask, "midpoint") == pytest.approx(0.51)

    full = {"7635": "0.51", "84": "0.48", "86": "0.54", "31": "0.90"}
    assert decode.resolve_mark(full, "mark") == 0.51
    assert decode.resolve_mark(full, "last") == 0.90


def test_decode_market_state_full() -> None:
    raw = RawQuote(
        730679583,
        {
            "6509": "RpB",
            "_updated": 1795842000000,
            "31": "C0.50",
            "84": "0.48",
            "86": "0.54",
            "85": "410",
            "88": "1,300",
            "7635": "0.51",
            "7633": "41.7%",
            "7308": "0.22",
            "7309": "0.01",
            "7310": "-0.03",
            "7311": "0.04",
            "7638": "1,234",
        },
    )
    state = decode.decode_market_state(raw, multiplier=100)
    assert state.conid == 730679583
    assert state.mark == 0.51
    assert state.bid == 0.48 and state.ask == 0.54 and state.last == 0.50
    assert state.bid_size == 1300 and state.ask_size == 410
    assert state.iv == 41.7
    assert (state.delta, state.gamma, state.theta, state.vega) == (0.22, 0.01, -0.03, 0.04)
    assert state.open_interest == 1234
    assert state.quality == "RpB" and state.state == "LIVE"
    assert state.as_of is not None and state.as_of.endswith("+00:00")
    assert state.received_at is not None
    assert state.source == "ib"


def test_decode_no_subscription_has_no_mark() -> None:
    state = decode.decode_market_state(RawQuote(1, {"6509": "N"}), received_at=datetime.now(tz=timezone.utc))
    assert state.mark is None
    assert state.state == "CACHED"
    assert decode.quality_class(state.quality) == "none"


def test_decode_empty_payload_is_entry() -> None:
    state = decode.decode_market_state(RawQuote(1, {}))
    assert state.mark is None
    assert state.state == "ENTRY"
    assert state.as_of is None


def test_parse_updated_accepts_milliseconds_and_seconds() -> None:
    millis = decode.parse_updated(1795842000000)
    seconds = decode.parse_updated(1795842000)
    assert millis == seconds
    assert millis is not None and millis.tzinfo is timezone.utc
    assert decode.parse_updated("") is None


def test_decode_underlying_price_prefers_mark() -> None:
    quote = RawQuote(4391, {"31": "84.12", "7635": "84.20"})
    assert decode.decode_underlying_price(quote) == 84.20
    assert decode.decode_underlying_price(RawQuote(4391, {"31": "84.12"})) == 84.12


def test_intrinsic_and_derived_metrics() -> None:
    assert decode.intrinsic_value("CALL", 85, 84.12) == 0
    assert decode.intrinsic_value("PUT", 85, 84.12) == pytest.approx(0.88)
    assert decode.intrinsic_value("CALL", 0, 84.12) is None
    assert decode.intrinsic_value("CALL", 85, None) is None

    metrics = decode.derive_metrics(
        mark=1.20,
        underlying_price=84.12,
        strike=85,
        right="PUT",
        expiry=date(2026, 12, 18),
        today=date(2026, 11, 28),
    )
    assert metrics == {
        "dte": 20,
        "itm": True,
        "intrinsic": pytest.approx(0.88),
        "ev": pytest.approx(0.32),
    }


def test_is_stale_compares_exchange_time_to_receipt() -> None:
    now = datetime(2026, 11, 28, 5, 0, tzinfo=timezone.utc)
    fresh_as_of = (now - timedelta(seconds=5)).isoformat()
    old_as_of = (now - timedelta(seconds=120)).isoformat()
    assert decode.is_stale(fresh_as_of, now.isoformat(), 20, now=now) is False
    assert decode.is_stale(old_as_of, now.isoformat(), 20, now=now) is True
    assert decode.is_stale(None, (now - timedelta(seconds=120)).isoformat(), 20, now=now) is True
    assert decode.is_stale(old_as_of, now.isoformat(), 0, now=now) is False
