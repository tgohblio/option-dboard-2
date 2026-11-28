"""Normalized ``OptionLeg`` projection (architecture §3.4 / §4.1).

A persisted :class:`~otp_tracker.models.Leg` stores **signed shares** (100 per
standard contract) because that is what the workbook's columns multiply.  Every
piece of strategy/table code instead wants *contracts*, a side, a multiplier and
a valuation source.  :func:`project_leg` derives exactly that, purely and
without touching the leg:

``quantity``  contracts  = ``abs(leg.qty) / multiplier``
``signed_shares``        = ``±quantity × multiplier``  (equals ``leg.qty``)

This module is domain code: **it must not import flet** (architecture §2.2), so
the table and the future REST façade can share it.

Valuation precedence here stops at the market cache (states 1–5 of §5.4).  The
intrinsic fallback (step 6) belongs to ``pnl.resolve_value`` — it depends on the
underlying price and on the configured ``IB_ALLOW_INTRINSIC_FALLBACK`` switch —
so a leg with no mark reads ``ENTRY`` until the P/L layer resolves it.  That is
deliberate: one resolver, one number, no second implementation to drift.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone
from typing import Iterable, Literal

from . import symbology
from .models import Leg, MarketState, Portfolio

__all__ = [
    "QUOTE_STATES",
    "Greeks",
    "OptionLeg",
    "leg_id_for",
    "project_leg",
    "project_portfolio",
    "index_by_id",
    "parse_as_of",
]

#: Every value ``OptionLeg.valuation`` / ``MarketState.state`` may take.
QUOTE_STATES = ("LIVE", "DELAYED", "FROZEN", "CACHED", "INTRINSIC", "ENTRY", "UNRESOLVED")

#: ``MarketState.state`` values that originate from a live broker response.
_LIVE_STATES = frozenset({"LIVE", "DELAYED", "FROZEN"})

#: Sentinel expiry for legs whose symbol cannot be parsed (``date.min.isoformat()``).
_UNKNOWN_EXPIRY = date.min


@dataclass(frozen=True)
class Greeks:
    """Per-share option greeks; ``None`` means "not quoted"."""

    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None


@dataclass(frozen=True)
class OptionLeg:
    """Read-only projection of one persisted leg — the only shape the UI consumes."""

    leg_id: str
    sheet_row: int
    osi: str
    display_symbol: str
    root: str
    expiry: date
    right: Literal["CALL", "PUT"]
    strike: float
    side: Literal["LONG", "SHORT"]
    quantity: float  # CONTRACTS (may be fractional) = abs(qty)/multiplier
    multiplier: int
    entry_price: float | None
    mark: float | None
    bid: float | None
    ask: float | None
    last: float | None
    underlying: str | None
    underlying_price: float | None
    conid: int | None
    underlying_conid: int | None
    greeks: Greeks | None
    iv: float | None
    open_interest: float | None
    valuation: str  # one of QUOTE_STATES
    as_of: datetime | None
    flags: tuple[str, ...]

    @property
    def signed_contracts(self) -> float:
        """Contracts with the trade direction applied (``-10`` for short 10 lots)."""
        return self.quantity if self.side == "LONG" else -self.quantity

    @property
    def signed_shares(self) -> float:
        """Signed shares — numerically equal to the persisted ``Leg.qty``."""
        return self.signed_contracts * self.multiplier

    @property
    def is_unresolved(self) -> bool:
        return self.valuation == "UNRESOLVED"

    @property
    def is_complete(self) -> bool:
        """A usable entry premium exists (blank premium ⇒ incomplete, §5.4)."""
        return self.entry_price is not None


def leg_id_for(leg: Leg) -> str:
    """Stable identity of a leg: ``row:<sheet_row>``.

    Sheet rows are never renumbered inside a portfolio, so the id survives
    reordering, filtering and market ticks.  A workbook import replaces the whole
    portfolio (and clears groups), which is the only way an id changes meaning.
    """
    return f"row:{leg.sheet_row}"


def parse_as_of(state: MarketState | None) -> datetime | None:
    """Parse ``MarketState.as_of`` into an aware UTC datetime (tolerant)."""
    if state is None or not state.as_of:
        return None
    text = str(state.as_of).strip()
    if not text:
        return None
    try:
        moment = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc)


def _positive(*values: float | None) -> float | None:
    """First strictly positive value; ``0.0``/``None`` mean "unknown" (§4.1)."""
    for value in values:
        if value is None:
            continue
        try:
            number = float(value)
        except (TypeError, ValueError):
            continue
        if number > 0.0:
            return number
    return None


def _multiplier_of(market: MarketState, default_multiplier: int) -> int:
    try:
        candidate = int(market.multiplier or default_multiplier)
    except (TypeError, ValueError):
        return default_multiplier
    return candidate if candidate > 0 else default_multiplier


def _greeks_of(market: MarketState) -> Greeks | None:
    values = (market.delta, market.gamma, market.theta, market.vega)
    if all(value is None for value in values):
        return None
    return Greeks(delta=market.delta, gamma=market.gamma, theta=market.theta, vega=market.vega)


def _flag_list(
    *,
    parsed: symbology.ParsedSymbol | None,
    market: MarketState,
    qty: float,
    quantity: float,
    entry_price: float | None,
    mark: float | None,
) -> tuple[str, ...]:
    flags: list[str] = []
    if parsed is None:
        flags.append("INVALID_SYMBOL")
        flags.append("UNRESOLVED")
    if qty == 0:
        flags.append("ZERO_QTY")
    if quantity != int(quantity) and abs(quantity - round(quantity)) > 1e-9:
        flags.append("NON_STANDARD_SIZE")
    if entry_price is None:
        flags.append("ENTRY_MISSING")
    if mark is None:
        flags.append("NO_MARK")
    quality = (market.quality or "").strip()
    if quality[:1].upper() == "N":
        flags.append("NO_SUBSCRIPTION")
    if market.state == "DELAYED":
        flags.append("DELAYED")
    elif market.state == "FROZEN":
        flags.append("FROZEN")
    elif market.state == "CACHED":
        # Boot-time relabel of a persisted LIVE/DELAYED value (§4.2): displayable
        # but explicitly not fresh.
        flags.append("STALE")
    if parsed is not None and parsed.expiry < date.today():
        flags.append("EXPIRED")
    return tuple(flags)


def _valuation_of(parsed: symbology.ParsedSymbol | None, market: MarketState, mark: float | None) -> str:
    """Steps 1–5 (+ unresolved/entry) of the §5.4 precedence table."""
    if parsed is None:
        return "UNRESOLVED"
    if market.state in _LIVE_STATES and mark is not None:
        return market.state
    if mark is not None:
        return "CACHED"
    return "ENTRY"


def project_leg(leg: Leg, default_multiplier: int = 100) -> OptionLeg:
    """Project one persisted leg into the normalized contract view (pure)."""
    market = leg.market if isinstance(leg.market, MarketState) else MarketState()
    multiplier = _multiplier_of(market, default_multiplier)

    try:
        parsed = symbology.parse(leg.symbol)
    except symbology.SymbolParseError:
        parsed = None
    except (TypeError, ValueError):  # defensive: symbols come from a spreadsheet
        parsed = None

    qty = float(leg.qty or 0.0)
    quantity = abs(qty) / multiplier

    # §4.1: a live/cached market mark wins; the workbook's pasted quote blob is the
    # fallback so an offline boot still shows the sheet's own numbers.
    mark = market.mark if market.mark is not None else _positive(leg.visible.mark_price)
    underlying_price = _positive(market.underlying_price, leg.visible.underlying_price)

    return OptionLeg(
        leg_id=leg_id_for(leg),
        sheet_row=leg.sheet_row,
        osi=parsed.osi if parsed else "",
        display_symbol=leg.symbol or "",
        root=parsed.root if parsed else "",
        expiry=parsed.expiry if parsed else _UNKNOWN_EXPIRY,
        right=parsed.right if parsed else "CALL",  # type: ignore[arg-type]
        strike=parsed.strike if parsed else 0.0,
        side="LONG" if qty >= 0 else "SHORT",
        quantity=quantity,
        multiplier=multiplier,
        entry_price=leg.entry_price,
        mark=mark,
        bid=market.bid,
        ask=market.ask,
        last=market.last,
        underlying=parsed.root if parsed else None,
        underlying_price=underlying_price,
        conid=market.conid,
        underlying_conid=market.underlying_conid,
        greeks=_greeks_of(market),
        iv=market.iv,
        open_interest=market.open_interest,
        valuation=_valuation_of(parsed, market, mark),
        as_of=parse_as_of(market),
        flags=_flag_list(
            parsed=parsed,
            market=market,
            qty=qty,
            quantity=quantity,
            entry_price=leg.entry_price,
            mark=mark,
        ),
    )


def project_portfolio(portfolio: Portfolio, default_multiplier: int = 100) -> list[OptionLeg]:
    """Project every leg of ``portfolio`` in sheet order (blocks, then legs)."""
    return [project_leg(leg, default_multiplier) for leg in portfolio.all_legs()]


def index_by_id(legs: Iterable[OptionLeg]) -> dict[str, OptionLeg]:
    """``leg_id -> OptionLeg`` index; ids are unique per portfolio by construction."""
    return {leg.leg_id: leg for leg in legs}
