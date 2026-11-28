"""Strategy templates and validators (architecture §6).

Pure module: no Flet, no store, no ``AppState``.  It only reads attributes of the
normalized :class:`~otp_tracker.legs.OptionLeg` and the persisted
:class:`~otp_tracker.models.StockLeg`, so it can be unit-tested with plain
dataclasses.

``validate`` never raises for user data — it returns every error and warning so
the group panel can list them inline.  The only exception it raises is
``KeyError`` for an unknown ``template_id`` (a programming error, not user
input).

Error/warning ``code`` values are a stable API for the UI and tests
(architecture §6.2).  Do not rename them.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING, Sequence

if TYPE_CHECKING:  # pragma: no cover - typing only, keeps the module importable alone
    from .legs import OptionLeg
    from .models import StockLeg

__all__ = [
    "StrategyTemplate",
    "ValidationIssue",
    "ValidationResult",
    "list_templates",
    "get_template",
    "validate",
    "default_name",
]


@dataclass(frozen=True)
class StrategyTemplate:
    """One entry of the ordered template registry."""

    id: str
    name: str
    description: str
    min_legs: int
    max_legs: int | None
    requires_stock: bool


@dataclass(frozen=True)
class ValidationIssue:
    """A single error or warning produced by :func:`validate`."""

    code: str
    message: str
    leg_ids: tuple[str, ...] = ()


@dataclass(frozen=True)
class ValidationResult:
    """Errors block creation; warnings never do (architecture §6.2)."""

    ok: bool
    errors: tuple[ValidationIssue, ...] = ()
    warnings: tuple[ValidationIssue, ...] = ()


#: Ordered registry — ``custom`` is always last (architecture §6.1).
_TEMPLATES: tuple[StrategyTemplate, ...] = (
    StrategyTemplate(
        id="csp",
        name="Cash-Secured Put",
        description="Short put (optionally protected by a lower-strike long put), cash collateral.",
        min_legs=1,
        max_legs=2,
        requires_stock=False,
    ),
    StrategyTemplate(
        id="covered_call",
        name="Covered Call",
        description="Short call against long stock; the stock leg carries shares and cost basis.",
        min_legs=1,
        max_legs=1,
        requires_stock=True,
    ),
    StrategyTemplate(
        id="diagonal",
        name="Diagonal Spread",
        description="Two legs, same right, opposite sides, different expiries.",
        min_legs=2,
        max_legs=2,
        requires_stock=False,
    ),
    StrategyTemplate(
        id="custom",
        name="Custom Strategy",
        description="Any combination of legs; no shape constraints.",
        min_legs=1,
        max_legs=None,
        requires_stock=False,
    ),
)

#: Short label used inside generated names (``AMD Diagonal (Jul/Oct)``).
_DEFAULT_LABELS: dict[str, str] = {
    "csp": "Cash-Secured Put",
    "covered_call": "Covered Call",
    "diagonal": "Diagonal",
    "custom": "Custom",
}

_BY_ID: dict[str, StrategyTemplate] = {template.id: template for template in _TEMPLATES}

_EPSILON = 1e-9


def list_templates() -> tuple[StrategyTemplate, ...]:
    """Return the registry in display order."""
    return _TEMPLATES


def get_template(template_id: str) -> StrategyTemplate:
    """Look up one template; ``KeyError`` for an unknown id."""
    try:
        return _BY_ID[template_id]
    except KeyError:
        raise KeyError(f"Unknown strategy template {template_id!r}") from None


# --------------------------------------------------------------------------- #
# helpers
# --------------------------------------------------------------------------- #
def _is_short(leg: "OptionLeg") -> bool:
    return getattr(leg, "side", "LONG") == "SHORT"


def _strike(leg: "OptionLeg") -> float:
    value = getattr(leg, "strike", 0.0)
    return float(value) if value is not None else 0.0


def _is_unresolved(leg: "OptionLeg") -> bool:
    """A leg that cannot be grouped: bad symbol, or a non-positive strike."""
    if getattr(leg, "valuation", "") == "UNRESOLVED":
        return True
    if not str(getattr(leg, "osi", "") or ""):
        return True
    if _strike(leg) <= 0:
        return True
    if getattr(leg, "expiry", None) is None:
        return True
    return False


def _roots(legs: Sequence["OptionLeg"]) -> list[str]:
    seen: list[str] = []
    for leg in legs:
        root = str(getattr(leg, "root", "") or "").upper()
        if root and root not in seen:
            seen.append(root)
    return seen


def _issue(code: str, message: str, legs: Sequence["OptionLeg"] = ()) -> ValidationIssue:
    return ValidationIssue(
        code=code,
        message=message,
        leg_ids=tuple(str(leg.leg_id) for leg in legs),
    )


# --------------------------------------------------------------------------- #
# validation
# --------------------------------------------------------------------------- #
def validate(
    template_id: str,
    legs: Sequence["OptionLeg"],
    stock: "StockLeg | None" = None,
    *,
    name: str | None = None,
) -> ValidationResult:
    """Validate a candidate group against ``template_id``.

    ``name`` is optional: when supplied (the panel always does) a blank custom
    name produces the advisory ``CUSTOM_EMPTY_NAME`` warning.  Omitting it means
    "the name is not being validated here".

    The returned ``ok`` is ``False`` iff ``errors`` is non-empty.
    """
    template = get_template(template_id)
    members = list(legs)
    errors: list[ValidationIssue] = []
    warnings: list[ValidationIssue] = []

    # -- global rules (architecture §6.2) ---------------------------------- #
    if not members:
        errors.append(_issue("NO_LEGS", "Select at least one leg for this group."))

    unresolved = [leg for leg in members if _is_unresolved(leg)]
    if unresolved:
        errors.append(
            _issue(
                "UNRESOLVED_SYMBOL",
                "Unresolved or invalid contract(s): "
                + ", ".join(sorted({str(leg.display_symbol or leg.leg_id) for leg in unresolved}))
                + ".",
                unresolved,
            )
        )

    seen: set[str] = set()
    duplicates: list["OptionLeg"] = []
    for leg in members:
        leg_id = str(leg.leg_id)
        if leg_id in seen:
            duplicates.append(leg)
        else:
            seen.add(leg_id)
    if duplicates:
        errors.append(
            _issue(
                "DUPLICATE_LEG",
                "A leg is listed more than once: "
                + ", ".join(sorted({str(leg.leg_id) for leg in duplicates}))
                + ".",
                duplicates,
            )
        )

    if len(members) > 1 and not template.requires_stock and len(_roots(members)) > 1:
        warnings.append(
            _issue(
                "MIXED_UNDERLYINGS",
                "Legs span multiple underlyings (" + ", ".join(_roots(members)) + ").",
            )
        )

    incomplete = [leg for leg in members if getattr(leg, "entry_price", None) is None]
    if incomplete:
        warnings.append(
            _issue(
                "INCOMPLETE_LEGS",
                f"{len(incomplete)} leg(s) have no entry premium; dollar P/L will be incomplete.",
                incomplete,
            )
        )

    no_mark = [leg for leg in members if getattr(leg, "valuation", "") == "ENTRY"]
    if no_mark:
        warnings.append(
            _issue(
                "NO_MARK",
                f"{len(no_mark)} leg(s) have no usable mark; entry price is used (P/L 0).",
                no_mark,
            )
        )

    # -- template rules ---------------------------------------------------- #
    if template_id == "csp":
        _validate_csp(members, errors, warnings)
    elif template_id == "covered_call":
        _validate_covered_call(members, stock, errors, warnings)
    elif template_id == "diagonal":
        _validate_diagonal(members, errors, warnings)
    elif template_id == "custom":
        if name is not None and not str(name).strip():
            warnings.append(
                _issue("CUSTOM_EMPTY_NAME", "Blank name — a default name will be generated.")
            )

    return ValidationResult(ok=not errors, errors=tuple(errors), warnings=tuple(warnings))


def _validate_csp(
    members: list["OptionLeg"],
    errors: list[ValidationIssue],
    warnings: list[ValidationIssue],
) -> None:
    calls = [leg for leg in members if getattr(leg, "right", "") == "CALL"]
    if calls:
        errors.append(_issue("CSP_REQUIRES_PUT", "A cash-secured put group accepts puts only.", calls))

    if len(members) > 2:
        errors.append(
            _issue("CSP_TOO_MANY_LEGS", "A cash-secured put uses one short put, or a put spread.")
        )

    shorts = [leg for leg in members if _is_short(leg)]
    longs = [leg for leg in members if not _is_short(leg)]
    if len(shorts) != 1:
        errors.append(
            _issue(
                "CSP_SHORT_COUNT",
                f"Exactly one short put is required; found {len(shorts)} short leg(s).",
                shorts or members,
            )
        )

    if len(shorts) == 1 and longs:
        short_leg = shorts[0]
        for long_leg in longs:
            if _strike(long_leg) >= _strike(short_leg):
                errors.append(
                    _issue(
                        "CSP_LONG_STRIKE",
                        "The protective long put must strike below the short put.",
                        (short_leg, long_leg),
                    )
                )

    if len(shorts) == 1 and longs:
        short_leg = shorts[0]
        expected = abs(float(getattr(short_leg, "quantity", 0.0) or 0.0))
        for long_leg in longs:
            have = abs(float(getattr(long_leg, "quantity", 0.0) or 0.0))
            if abs(have - expected) > _EPSILON:
                warnings.append(
                    _issue(
                        "CSP_QUANTITY_MISMATCH",
                        "Long and short quantities differ; collateral assumes matching size.",
                        (short_leg, long_leg),
                    )
                )
        expiries = {getattr(leg, "expiry", None) for leg in members}
        if len(expiries) > 1:
            warnings.append(
                _issue(
                    "CSP_EXPIRY_MISMATCH",
                    "Legs expire on different dates — this is not a pure cash-secured put.",
                    members,
                )
            )


def _validate_covered_call(
    members: list["OptionLeg"],
    stock: "StockLeg | None",
    errors: list[ValidationIssue],
    warnings: list[ValidationIssue],
) -> None:
    puts = [leg for leg in members if getattr(leg, "right", "") == "PUT"]
    if puts:
        errors.append(_issue("CC_REQUIRES_CALL", "A covered call group accepts calls only.", puts))

    if len(members) != 1 or not members or not _is_short(members[0]):
        errors.append(
            _issue(
                "CC_ONE_SHORT_CALL",
                "A covered call needs exactly one short call.",
                members,
            )
        )

    if stock is None:
        warnings.append(
            _issue("CC_NO_STOCK", "No stock leg — the call is uncovered and has no static risk bound.")
        )
        return

    if float(getattr(stock, "shares", 0.0) or 0.0) <= 0:
        errors.append(_issue("CC_SHORT_STOCK", "The stock leg must be long (positive shares)."))

    if len(members) == 1:
        root = str(getattr(members[0], "root", "") or "").upper()
        symbol = str(getattr(stock, "symbol", "") or "").upper()
        if root and symbol and root != symbol:
            errors.append(
                _issue(
                    "CC_STOCK_MISMATCH",
                    f"Stock is {symbol} but the option is on {root}.",
                    members,
                )
            )
        quantity = abs(float(getattr(members[0], "quantity", 0.0) or 0.0))
        multiplier = int(getattr(members[0], "multiplier", 100) or 100)
        needed = quantity * multiplier
        shares = float(getattr(stock, "shares", 0.0) or 0.0)
        if needed > 0 and shares + _EPSILON < needed:
            warnings.append(
                _issue(
                    "CC_PARTIAL_COVERAGE",
                    f"Stock covers {shares / needed:.2f}× of the {needed:g} shares written.",
                    members,
                )
            )


def _validate_diagonal(
    members: list["OptionLeg"],
    errors: list[ValidationIssue],
    warnings: list[ValidationIssue],
) -> None:
    if len(members) != 2:
        errors.append(
            _issue("DIAG_TWO_LEGS", f"A diagonal spread needs exactly two legs; found {len(members)}.")
        )
        return

    first, second = members
    if getattr(first, "right", "") != getattr(second, "right", ""):
        errors.append(
            _issue("DIAG_RIGHT_MISMATCH", "Both legs must be the same right (calls or puts).", members)
        )

    if _is_short(first) == _is_short(second):
        errors.append(
            _issue(
                "DIAG_SIDE_MISMATCH",
                "A diagonal spread needs one long and one short leg (same-side legs are verticals).",
                members,
            )
        )

    if getattr(first, "expiry", None) == getattr(second, "expiry", None):
        warnings.append(
            _issue("DIAG_SAME_EXPIRY", "Both legs expire on the same date — this is calendar-shaped.", members)
        )

    if abs(_strike(first) - _strike(second)) <= _EPSILON:
        warnings.append(
            _issue("DIAG_SAME_STRIKE", "Both legs share a strike — this is a pure calendar.", members)
        )

    long_leg = first if not _is_short(first) else second
    short_leg = second if long_leg is first else first
    long_expiry = getattr(long_leg, "expiry", None)
    short_expiry = getattr(short_leg, "expiry", None)
    if long_expiry is not None and short_expiry is not None and long_expiry < short_expiry:
        warnings.append(
            _issue("DIAG_REVERSED", "The long leg expires before the short leg (unusual).", members)
        )

    q_first = abs(float(getattr(first, "quantity", 0.0) or 0.0))
    q_second = abs(float(getattr(second, "quantity", 0.0) or 0.0))
    if abs(q_first - q_second) > _EPSILON:
        warnings.append(
            _issue("DIAG_QTY_MISMATCH", "Leg quantities differ — this is ratio-spread territory.", members)
        )


# --------------------------------------------------------------------------- #
# naming
# --------------------------------------------------------------------------- #
def default_name(template_id: str, legs: Sequence["OptionLeg"]) -> str:
    """Generate a display name such as ``AMD Diagonal (Jul/Oct)``.

    The root comes from the first leg; with no legs the bare template label is
    returned so the field is never empty.
    """
    template = get_template(template_id)
    label = _DEFAULT_LABELS.get(template_id, template.name)
    members = list(legs)
    root = str(getattr(members[0], "root", "") or "").upper() if members else ""
    if not root:
        return label
    if template_id == "diagonal" and len(members) == 2:
        expiries = sorted({leg.expiry for leg in members if getattr(leg, "expiry", None) is not None})
        months = [expiry.strftime("%b") for expiry in expiries]
        suffix = "/".join(months) if months else ""
        return f"{root} {label} ({suffix})" if suffix else f"{root} {label}"
    if template_id == "custom":
        count = len(members)
        unit = "leg" if count == 1 else "legs"
        return f"{root} {label} ({count} {unit})"
    return f"{root} {label}"
