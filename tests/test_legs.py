"""Normalized ``OptionLeg`` projection (architecture §4.1, §12.2)."""

from __future__ import annotations

from datetime import date, datetime, timezone

import pytest

from otp_tracker import legs as L
from otp_tracker.legs import QUOTE_STATES, index_by_id, leg_id_for, project_leg, project_portfolio
from otp_tracker.models import Leg, MarketState, Portfolio, PositionBlock, VisibleQuote


def make_leg(
    row: int = 7,
    symbol: str | None = ".AMD220715C85",
    qty: float = -100.0,
    entry: float | None = 1.02,
    mark: float | None = 0.51,
    visible_mark: float = 0.0,
    **market: object,
) -> Leg:
    leg = Leg(sheet_row=row, symbol=symbol, entry_date=None, qty=qty, entry_price=entry)
    leg.visible = VisibleQuote(mark_price=visible_mark)
    if mark is not None or market:
        leg.market = MarketState(mark=mark, **market)  # type: ignore[arg-type]
    return leg


# ---------------------------------------------------------------- projection
def test_projects_every_seed_leg(portfolio: Portfolio):
    projected = project_portfolio(portfolio)
    assert len(projected) == len(portfolio.all_legs()) == 9
    assert [leg.sheet_row for leg in projected] == [leg.sheet_row for leg in portfolio.all_legs()]


def test_quantity_is_contracts_not_shares():
    leg = make_leg(qty=-100.0)
    projected = project_leg(leg)
    assert projected.quantity == pytest.approx(1.0)
    assert projected.side == "SHORT"
    assert projected.signed_contracts == pytest.approx(-1.0)


def test_quantity_times_multiplier_equals_absolute_shares():
    for qty in (-1000.0, -100.0, 100.0, 500.0, 37.5):
        projected = project_leg(make_leg(qty=qty))
        assert projected.quantity * projected.multiplier == pytest.approx(abs(qty), abs=1e-9)


def test_signed_shares_equals_persisted_qty():
    for qty in (-1000.0, -100.0, 100.0, 500.0):
        projected = project_leg(make_leg(qty=qty))
        assert projected.signed_shares == pytest.approx(qty, abs=1e-9)


def test_multiplier_comes_from_the_market_cache():
    projected = project_leg(make_leg(qty=100.0, multiplier=10))
    assert projected.multiplier == 10
    assert projected.quantity == pytest.approx(10.0)
    assert projected.signed_shares == pytest.approx(100.0)


def test_zero_multiplier_falls_back_to_default():
    projected = project_leg(make_leg(multiplier=0), default_multiplier=100)
    assert projected.multiplier == 100


def test_fractional_quantity_is_flagged():
    projected = project_leg(make_leg(qty=50.0))
    assert projected.quantity == pytest.approx(0.5)
    assert "NON_STANDARD_SIZE" in projected.flags


def test_zero_qty_is_long_and_flagged():
    projected = project_leg(make_leg(qty=0.0))
    assert projected.quantity == 0.0
    assert projected.side == "LONG"
    assert "ZERO_QTY" in projected.flags


# -------------------------------------------------------------------- symbol
def test_osi_root_expiry_strike_and_right():
    projected = project_leg(make_leg())
    assert projected.osi == "AMD220715C00085000"
    assert projected.display_symbol == ".AMD220715C85"
    assert projected.root == "AMD"
    assert projected.underlying == "AMD"
    assert projected.expiry == date(2022, 7, 15)
    assert projected.right == "CALL"
    assert projected.strike == pytest.approx(85.0)


def test_put_right_is_parsed():
    projected = project_leg(make_leg(row=11, symbol=".QQQ220330P326", qty=500.0, entry=3.28, mark=1.17))
    assert projected.right == "PUT"
    assert projected.strike == pytest.approx(326.0)
    assert projected.quantity == pytest.approx(5.0)


@pytest.mark.parametrize("symbol", [None, "", "   ", "NOPE", ".AMD999999C85"])
def test_blank_or_invalid_symbol_is_unresolved(symbol):
    projected = project_leg(make_leg(symbol=symbol, entry=1.0, mark=0.5))
    assert projected.valuation == "UNRESOLVED"
    assert projected.osi == ""
    assert "INVALID_SYMBOL" in projected.flags
    assert "UNRESOLVED" in projected.flags


