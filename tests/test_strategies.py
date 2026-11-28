"""Template registry + validator tests (architecture §6.2, §12.2).

Every stable error/warning code is exercised, plus the user-facing happy paths and
the generated names.  ``validate`` must never raise for user data.
"""

from __future__ import annotations

from datetime import date

import pytest

from otp_tracker import strategies
from otp_tracker.legs import OptionLeg
from otp_tracker.models import StockLeg
from otp_tracker.strategies import ValidationResult, default_name, get_template, list_templates, validate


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
    osi: str | None = None,
) -> OptionLeg:
    """Build a normalized leg without going through the workbook projection."""
    if osi is None:
        osi = f"{root}{expiry:%y%m%d}{ 'C' if right == 'CALL' else 'P' }{int(strike * 1000):08d}"
    if valuation is None:
        valuation = "CACHED" if mark is not None else "ENTRY"
    return OptionLeg(
        leg_id=leg_id,
        sheet_row=int(leg_id.split(":")[-1]) if leg_id.startswith("row:") else 0,
        osi=osi,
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
        as_of=None,
        flags=(),
    )


def codes(result: ValidationResult) -> set[str]:
    return {issue.code for issue in result.errors}


def warn_codes(result: ValidationResult) -> set[str]:
    return {issue.code for issue in result.warnings}


# --------------------------------------------------------------------------- #
# registry
# --------------------------------------------------------------------------- #
def test_registry_is_ordered_with_custom_last():
    templates = list_templates()
    assert [template.id for template in templates] == ["csp", "covered_call", "diagonal", "custom"]
    assert templates[-1].id == "custom"
    assert all(template.description for template in templates)


def test_get_template_unknown_raises_key_error():
    with pytest.raises(KeyError):
        get_template("iron_condor")


def test_validate_unknown_template_raises_key_error():
    with pytest.raises(KeyError):
        validate("iron_condor", [option()])


# --------------------------------------------------------------------------- #
# global rules
# --------------------------------------------------------------------------- #
def test_no_legs_is_an_error():
    result = validate("custom", [])
    assert not result.ok
    assert "NO_LEGS" in codes(result)


def test_unresolved_leg_is_an_error():
    leg = option(osi="", strike=0.0, valuation="UNRESOLVED", mark=None)
    result = validate("custom", [leg])
    assert not result.ok
    assert "UNRESOLVED_SYMBOL" in codes(result)


def test_duplicate_leg_is_an_error():
    leg = option()
    result = validate("custom", [leg, leg])
    assert not result.ok
    assert "DUPLICATE_LEG" in codes(result)


def test_mixed_underlyings_is_only_a_warning():
    result = validate("custom", [option("row:7"), option("row:8", root="QQQ")])
    assert result.ok
    assert "MIXED_UNDERLYINGS" in warn_codes(result)


def test_incomplete_entry_is_a_warning_not_a_blocker():
    result = validate("custom", [option(entry=None)])
    assert result.ok
    assert "INCOMPLETE_LEGS" in warn_codes(result)


def test_entry_valuation_warns_no_mark():
    result = validate("custom", [option(mark=None, valuation="ENTRY")])
    assert result.ok
    assert "NO_MARK" in warn_codes(result)


# --------------------------------------------------------------------------- #
# cash-secured put
# --------------------------------------------------------------------------- #
def test_csp_valid_single_short_put():
    result = validate("csp", [option(right="PUT", strike=100.0, entry=3.0, mark=1.2)])
    assert result.ok, result.errors
    assert result.errors == ()
    assert result.warnings == ()


def test_csp_valid_with_protective_long_put():
    short = option("row:11", right="PUT", strike=100.0, entry=3.0, mark=1.2)
    long = option("row:12", right="PUT", strike=90.0, entry=1.0, mark=0.4, side="LONG")
    result = validate("csp", [short, long])
    assert result.ok, result.errors


def test_csp_rejects_calls():
    result = validate("csp", [option(right="CALL")])
    assert "CSP_REQUIRES_PUT" in codes(result)


def test_csp_requires_exactly_one_short():
    short = option("row:11", right="PUT", strike=100.0)
    short_two = option("row:13", right="PUT", strike=95.0)
    result = validate("csp", [short, short_two])
    assert "CSP_SHORT_COUNT" in codes(result)


def test_csp_long_strike_must_be_lower():
    short = option("row:11", right="PUT", strike=100.0)
    long = option("row:12", right="PUT", strike=105.0, side="LONG")
    result = validate("csp", [short, long])
    assert "CSP_LONG_STRIKE" in codes(result)


def test_csp_rejects_three_legs():
    legs = [
        option("row:11", right="PUT", strike=100.0),
        option("row:12", right="PUT", strike=95.0, side="LONG"),
        option("row:13", right="PUT", strike=90.0, side="LONG"),
    ]
    result = validate("csp", legs)
    assert "CSP_TOO_MANY_LEGS" in codes(result)


def test_csp_quantity_and_expiry_mismatch_are_warnings():
    short = option("row:11", right="PUT", strike=100.0, quantity=2.0)
    long = option("row:12", right="PUT", strike=95.0, side="LONG", quantity=1.0, expiry=date(2022, 8, 19))
    result = validate("csp", [short, long])
    assert result.ok
    assert {"CSP_QUANTITY_MISMATCH", "CSP_EXPIRY_MISMATCH"} <= warn_codes(result)


