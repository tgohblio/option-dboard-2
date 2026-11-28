"""Valuation resolution and P/L (architecture §5).

Everything here is pure: inputs are the normalized
:class:`~otp_tracker.legs.OptionLeg` projections and a persisted
:class:`~otp_tracker.models.StrategyGroup`; outputs are frozen dataclasses used by
the group panel and the tests.

The single formula that matters (architecture §5.2)::

    pnl_dollars = (V - E) * signed_shares        # signed_shares = sign * quantity * multiplier

``quantity`` is **contracts** (``abs(leg.qty) / multiplier``).  Multiplying
``quantity`` by ``multiplier`` again would inflate every number 100×.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import TYPE_CHECKING, Mapping, Sequence

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .legs import OptionLeg
    from .models import StrategyGroup

__all__ = [
    "LegPnl",
    "GroupRisk",
    "GroupPnl",
    "resolve_value",
    "leg_pnl",
    "group_pnl",
    "portfolio_pnl",
]

#: Valuations that carry a trustworthy live-ish mark.
_MARKED_STATES = frozenset({"LIVE", "DELAYED", "FROZEN"})
_EPSILON = 1e-9


@dataclass(frozen=True)
class LegPnl:
    """Per-leg P/L breakdown (architecture §4.3)."""

    leg_id: str
    osi: str
    side: str
    quantity: float
    multiplier: int
    entry_price: float | None
    current_value: float | None
    valuation: str
    pnl_per_share: float | None
    pnl_dollars: float | None
    entry_value: float | None
    mark_value: float | None
    complete: bool
    as_of: datetime | None
    flags: tuple[str, ...] = ()


@dataclass(frozen=True)
class GroupRisk:
    """Static risk bounds for a group; ``None`` where the shape has no bound."""

    collateral: float | None = None
    max_profit: float | None = None
    max_loss: float | None = None
    break_even: float | None = None


@dataclass(frozen=True)
class GroupPnl:
    """Aggregate P/L for one strategy group (architecture §4.3)."""

    group_id: str
    name: str
    template_id: str
    leg_count: int
    complete_leg_count: int
    entry_value: float | None
    mark_value: float | None
    open_pl: float | None
    stock_pl: float | None
    realized_pl: float
    total_pl: float | None
    by_side: dict[str, float] = field(default_factory=dict)
    basis: str = "INDICATIVE"
    risk: GroupRisk = field(default_factory=GroupRisk)
    warnings: tuple[str, ...] = ()
    as_of: datetime | None = None


# --------------------------------------------------------------------------- #
# value resolution
# --------------------------------------------------------------------------- #
def _as_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _intrinsic_value(leg: "OptionLeg") -> float | None:
    """Workbook-compatible intrinsic value, or ``None`` when it cannot be known."""
    underlying = _as_float(getattr(leg, "underlying_price", None))
    strike = _as_float(getattr(leg, "strike", None))
    if underlying is None or strike is None or underlying <= 0 or strike <= 0:
        return None
    if getattr(leg, "right", "") == "CALL":
        return max(0.0, underlying - strike)
    return max(0.0, strike - underlying)


def resolve_value(leg: "OptionLeg", allow_intrinsic: bool = True) -> tuple[float | None, str]:
    """Resolve the current option value per share and its valuation state.

    Precedence (architecture §5.4): live mark → delayed → frozen → cached mark →
    workbook mark → intrinsic → entry (P/L 0).  A leg with no symbol/strike
    (``UNRESOLVED``) is never valued: it returns ``(None, "UNRESOLVED")`` so the
    P/L stays ``None`` instead of pretending the position is flat.
    """
    state = str(getattr(leg, "valuation", "") or "ENTRY").upper()
    mark = _as_float(getattr(leg, "mark", None))

    if state == "UNRESOLVED" and mark is None:
        return None, "UNRESOLVED"

    if mark is not None:
        if state in _MARKED_STATES:
            return mark, state
        # CACHED, or a mark with an inconsistent/unknown state label.
        return mark, "CACHED" if state != "INTRINSIC" else "INTRINSIC"

    if allow_intrinsic:
        intrinsic = _intrinsic_value(leg)
        if intrinsic is not None:
            return intrinsic, "INTRINSIC"

    state = "ENTRY" if state not in {"UNRESOLVED"} else state
    return _as_float(getattr(leg, "entry_price", None)), state


# --------------------------------------------------------------------------- #
# per leg
# --------------------------------------------------------------------------- #
def _signed_shares(leg: "OptionLeg") -> tuple[float, float, int]:
    """Return ``(signed_shares, quantity, multiplier)`` for one projection."""
    quantity = _as_float(getattr(leg, "quantity", 0.0)) or 0.0
    multiplier = int(_as_float(getattr(leg, "multiplier", 100)) or 100)
    sign = 1.0 if getattr(leg, "side", "LONG") == "LONG" else -1.0
    return sign * quantity * multiplier, quantity, multiplier


def leg_pnl(leg: "OptionLeg", allow_intrinsic: bool = True) -> LegPnl:
    """Compute the per-leg breakdown.  Never raises; missing inputs set ``complete=False``."""
    signed_shares, quantity, multiplier = _signed_shares(leg)
    entry = _as_float(getattr(leg, "entry_price", None))
    value, valuation = resolve_value(leg, allow_intrinsic)

    complete = entry is not None and value is not None
    pnl_per_share: float | None = None
    pnl_dollars: float | None = None
    if complete:
        delta = value - entry  # type: ignore[operator]
        sign = 1.0 if signed_shares >= 0 else -1.0
        pnl_per_share = delta * sign
        pnl_dollars = delta * signed_shares

    entry_value = entry * multiplier * quantity if entry is not None else None
    mark_value = value * multiplier * quantity if value is not None else None

    flags = [str(flag) for flag in getattr(leg, "flags", ()) or ()]
    if entry is None and "ENTRY_MISSING" not in flags:
        flags.append("ENTRY_MISSING")
    if valuation == "ENTRY" and "NO_MARK" not in flags:
        flags.append("NO_MARK")

    return LegPnl(
        leg_id=str(getattr(leg, "leg_id", "")),
        osi=str(getattr(leg, "osi", "") or ""),
        side=str(getattr(leg, "side", "LONG")),
        quantity=quantity,
        multiplier=multiplier,
        entry_price=entry,
        current_value=value,
        valuation=valuation,
        pnl_per_share=pnl_per_share,
        pnl_dollars=pnl_dollars,
        entry_value=entry_value,
        mark_value=mark_value,
        complete=complete,
        as_of=getattr(leg, "as_of", None),
        flags=tuple(flags),
    )


# --------------------------------------------------------------------------- #
# groups
# --------------------------------------------------------------------------- #
def _stock_pl(group: "StrategyGroup") -> tuple[float | None, bool]:
    """Return ``(stock_pl, mark_missing)``."""
    stock = getattr(group, "stock_leg", None)
    if stock is None:
        return 0.0, False
    mark = _as_float(getattr(stock, "mark", None))
    if mark is None:
        return None, True
    entry = _as_float(getattr(stock, "entry_price", None)) or 0.0
    shares = _as_float(getattr(stock, "shares", 0.0)) or 0.0
    return (mark - entry) * shares, False


def _basis(pnls: Sequence[LegPnl], stock: "object | None", stock_mark_missing: bool) -> str:
    if stock_mark_missing:
        return "INDICATIVE"
    complete = [item for item in pnls if item.complete]
    if complete and all(item.valuation == "LIVE" for item in complete):
        return "LIVE"
    if not any(item.valuation == "LIVE" for item in complete):
        return "INDICATIVE"
    return "MIXED"


def _risk(group: "StrategyGroup", members: Sequence["OptionLeg"], pnls: Sequence[LegPnl]) -> GroupRisk:
    template_id = str(getattr(group, "template_id", ""))
    if template_id == "csp":
        return _csp_risk(members)
    if template_id == "covered_call":
        return _covered_call_risk(group, members)
    return GroupRisk()


def _csp_risk(members: Sequence["OptionLeg"]) -> GroupRisk:
    shorts = [leg for leg in members if getattr(leg, "side", "") == "SHORT"]
    if len(shorts) != 1:
        return GroupRisk()
    short = shorts[0]
    quantity = abs(_as_float(getattr(short, "quantity", 0.0)) or 0.0)
    multiplier = int(_as_float(getattr(short, "multiplier", 100)) or 100)
    strike = _as_float(getattr(short, "strike", None))
    entry = _as_float(getattr(short, "entry_price", None))
    if strike is None or quantity <= 0:
        return GroupRisk()

    longs = [leg for leg in members if getattr(leg, "side", "") == "LONG"]
    long_leg = longs[0] if len(longs) == 1 else None
    long_strike = _as_float(getattr(long_leg, "strike", None)) if long_leg is not None else None
    long_entry = _as_float(getattr(long_leg, "entry_price", None)) if long_leg is not None else None

    if long_leg is not None and long_strike is not None and long_strike < strike:
        width = strike - long_strike
        collateral = width * multiplier * quantity
        credit = None if entry is None or long_entry is None else (entry - long_entry) * multiplier * quantity
        if credit is None:
            return GroupRisk(collateral=collateral)
        max_profit = max(credit, 0.0)
        return GroupRisk(
            collateral=collateral,
            max_profit=max_profit,
            max_loss=max(collateral - max_profit, 0.0),
            break_even=strike - (entry - long_entry),  # type: ignore[operator]
        )

    collateral = strike * multiplier * quantity
    if entry is None:
        return GroupRisk(collateral=collateral)
    max_profit = entry * multiplier * quantity
    return GroupRisk(
        collateral=collateral,
        max_profit=max_profit,
        max_loss=max(collateral - max_profit, 0.0),
        break_even=strike - entry,
    )


def _covered_call_risk(group: "StrategyGroup", members: Sequence["OptionLeg"]) -> GroupRisk:
    stock = getattr(group, "stock_leg", None)
    if stock is None or len(members) != 1:
        return GroupRisk()
    call = members[0]
    if getattr(call, "side", "") != "SHORT" or getattr(call, "right", "") != "CALL":
        return GroupRisk()
    strike = _as_float(getattr(call, "strike", None))
    entry = _as_float(getattr(call, "entry_price", None))
    quantity = abs(_as_float(getattr(call, "quantity", 0.0)) or 0.0)
    multiplier = int(_as_float(getattr(call, "multiplier", 100)) or 100)
    shares = _as_float(getattr(stock, "shares", 0.0)) or 0.0
    basis = _as_float(getattr(stock, "entry_price", None))
    if strike is None or entry is None or basis is None or shares <= 0 or quantity <= 0:
        return GroupRisk()
    if shares + _EPSILON < quantity * multiplier:
        # Partial cover: no static bound is honest here.
        return GroupRisk()
    premium = entry * multiplier * quantity
    cost = basis * shares
    return GroupRisk(
        collateral=None,
        max_profit=(strike - basis) * shares + premium,
        max_loss=cost - premium,
        break_even=basis - entry,
    )


def group_pnl(group: "StrategyGroup", legs: Mapping[str, "OptionLeg"]) -> GroupPnl:
    """Aggregate one group's legs; missing members/values are reported, never invented."""
    leg_ids = [str(leg_id) for leg_id in (getattr(group, "leg_ids", ()) or ())]
    members = [legs[leg_id] for leg_id in leg_ids if leg_id in legs]
    missing = [leg_id for leg_id in leg_ids if leg_id not in legs]
    pnls = [leg_pnl(leg) for leg in members]
    complete = [item for item in pnls if item.complete]

    warnings: list[str] = []
    if missing:
        warnings.append("MISSING_LEG")
    if len(complete) != len(pnls):
        warnings.append("INCOMPLETE_LEGS")
    if any(item.valuation == "ENTRY" for item in pnls):
        warnings.append("NO_MARK")
    if any("NON_STANDARD_SIZE" in item.flags for item in pnls):
        warnings.append("NON_STANDARD_SIZE")

    open_pl = sum(item.pnl_dollars or 0.0 for item in complete) if complete else None
    by_side: dict[str, float] = {}
    for side in ("LONG", "SHORT"):
        values = [item.pnl_dollars or 0.0 for item in complete if item.side == side]
        if values:
            by_side[side] = sum(values)

    entry_value = sum(item.entry_value or 0.0 for item in complete) if complete else None
    mark_value = sum(item.mark_value or 0.0 for item in complete) if complete else None

    stock_pl, stock_mark_missing = _stock_pl(group)
    if stock_mark_missing:
        warnings.append("STOCK_MARK_MISSING")

    realized = _as_float(getattr(group, "realized_pl", 0.0)) or 0.0
    has_stock = getattr(group, "stock_leg", None) is not None
    if open_pl is not None:
        total_pl: float | None = open_pl + (stock_pl or 0.0) + realized
    elif (has_stock and stock_pl is not None) or abs(realized) > _EPSILON:
        total_pl = (stock_pl or 0.0) + realized
    else:
        total_pl = None

    if getattr(group, "template_id", "") == "covered_call":
        stock = getattr(group, "stock_leg", None)
        shares = _as_float(getattr(stock, "shares", 0.0)) or 0.0 if stock is not None else 0.0
        if stock is None or shares <= 0:
            warnings.append("UNCOVERED_CALL")

    # Oldest contributing timestamp wins (architecture §5.5 rule 5).
    stamps = [item.as_of for item in complete if item.as_of is not None]
    as_of = min(stamps) if stamps else None

    return GroupPnl(
        group_id=str(getattr(group, "id", "")),
        name=str(getattr(group, "name", "")),
        template_id=str(getattr(group, "template_id", "")),
        leg_count=len(leg_ids),
        complete_leg_count=len(complete),
        entry_value=entry_value,
        mark_value=mark_value,
        open_pl=open_pl,
        stock_pl=stock_pl,
        realized_pl=realized,
        total_pl=total_pl,
        by_side=by_side,
        basis=_basis(pnls, getattr(group, "stock_leg", None), stock_mark_missing),
        risk=_risk(group, members, pnls),
        warnings=tuple(dict.fromkeys(warnings)),
        as_of=as_of,
    )


def portfolio_pnl(
    groups: Sequence["StrategyGroup"], legs: Mapping[str, "OptionLeg"]
) -> tuple[GroupPnl, ...]:
    """Compute every group in display (creation) order."""
    return tuple(group_pnl(group, legs) for group in groups)
