"""P/L tests (architecture §5, §12.2).

The six golden rows are the acceptance fixtures proven against the workbook's
cached column M; the two group rows prove the new layer reconciles with the
workbook's block totals (Y8, Y13).
"""

from __future__ import annotations

import json
from datetime import date

import pytest

from otp_tracker import calculations, pnl, store
from otp_tracker.legs import OptionLeg, index_by_id, project_portfolio
from otp_tracker.models import StockLeg, StrategyGroup
from tests.conftest import SEED_FILE

TOL = 1e-9


def option(
    leg_id: str = "row:7",
    *,
    root: str = "AMD",
    expiry: date = date(2022, 7, 15),
    right: str = "CALL",
    strike: float = 85.0,
    side: str = "SHORT",
    quantity: float = 1.0,
    multiplier: int = 100,
    entry: float | None = 1.02,
    mark: float | None = 0.51,
    valuation: str | None = None,
    underlying: float | None = 78.2,
    as_of=None,
    flags: tuple[str, ...] = (),
) -> OptionLeg:
    if valuation is None:
        valuation = "CACHED" if mark is not None else "ENTRY"
    return OptionLeg(
        leg_id=leg_id,
        sheet_row=int(leg_id.split(":")[-1]) if leg_id.startswith("row:") else 0,
        osi=f"{root}{expiry:%y%m%d}{'C' if right == 'CALL' else 'P'}{int(strike * 1000):08d}",
        display_symbol=f".{root}{expiry:%y%m%d}{'C' if right == 'CALL' else 'P'}{strike:g}",
        root=root,
        expiry=expiry,
        right=right,  # type: ignore[arg-type]
        strike=strike,
        side=side,  # type: ignore[arg-type]
        quantity=quantity,
        multiplier=multiplier,
        entry_price=entry,
        mark=mark,
        bid=None,
        ask=None,
        last=None,
        underlying=root,
        underlying_price=underlying,
        conid=None,
        underlying_conid=None,
        greeks=None,
        iv=None,
        open_interest=None,
        valuation=valuation,
        as_of=as_of,
        flags=flags,
    )


@pytest.fixture()
def seed():
    return json.loads(SEED_FILE.read_text(encoding="utf-8"))


@pytest.fixture()
def legs(seed) -> dict[str, OptionLeg]:
    return index_by_id(project_portfolio(store.portfolio_from_payload(seed)))


def group(group_id: str, legs_in: list[str], template: str = "custom", realized: float = 0.0) -> StrategyGroup:
    return StrategyGroup(
        id=group_id,
        name=group_id,
        template_id=template,
        leg_ids=legs_in,
        realized_pl=realized,
    )


# --------------------------------------------------------------------------- #
# §5.3 golden rows
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("leg_id", "expected"),
    [
        ("row:7", 51.0),
        ("row:8", -2701.0),
        ("row:11", -1055.0),
        ("row:12", 810.0),
        ("row:13", -180.0),
    ],
)
def test_golden_rows_from_seed(legs, leg_id, expected):
    result = pnl.leg_pnl(legs[leg_id])
    assert result.complete
    assert result.pnl_dollars is not None
    assert abs(result.pnl_dollars - expected) < TOL


def test_golden_row_5_short_call_valued_at_mark():
    leg = option("row:5", root="DIS", expiry=date(2022, 3, 18), strike=145.0, entry=0.0, mark=1.08)
    result = pnl.leg_pnl(leg)
    assert abs(result.pnl_dollars + 108.0) < TOL


def test_matches_workbook_column_m_for_every_priced_leg(seed, legs):
    """`(V - E) * signed_shares` must equal the workbook's own column M."""
    portfolio = store.portfolio_from_payload(seed)
    persisted = {f"row:{leg.sheet_row}": leg for leg in portfolio.all_legs()}
    for leg_id, projected in legs.items():
        if projected.valuation == "UNRESOLVED":
            continue
        projected_pnl = pnl.leg_pnl(projected).pnl_dollars
        workbook = calculations.leg_pl_open(persisted[leg_id])
        assert projected_pnl is not None
        assert abs(projected_pnl - workbook) < TOL, leg_id


