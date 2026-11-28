"""Decode IBKR wire values into typed quote data.

Nothing outside this module parses raw field IDs or IB's string formats.  The
rules are the ones frozen in architecture spec §8.5:

* ``31`` may carry a ``C`` (previous close) or ``H`` (halted) prefix,
* sizes may contain thousands separators and ``K``/``M`` suffixes,
* ``7633`` may be a fraction or a ``"41.7%"`` string,
* ``6509``'s first character classifies data quality,
* ``_updated`` is epoch milliseconds.

Sizes/percent parsing is shared with the fixture decoder so recorded fixtures
exercise exactly the production path.
"""

from __future__ import annotations

import math
from datetime import date, datetime, timezone
from typing import Any, Mapping

from ..models import MarketState
from .port import RawQuote

__all__ = [
    "parse_price",
    "parse_number",
    "parse_size",
    "parse_iv",
    "quality_class",
    "state_for_quality",
    "resolve_mark",
    "decode_market_state",
    "decode_underlying_price",
    "intrinsic_value",
    "derive_metrics",
    "is_stale",
    "parse_updated",
]

#: Mirrors ``legs.QUOTE_STATES``.  Kept as plain strings so decoding never
#: depends on the projection module.
_LIVE = "LIVE"
_DELAYED = "DELAYED"
_FROZEN = "FROZEN"
_CACHED = "CACHED"
_ENTRY = "ENTRY"

_MISSING_TEXT = {"", "-", "--", "n/a", "na", "nan", "none", "null", "<na>"}

_QUALITY_CLASSES = {
    "R": "live",
    "D": "delayed",
    "Z": "frozen",
    "Y": "frozen",
    "N": "none",
    "I": "incomplete",
    "V": "vdr",
}


def _to_text(raw: Any) -> str | None:
    if raw is None:
        return None
    if isinstance(raw, bool):
        return "1" if raw else "0"
    if isinstance(raw, (int, float)):
        if isinstance(raw, float) and not math.isfinite(raw):
            return None
        return repr(raw) if isinstance(raw, float) else str(raw)
    text = str(raw).strip()
    return text or None


def parse_number(raw: Any, *, percent: bool = False) -> float | None:
    """Parse an IB numeric string (commas, ``$``, ``%``, ``K``/``M`` suffixes)."""
    text = _to_text(raw)
    if text is None:
        return None
    lowered = text.lower()
    if lowered in _MISSING_TEXT:
        return None

    multiplier = 1.0
    if lowered.endswith("k"):
        multiplier = 1_000.0
        text = text[:-1]
    elif lowered.endswith("m"):
        multiplier = 1_000_000.0
        text = text[:-1]

    if percent:
        text = text.rstrip("%").strip()

    cleaned = text.replace(",", "").replace("$", "").replace(" ", "")
    if cleaned.startswith("+"):
        cleaned = cleaned[1:]
    if cleaned.lower() in _MISSING_TEXT:
        return None
    try:
        value = float(cleaned)
    except ValueError:
        return None
    if not math.isfinite(value):
        return None
    return value * multiplier


def parse_price(raw: Any) -> float | None:
    """Parse a price field, stripping IB's ``C`` / ``H`` prefixes.

    ``"C193.18"`` is yesterday's close, ``"H"`` means halted with no price; both
    are unusable as a live mark, so ``H`` alone becomes ``None`` while a
    prefixed number keeps its value.
    """
    text = _to_text(raw)
    if text is None:
        return None
    if text[0] in "CH" and len(text) > 1 and (text[1].isdigit() or text[1] in "+-."):
        text = text[1:]
    elif text in {"C", "H"}:
        return None
    return parse_number(text)


def parse_size(raw: Any) -> float | None:
    """Parse a size field (``"1,300"``, ``"1.2K"``, ``"3M"``)."""
    return parse_number(raw)


def parse_iv(raw: Any) -> float | None:
    """Parse implied volatility as a percentage number.

    IB sometimes returns ``"41.7%"`` and sometimes a bare fraction (``0.417``);
    both normalise to ``41.7``.  Values already greater than one are treated as
    percentages.
    """
    text = _to_text(raw)
    if text is None:
        return None
    had_percent = "%" in text
    value = parse_number(text, percent=True)
    if value is None:
        return None
    if had_percent or value > 1:
        return value
    return value * 100.0


def quality_class(code: Any) -> str:
    """Classify a raw ``6509`` value: live/delayed/frozen/none/incomplete/vdr."""
    text = _to_text(code)
    if text is None:
        return "unknown"
    return _QUALITY_CLASSES.get(text[0].upper(), "unknown")


def state_for_quality(code: Any, *, has_price: bool = True) -> str:
    """Map ``6509`` to one of the quote-state strings used by ``MarketState``."""
    text = _to_text(code)
    if text is None:
        return _LIVE if has_price else _ENTRY
    first = text[0].upper()
    if first == "R":
        return _LIVE
    if first in {"D", "V"}:
        return _DELAYED
    if first in {"Z", "Y"}:
        return _FROZEN
    if first in {"N", "I"}:
        return _CACHED
    return _LIVE if has_price else _ENTRY