def test_seed_rows_without_symbols_are_unresolved(portfolio: Portfolio):
    projected = index_by_id(project_portfolio(portfolio))
    for leg_id in ("row:5", "row:6"):
        assert projected[leg_id].valuation == "UNRESOLVED"


# --------------------------------------------------------------- valuation
def test_live_market_state_wins_over_the_quote_blob():
    projected = project_leg(make_leg(mark=0.61, visible_mark=0.10, state="LIVE"))
    assert projected.mark == pytest.approx(0.61)
    assert projected.valuation == "LIVE"


def test_cached_market_state_is_labelled_cached_and_stale():
    projected = project_leg(make_leg(mark=0.51, state="CACHED"))
    assert projected.valuation == "CACHED"
    assert "STALE" in projected.flags


def test_missing_mark_falls_back_to_the_workbook_quote_blob():
    projected = project_leg(make_leg(mark=None, visible_mark=0.42))
    assert projected.mark == pytest.approx(0.42)
    assert projected.valuation == "CACHED"


def test_no_mark_at_all_is_entry_valued():
    projected = project_leg(make_leg(mark=None))
    assert projected.mark is None
    assert projected.valuation == "ENTRY"
    assert "NO_MARK" in projected.flags


def test_valuation_is_always_a_known_state():
    assert set(QUOTE_STATES) >= {"LIVE", "CACHED", "ENTRY", "UNRESOLVED"}
    for leg in (make_leg(), make_leg(mark=None), make_leg(symbol=None)):
        assert project_leg(leg).valuation in QUOTE_STATES


def test_underlying_price_zero_means_unknown():
    projected = project_leg(make_leg(underlying_price=0.0, underlying_conid=4391))
    assert projected.underlying_price is None
    with_price = project_leg(make_leg(mark=0.5, underlying_price=84.12))
    assert with_price.underlying_price == pytest.approx(84.12)


def test_greeks_are_none_only_when_every_leg_of_them_is_missing():
    assert project_leg(make_leg()).greeks is None
    greeks = project_leg(make_leg(delta=0.22, theta=-0.03)).greeks
    assert greeks is not None
    assert greeks.delta == pytest.approx(0.22)
    assert greeks.gamma is None


def test_as_of_is_parsed_to_aware_utc():
    projected = project_leg(make_leg(as_of="2026-11-28T05:12:31.412000Z"))
    assert projected.as_of == datetime(2026, 11, 28, 5, 12, 31, 412000, tzinfo=timezone.utc)
    assert project_leg(make_leg(as_of="not-a-timestamp")).as_of is None


# -------------------------------------------------------------- completeness
def test_blank_entry_price_is_incomplete():
    projected = project_leg(make_leg(entry=None))
    assert projected.entry_price is None
    assert projected.is_complete is False
    assert "ENTRY_MISSING" in projected.flags


def test_no_subscription_quality_is_flagged():
    projected = project_leg(make_leg(mark=0.4, quality="NpB"))
    assert "NO_SUBSCRIPTION" in projected.flags


# ------------------------------------------------------------- id + purity
def test_leg_ids_are_unique_and_row_based(portfolio: Portfolio):
    projected = project_portfolio(portfolio)
    ids = [leg.leg_id for leg in projected]
    assert len(ids) == len(set(ids))
    assert ids[:3] == ["row:5", "row:6", "row:7"]
    assert leg_id_for(portfolio.all_legs()[0]) == "row:5"


def test_projection_is_pure():
    leg = make_leg()
    before = (leg.symbol, leg.qty, leg.entry_price, leg.market.mark)
    first = project_leg(leg)
    second = project_leg(leg)
    assert first == second
    assert (leg.symbol, leg.qty, leg.entry_price, leg.market.mark) == before


def test_index_by_id_maps_every_projection():
    projected = project_portfolio(Portfolio(blocks=[PositionBlock(row_start=7, row_end=8, legs=[make_leg(row=7), make_leg(row=8, symbol=".AMD221021C100", qty=100.0, entry=29.47, mark=2.46)])]))
    index = index_by_id(projected)
    assert set(index) == {"row:7", "row:8"}
    assert index["row:8"].side == "LONG"