# --------------------------------------------------------------------------- #
# long / short signs
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("side", "right", "expected"),
    [
        ("LONG", "CALL", -100.0),
        ("LONG", "PUT", -100.0),
        ("SHORT", "CALL", 100.0),
        ("SHORT", "PUT", 100.0),
    ],
)
def test_long_short_sign_table(side, right, expected):
    # E=2.00, V=1.00, one contract at M=100 → 100 * ±1.
    result = pnl.leg_pnl(option(side=side, right=right, entry=2.0, mark=1.0))
    assert abs(result.pnl_per_share - (1.0 - 2.0) * (1 if side == "LONG" else -1)) < TOL
    assert abs(result.pnl_dollars - expected) < TOL


def test_entry_and_mark_values_are_absolute_not_signs(legs):
    result = pnl.leg_pnl(legs["row:7"])  # short 1 @ E 1.02, V 0.51
    assert abs(result.entry_value - 102.0) < TOL
    assert abs(result.mark_value - 51.0) < TOL
    assert result.pnl_dollars is not None and result.pnl_dollars > 0


# --------------------------------------------------------------------------- #
# §5.3 group parity
# --------------------------------------------------------------------------- #
def test_group_parity_amd_diagonal(legs):
    result = pnl.group_pnl(group("g-amd", ["row:7", "row:8"], "diagonal", realized=511.0), legs)
    assert abs(result.open_pl + 2650.0) < TOL
    assert abs(result.entry_value - 3049.0) < TOL
    assert abs(result.mark_value - 297.0) < TOL
    assert abs(result.realized_pl - 511.0) < TOL
    assert abs(result.total_pl + 2139.0) < TOL
    assert result.complete_leg_count == 2
    assert result.by_side["LONG"] == pytest.approx(-2701.0, abs=TOL)
    assert result.by_side["SHORT"] == pytest.approx(51.0, abs=TOL)


def test_group_parity_qqq_bwb(legs):
    result = pnl.group_pnl(group("g-qqq", ["row:11", "row:12", "row:13"]), legs)
    assert abs(result.open_pl + 425.0) < TOL
    assert abs(result.total_pl + 425.0) < TOL
    assert result.by_side == pytest.approx({"LONG": -1235.0, "SHORT": 810.0}, abs=TOL)


def test_realized_pl_is_added_but_never_derived_from_legs(legs):
    plain = pnl.group_pnl(group("g", ["row:7", "row:8"]), legs)
    rolled = pnl.group_pnl(group("g", ["row:7", "row:8"], realized=511.0), legs)
    assert plain.total_pl is not None and rolled.total_pl is not None
    assert abs((rolled.total_pl - plain.total_pl) - 511.0) < TOL


# --------------------------------------------------------------------------- #
# §5.4 valuation precedence
# --------------------------------------------------------------------------- #
def test_live_mark_wins_over_workbook_value():
    leg = option(mark=2.0, valuation="LIVE")
    value, state = pnl.resolve_value(leg)
    assert (value, state) == (2.0, "LIVE")


@pytest.mark.parametrize("state", ["DELAYED", "FROZEN", "CACHED"])
def test_marked_states_are_preserved(state):
    value, resolved = pnl.resolve_value(option(mark=2.0, valuation=state))
    assert (value, resolved) == (2.0, state)


def test_intrinsic_fallback_put_and_call():
    put = option(right="PUT", strike=85.0, mark=None, underlying=84.12, valuation="ENTRY")
    call = option(right="CALL", strike=85.0, mark=None, underlying=84.12, valuation="ENTRY")
    assert pnl.resolve_value(put) == pytest.approx((0.88, "INTRINSIC"))
    assert pnl.resolve_value(call) == pytest.approx((0.0, "INTRINSIC"))


def test_entry_fallback_yields_zero_pl_and_no_mark_flag():
    leg = option(mark=None, underlying=None, valuation="ENTRY", entry=1.02)
    result = pnl.leg_pnl(leg)
    assert (result.current_value, result.valuation) == (1.02, "ENTRY")
    assert result.complete
    assert result.pnl_dollars == pytest.approx(0.0, abs=TOL)
    assert "NO_MARK" in result.flags