# --------------------------------------------------------------------------- #
# covered call
# --------------------------------------------------------------------------- #
def test_covered_call_valid_with_stock():
    call = option("row:7", right="CALL", strike=110.0, entry=2.0, mark=0.8)
    stock = StockLeg(symbol="AMD", shares=100.0, entry_price=100.0, mark=108.0)
    result = validate("covered_call", [call], stock)
    assert result.ok, result.errors
    assert result.warnings == ()


def test_covered_call_without_stock_warns_uncovered():
    result = validate("covered_call", [option(right="CALL")])
    assert result.ok
    assert "CC_NO_STOCK" in warn_codes(result)


def test_covered_call_rejects_puts():
    result = validate("covered_call", [option(right="PUT")], StockLeg("AMD", 100.0, 100.0))
    assert "CC_REQUIRES_CALL" in codes(result)


def test_covered_call_needs_one_short_call():
    result = validate(
        "covered_call",
        [option("row:7", right="CALL", side="LONG")],
        StockLeg("AMD", 100.0, 100.0),
    )
    assert "CC_ONE_SHORT_CALL" in codes(result)


def test_covered_call_stock_symbol_must_match():
    result = validate(
        "covered_call", [option(right="CALL")], StockLeg("INTC", 100.0, 30.0)
    )
    assert "CC_STOCK_MISMATCH" in codes(result)


def test_covered_call_partial_coverage_warns():
    result = validate(
        "covered_call", [option(right="CALL", quantity=2.0)], StockLeg("AMD", 100.0, 100.0)
    )
    assert result.ok
    assert "CC_PARTIAL_COVERAGE" in warn_codes(result)


def test_covered_call_short_stock_is_an_error():
    result = validate(
        "covered_call", [option(right="CALL")], StockLeg("AMD", -100.0, 100.0)
    )
    assert "CC_SHORT_STOCK" in codes(result)


# --------------------------------------------------------------------------- #
# diagonal
# --------------------------------------------------------------------------- #
def test_diagonal_valid_short_near_long_far():
    short = option("row:7", expiry=date(2022, 7, 15), strike=85.0)
    long = option("row:8", expiry=date(2022, 10, 21), strike=100.0, side="LONG", entry=29.47, mark=2.46)
    result = validate("diagonal", [short, long])
    assert result.ok, result.errors
    assert result.warnings == ()


def test_diagonal_requires_two_legs():
    assert "DIAG_TWO_LEGS" in codes(validate("diagonal", [option()]))
    assert "DIAG_TWO_LEGS" in codes(validate("diagonal", [option("row:7"), option("row:8", side="LONG"), option("row:9", side="LONG")]))


def test_diagonal_rights_must_match():
    legs = [option("row:7", right="CALL"), option("row:8", right="PUT", side="LONG")]
    assert "DIAG_RIGHT_MISMATCH" in codes(validate("diagonal", legs))


def test_diagonal_sides_must_differ():
    legs = [option("row:7"), option("row:8", expiry=date(2022, 10, 21))]
    assert "DIAG_SIDE_MISMATCH" in codes(validate("diagonal", legs))


def test_diagonal_same_expiry_and_strike_warn():
    legs = [
        option("row:7", expiry=date(2022, 7, 15), strike=85.0),
        option("row:8", expiry=date(2022, 7, 15), strike=85.0, side="LONG"),
    ]
    result = validate("diagonal", legs)
    assert result.ok
    assert {"DIAG_SAME_EXPIRY", "DIAG_SAME_STRIKE"} <= warn_codes(result)


def test_diagonal_reversed_and_quantity_mismatch_warn():
    long_early = option("row:7", expiry=date(2022, 7, 15), strike=85.0, side="LONG")
    short_late = option("row:8", expiry=date(2022, 10, 21), strike=95.0, quantity=2.0)
    result = validate("diagonal", [long_early, short_late])
    assert result.ok
    assert {"DIAG_REVERSED", "DIAG_QTY_MISMATCH"} <= warn_codes(result)


# --------------------------------------------------------------------------- #
# custom
# --------------------------------------------------------------------------- #
@pytest.mark.parametrize("count", [1, 2, 3])
def test_custom_accepts_any_leg_count(count):
    legs = [option(f"row:{7 + index}", strike=80.0 + index) for index in range(count)]
    result = validate("custom", legs)
    assert result.ok, result.errors


def test_custom_blank_name_warns():
    result = validate("custom", [option()], name="   ")
    assert result.ok
    assert "CUSTOM_EMPTY_NAME" in warn_codes(result)


def test_custom_named_does_not_warn_empty_name():
    result = validate("custom", [option()], name="My Hedge")
    assert "CUSTOM_EMPTY_NAME" not in warn_codes(result)


# --------------------------------------------------------------------------- #
# default names
# --------------------------------------------------------------------------- #
def test_default_name_samples():
    short = option("row:7", expiry=date(2022, 7, 15))
    long = option("row:8", expiry=date(2022, 10, 21), side="LONG")
    put = option("row:11", right="PUT", strike=326.0)
    assert default_name("csp", [put]) == "AMD Cash-Secured Put"
    assert default_name("covered_call", [short]) == "AMD Covered Call"
    assert default_name("diagonal", [short, long]) == "AMD Diagonal (Jul/Oct)"
    assert default_name("custom", [short, long]) == "AMD Custom (2 legs)"
    assert default_name("custom", [short]) == "AMD Custom (1 leg)"


def test_default_name_without_legs_is_the_template_label():
    assert default_name("custom", []) == "Custom"
    assert default_name("csp", []) == "Cash-Secured Put"


def test_module_exports_are_present():
    assert strategies.list_templates() is strategies.list_templates()