def resolve_mark(fields: Mapping[str, Any], quote_mode: str = "mark") -> float | None:
    """Resolve the mark per the configured value mode with IB-style fallbacks."""
    mark = parse_price(fields.get("7635"))
    bid = parse_price(fields.get("84"))
    ask = parse_price(fields.get("86"))
    last = parse_price(fields.get("31"))
    midpoint = (bid + ask) / 2.0 if bid is not None and ask is not None else None

    mode = (quote_mode or "mark").lower()
    if mode == "midpoint":
        chain = (midpoint, mark, last)
    elif mode == "last":
        chain = (last, mark, midpoint)
    else:
        chain = (mark, midpoint, last)
    for candidate in chain:
        if candidate is not None and candidate > 0:
            return candidate
    return None


def parse_updated(value: Any) -> datetime | None:
    """Epoch milliseconds (IB ``_updated``) -> aware UTC datetime."""
    if value is None or value == "":
        return None
    try:
        millis = float(value)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(millis) or millis <= 0:
        return None
    # Some deployments return epoch seconds; 1e11 ms is year 5138, so a value
    # below that is almost certainly milliseconds already.
    if millis < 1e11:
        millis *= 1000.0
    return datetime.fromtimestamp(millis / 1000.0, tz=timezone.utc)


def decode_market_state(
    raw: RawQuote,
    *,
    multiplier: int = 100,
    quote_mode: str = "mark",
    source: str = "ib",
    received_at: datetime | None = None,
    underlying_conid: int | None = None,
) -> MarketState:
    """Turn one snapshot entry into a persisted :class:`MarketState`."""
    fields = raw.fields or {}
    quality = _to_text(fields.get("6509"))
    mark = resolve_mark(fields, quote_mode)
    has_price = any(
        parse_price(fields.get(key)) is not None for key in ("7635", "31", "84", "86")
    )
    state = state_for_quality(quality, has_price=has_price)

    now = received_at or datetime.now(tz=timezone.utc)
    updated = parse_updated(fields.get("_updated"))
    return MarketState(
        conid=raw.conid,
        multiplier=int(multiplier or 100),
        mark=mark,
        bid=parse_price(fields.get("84")),
        ask=parse_price(fields.get("86")),
        last=parse_price(fields.get("31")),
        bid_size=parse_size(fields.get("88")),
        ask_size=parse_size(fields.get("85")),
        underlying_conid=underlying_conid,
        iv=parse_iv(fields.get("7633")),
        delta=parse_number(fields.get("7308")),
        gamma=parse_number(fields.get("7309")),
        theta=parse_number(fields.get("7310")),
        vega=parse_number(fields.get("7311")),
        open_interest=parse_number(fields.get("7638")),
        quality=quality,
        state=state,
        as_of=updated.isoformat() if updated else None,
        received_at=now.isoformat(),
        source=source,
        error=None,
    )


def decode_underlying_price(raw: RawQuote, quote_mode: str = "mark") -> float | None:
    """Underlying snapshot -> per-share price (mark → last → midpoint)."""
    fields = raw.fields or {}
    price = resolve_mark(fields, quote_mode)
    if price is None:
        price = parse_price(fields.get("31"))
    return price


def intrinsic_value(right: str | None, strike: float | None, underlying: float | None) -> float | None:
    """Intrinsic value per share, or ``None`` when either input is unknown."""
    if strike is None or underlying is None or strike <= 0 or underlying <= 0:
        return None
    if (right or "").upper().startswith("C"):
        return max(0.0, underlying - strike)
    return max(0.0, strike - underlying)


def derive_metrics(
    *,
    mark: float | None,
    underlying_price: float | None,
    strike: float | None,
    right: str | None,
    expiry: date | None,
    today: date | None = None,
) -> dict[str, Any]:
    """Derived per-leg display metrics (DTE, ITM, intrinsic, extrinsic)."""
    reference = today or datetime.now(tz=timezone.utc).date()
    dte = (expiry - reference).days if expiry else None
    intrinsic = intrinsic_value(right, strike, underlying_price)
    itm = bool(intrinsic and intrinsic > 0)
    ev = None
    if mark is not None and intrinsic is not None:
        ev = max(0.0, mark - intrinsic)
    return {"dte": dte, "itm": itm, "intrinsic": intrinsic, "ev": ev}


def _as_datetime(value: Any) -> datetime | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def is_stale(
    as_of: str | datetime | None,
    received_at: str | datetime | None,
    stale_after: float,
    *,
    now: datetime | None = None,
) -> bool:
    """True when the exchange timestamp trails local receipt by ``stale_after``.

    When ``as_of`` is missing the quote cannot prove freshness, so it counts as
    stale as soon as ``stale_after`` has elapsed since receipt.
    """
    if stale_after <= 0:
        return False
    current = now or datetime.now(tz=timezone.utc)
    received = _as_datetime(received_at) or current
    observed = _as_datetime(as_of)
    reference = observed or received
    return (received - reference).total_seconds() > stale_after or (
        current - reference
    ).total_seconds() > stale_after