def test_unresolved_leg_is_never_valued():
    leg = option(valuation="UNRESOLVED", mark=None, underlying=None)
    assert pnl.resolve_value(leg) == (None, "UNRESOLVED")
    result = pnl.leg_pnl(leg)
    assert not result.complete
    assert result.pnl_dollars is None


def test_intrinsic_can_be_disabled():
    leg = option(right="PUT", strike=85.0, mark=None, underlying=84.12, valuation="ENTRY")
    assert pnl.resolve_value(leg, allow_intrinsic=False) == (1.02, "ENTRY")


# --------------------------------------------------------------------------- #
# completeness
# --------------------------------------------------------------------------- #
def test_incomplete_leg_sums_only_complete_members(legs):
    index = dict(legs)
    index["row:99"] = option("row:99", entry=None, mark=1.0)
    g = group("g", ["row:7", "row:99"])
    result = pnl.group_pnl(g, index)
    assert result.open_pl == pytest.approx(51.0, abs=TOL)
    assert result.complete_leg_count == 1
    assert result.leg_count == 2
    assert "INCOMPLETE_LEGS" in result.warnings
    assert result.total_pl == pytest.approx(51.0, abs=TOL)


def test_all_incomplete_reports_none_not_zero():
    g = group("g", ["row:99"], realized=0.0)
    result = pnl.group_pnl(g, {"row:99": option("row:99", entry=None, mark=1.0)})
    assert result.open_pl is None
    assert result.total_pl is None
    assert "INCOMPLETE_LEGS" in result.warnings


def test_missing_leg_id_is_reported_and_skipped(legs):
    result = pnl.group_pnl(group("g", ["row:7", "row:404"]), legs)
    assert result.leg_count == 2
    assert result.complete_leg_count == 1
    assert "MISSING_LEG" in result.warnings
    assert result.open_pl == pytest.approx(51.0, abs=TOL)


def test_fractional_quantity_is_exact():
    leg = option(quantity=0.5, entry=2.0, mark=1.0)  # SHORT half a contract
    result = pnl.leg_pnl(leg)
    assert result.quantity == 0.5
    assert result.pnl_dollars == pytest.approx(50.0, abs=TOL)


def test_zero_quantity_contributes_zero():
    leg = option(side="LONG", quantity=0.0, entry=2.0, mark=1.0)
    result = pnl.leg_pnl(leg)
    assert result.pnl_dollars == pytest.approx(0.0, abs=TOL)


# --------------------------------------------------------------------------- #
# §5.5 basis
# --------------------------------------------------------------------------- #
def test_basis_live_when_every_complete_leg_is_live(legs):
    index = dict(legs)
    index["row:7"] = option("row:7", mark=0.51, valuation="LIVE")
    index["row:8"] = option("row:8", mark=2.46, valuation="LIVE", side="LONG", entry=29.47)
    assert pnl.group_pnl(group("g", ["row:7", "row:8"]), index).basis == "LIVE"


def test_basis_mixed_with_one_live_and_one_cached(legs):
    index = dict(legs)
    index["row:7"] = option("row:7", mark=0.51, valuation="LIVE")
    result = pnl.group_pnl(group("g", ["row:7", "row:8"]), index)
    assert result.basis == "MIXED"


def test_basis_indicative_without_live_data(legs):
    assert pnl.group_pnl(group("g", ["row:7", "row:8"]), legs).basis == "INDICATIVE"


# --------------------------------------------------------------------------- #
# §5.6 risk metrics
# --------------------------------------------------------------------------- #
def test_csp_risk_single_short_put():
    leg = option("row:11", right="PUT", strike=100.0, entry=3.0, mark=1.2)
    result = pnl.group_pnl(group("g", ["row:11"], "csp"), {"row:11": leg})
    assert result.risk.collateral == pytest.approx(10_000.0)
    assert result.risk.max_profit == pytest.approx(300.0)
    assert result.risk.max_loss == pytest.approx(9_700.0)
    assert result.risk.break_even == pytest.approx(97.0)
    assert result.open_pl == pytest.approx(180.0)


