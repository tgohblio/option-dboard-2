"""Normalized options-chain data model and ticker/expiry coercion.

Framework-free on purpose: nothing here may import ``flet``, ``app_state``,
``yfinance`` or ``pandas`` (architecture spec §3.1 layer rules).  The record
and chain types are the *only* shape providers return and the UI renders;
both tracks code against the frozen names in this module.

Units (§4.2): prices are dollars per share; ``iv`` is in **percentage
points** (``41.7`` means 41.7 %) to match :attr:`otp_tracker.models.MarketState.iv`.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal

from .errors import CODE_INVALID_TICKER, CODE_UNKNOWN_EXPIRY, OptionsProviderError

__all__ = [
    "Right",
    "QUOTE_STATES",
    "RECORD_FLAGS",
    "CHAIN_FLAGS",
    "STALE_TRADE_DAYS",
    "OptionQuoteRecord",
    "OptionsChain",
    "ProviderInfo",
    "normalize_ticker",
    "coerce_expiry",
]

Right = Literal["CALL", "PUT"]

#: Mirrors otp_tracker.legs.QUOTE_STATES (kept as a literal copy; do not import legs).
QUOTE_STATES = ("LIVE", "DELAYED", "FROZEN", "CACHED", "INTRINSIC", "ENTRY", "UNRESOLVED")

RECORD_FLAGS = (
    "NO_QUOTE",                    # bid or ask missing/<= 0
    "IV_PLACEHOLDER",             # a raw IV was present but rejected by the trust rule
    "OI_MISSING",                 # open_interest is None
    "STALE_TRADE",                # last_trade_at older than STALE_TRADE_DAYS
    "NON_STANDARD_CONTRACT_SIZE", # contractSize present and != "REGULAR"
    "CACHED",                     # served from the provider's cache
    "STALE",                      # served from cache after a failed refresh
)
CHAIN_FLAGS = (
    "CACHED",          # the whole chain came from cache
    "STALE",           # attached to a stale fallback chain (via the error's .stale)
    "UNQUOTED_CHAIN",  # no record has a two-sided quote
    "MARKET_CLOSED",   # provider reports the underlying market is not in a regular session
    "PARTIAL",         # some listed strikes could not be resolved to a contract
)

#: Days of silence before a trade timestamp counts as stale (§9.5).
STALE_TRADE_DAYS = 5


def _merge_flags(existing: tuple[str, ...], added: tuple[str, ...]) -> tuple[str, ...]:
    """Append ``added`` flags without duplicating; existing order is preserved."""
    merged = list(existing)
    for flag in added:
        if flag not in merged:
            merged.append(flag)
    return tuple(merged)


@dataclass(frozen=True)
class OptionQuoteRecord:
    """One option contract. Prices are per share, in ``currency``."""

    contract_symbol: str              # OCC compact, e.g. "AAPL270115C00005000"
    underlying: str                   # normalised ticker, e.g. "AAPL", "^SPX"
    expiry: date                      # exchange-local calendar date
    right: Right                      # "CALL" | "PUT"
    strike: float                     # dollars, > 0

    bid: float | None = None
    ask: float | None = None
    last: float | None = None         # last trade, NOT a mark
    mark: float | None = None         # two-sided midpoint, else None
    volume: int | None = None
    open_interest: int | None = None
    iv: float | None = None           # PERCENT POINTS: 41.7 == 41.7 %  (see §4.2)
    in_the_money: bool | None = None

    multiplier: int = 100
    currency: str | None = None
    last_trade_at: datetime | None = None   # UTC-aware
    quote_state: str = "UNRESOLVED"         # one of QUOTE_STATES
    flags: tuple[str, ...] = ()             # from RECORD_FLAGS
    source: str = ""                        # provider_id, e.g. "ib" | "yahoo"

    @property
    def is_quoted(self) -> bool:
        """Two-sided quote: bid and ask both present and > 0."""
        return (
            self.bid is not None and self.ask is not None
            and self.bid > 0 and self.ask > 0
        )

    def with_cached(self) -> "OptionQuoteRecord":
        """A cached copy: ``quote_state="CACHED"`` plus the ``CACHED`` flag once."""
        return replace(
            self,
            quote_state="CACHED",
            flags=_merge_flags(self.flags, ("CACHED",)),
        )

    def with_flags(self, *flags: str) -> "OptionQuoteRecord":
        return replace(self, flags=_merge_flags(self.flags, flags))


@dataclass(frozen=True)
class OptionsChain:
    """All calls and puts for one ``(underlying, expiry)`` pair."""

    underlying: str
    expiry: date
    calls: tuple[OptionQuoteRecord, ...]
    puts: tuple[OptionQuoteRecord, ...]
    underlying_price: float | None = None
    underlying_price_time: datetime | None = None   # UTC-aware
    as_of: datetime | None = None                   # UTC fetch time
    source: str = ""                                # provider_id
    flags: tuple[str, ...] = ()                     # from CHAIN_FLAGS

    @property
    def is_empty(self) -> bool:
        return not self.calls and not self.puts

    @property
    def strikes(self) -> tuple[float, ...]:
        """Sorted ascending union of call and put strikes (numeric)."""
        return tuple(sorted({record.strike for record in self.rows()}))

    def rows(self) -> tuple[OptionQuoteRecord, ...]:
        """Calls then puts (each side keeps its own strike-sorted order)."""
        return self.calls + self.puts

    def with_cached(self) -> "OptionsChain":
        """Cached copy: every record becomes ``CACHED`` and the chain gains ``CACHED``."""
        return replace(
            self,
            calls=tuple(record.with_cached() for record in self.calls),
            puts=tuple(record.with_cached() for record in self.puts),
            flags=_merge_flags(self.flags, ("CACHED",)),
        )

    def with_flags(self, *flags: str) -> "OptionsChain":
        return replace(self, flags=_merge_flags(self.flags, flags))


@dataclass(frozen=True)
class ProviderInfo:
    """Descriptor the UI lists in the provider selector. Static per provider."""

    id: str
    display_name: str
    description: str = ""
    available: bool = True
    unavailable_reason: str | None = None


# --------------------------------------------------------------------------
# Input coercion (frozen helper names)
# --------------------------------------------------------------------------

_TICKER_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-^]{0,11}$")


def normalize_ticker(raw: Any) -> str:
    """Strip + upper-case a ticker. Malformed input raises before any network call.

    Accepts at most 12 characters from ``[A-Z0-9.^-]`` starting with a letter,
    digit or ``^`` (``" aapl "`` -> ``"AAPL"``, ``"^spx"` -> ``"^SPX"``).
    """
    if not isinstance(raw, str):
        raise OptionsProviderError(
            f"Ticker must be text, got {type(raw).__name__}",
            code=CODE_INVALID_TICKER,
        )
    text = raw.strip().upper()
    if not text or not _TICKER_RE.match(text):
        raise OptionsProviderError(
            f"{raw.strip()!r} is not a valid ticker symbol",
            code=CODE_INVALID_TICKER,
        )
    return text


def coerce_expiry(value: Any) -> date:
    """``date`` / ISO ``"YYYY-MM-DD"`` string -> ``date``; anything else raises.

    A ``datetime`` collapses to its calendar date via ``.date()``.
    """
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return date.fromisoformat(value.strip())
        except ValueError:
            raise OptionsProviderError(
                f"{value!r} is not an ISO expiry date (expected YYYY-MM-DD)",
                code=CODE_UNKNOWN_EXPIRY,
            ) from None
    raise OptionsProviderError(
        f"Expiry must be a date or an ISO date string, got {type(value).__name__}",
        code=CODE_UNKNOWN_EXPIRY,
    )