def test_csp_risk_with_protective_long_put():
    short = option("row:11", right="PUT", strike=100.0, entry=3.0, mark=1.2)
    long = option("row:12", right="PUT", strike=90.0, entry=1.0, mark=0.4, side="LONG")
    result = pnl.group_pnl(group("g", ["row:11", "row:12"], "csp"), {"row:11": short, "row:12": long})
    assert result.risk.collateral == pytest.approx(1_000.0)
    assert result.risk.max_profit == pytest.approx(200.0)
    assert result.risk.max_loss == pytest.approx(800.0)
    assert result.risk.break_even == pytest.approx(98.0)


def test_covered_call_risk_fully_covered():
    call = option("row:7", right="CALL", strike=110.0, entry=2.0, mark=0.8)
    g = group("g", ["row:7"], "covered_call")
    g.stock_leg = StockLeg(symbol="AMD", shares=100.0, entry_price=100.0, mark=108.0)
    result = pnl.group_pnl(g, {"row:7": call})
    assert result.risk.collateral is None
    assert result.risk.max_profit == pytest.approx(1_200.0)
    assert result.risk.max_loss == pytest.approx(9_800.0)
    assert result.risk.break_even == pytest.approx(98.0)
    assert result.stock_pl == pytest.approx(800.0)
    assert result.open_pl == pytest.approx(120.0)
    assert result.total_pl == pytest.approx(920.0)
    assert "UNCOVERED_CALL" not in result.warnings


def test_covered_call_partial_cover_has_no_static_bound():
    call = option("row:7", right="CALL", strike=110.0, entry=2.0, mark=0.8, quantity=2.0)
    g = group("g", ["row:7"], "covered_call")
    g.stock_leg = StockLeg(symbol="AMD", shares=100.0, entry_price=100.0, mark=108.0)
    risk = pnl.group_pnl(g, {"row:7": call}).risk
    assert risk == pnl.GroupRisk()


def test_covered_call_without_stock_warns_uncovered_and_has_no_bound():
    call = option("row:7", right="CALL", strike=110.0, entry=2.0, mark=0.8)
    result = pnl.group_pnl(group("g", ["row:7"], "covered_call"), {"row:7": call})
    assert result.risk == pnl.GroupRisk()
    assert "UNCOVERED_CALL" in result.warnings


def test_diagonal_and_custom_have_no_static_risk():
    short = option("row:7", mark=0.51)
    long = option("row:8", side="LONG", entry=29.47, mark=2.46)
    index = {"row:7": short, "row:8": long}
    for template in ("diagonal", "custom"):
        assert pnl.group_pnl(group("g", ["row:7", "row:8"], template), index).risk == pnl.GroupRisk()


# --------------------------------------------------------------------------- #
# stock leg
# --------------------------------------------------------------------------- #
def test_missing_stock_mark_keeps_option_pl(legs):
    g = group("g", ["row:7"], "covered_call")
    g.stock_leg = StockLeg(symbol="AMD", shares=100.0, entry_price=100.0, mark=None)
    result = pnl.group_pnl(g, legs)
    assert result.stock_pl is None
    assert "STOCK_MARK_MISSING" in result.warnings
    assert result.total_pl == pytest.approx(51.0, abs=TOL)


def test_stock_pl_uses_signed_shares():
    g = group("g", ["row:7"], "custom")
    g.stock_leg = StockLeg(symbol="AMD", shares=-50.0, entry_price=100.0, mark=90.0)
    result = pnl.group_pnl(g, {"row:7": option("row:7")})
    assert result.stock_pl == pytest.approx(500.0)


# --------------------------------------------------------------------------- #
# ordering / portfolio
# --------------------------------------------------------------------------- #
def test_portfolio_pnl_preserves_group_order(legs):
    groups = [group("g1", ["row:7"]), group("g2", ["row:8"]), group("g3", ["row:11"])]
    results = pnl.portfolio_pnl(groups, legs)
    assert [item.group_id for item in results] == ["g1", "g2", "g3"]


def test_as_of_uses_the_oldest_contributing_stamp():
    from datetime import datetime, timezone

    newer = datetime(2026, 11, 28, 5, 12, 31, tzinfo=timezone.utc)
    older = datetime(2026, 11, 28, 5, 0, 0, tzinfo=timezone.utc)
    index = {
        "row:1": option("row:1", as_of=newer),
        "row:2": option("row:2", side="LONG", as_of=older),
    }
    result = pnl.group_pnl(group("g", ["row:1", "row:2"]), index)
    assert result.as_of == older
