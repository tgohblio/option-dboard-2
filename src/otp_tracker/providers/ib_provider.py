"""``IbOptionsProvider`` ("ib") — the existing IB market layer wrapped read-only (§8).

The same transport, the same ``/iserver/secdef/{search,strikes,info}`` endpoints
the contract resolver already calls, ``IbRestAdapter.snapshots()`` for quotes
and ``market.decode`` for wire parsing.  **Nothing in ``market/**`` changes**;
this module only reads those seams, so the wire rules stay in one place and the
provider is testable offline with the ``FakeTransport`` pattern of
``tests/test_ib_adapter.py``.

Request budgets (§8.2/§8.3): expirations cost ``1 search + Σ_months (1 strikes
+ ≤2 info)`` amortised by a 1 h cache; a chain costs ``1 strikes + 2·N info + 2
snapshot calls`` amortised by a 60 s cache.  ``list_expirations`` runs only on
user action — never on a timer.
"""

from __future__ import annotations

import logging
import re
import time
from datetime import date, datetime, timezone
from typing import Any, Iterable, Mapping

from .. import symbology
from ..market import decode
from ..market.contracts import normalise_maturity
from ..market.errors import (
    IbConfigError,
    IbContractUnresolved,
    IbError,
    IbForbidden,
    IbGatewayUnreachable,
    IbProtocolError,
    IbRateLimited,
    IbSessionRequired,
    IbTlsError,
    IbTimeout,
    redact,
)
from ..market.service import DEFAULT_FIELDS, UNDERLYING_FIELDS
from .base import OptionsDataProvider
from .cache import TTLCache
from .config import ProviderConfig
from .errors import (
    CODE_EMPTY_CHAIN,
    CODE_FORBIDDEN,
    CODE_NETWORK,
    CODE_NO_OPTIONS,
    CODE_NOT_AUTHENTICATED,
    CODE_PROTOCOL,
    CODE_RATE_LIMITED,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_TICKER,
    OptionsProviderError,
)
from .models import (
    QUOTE_STATES,
    OptionQuoteRecord,
    OptionsChain,
    coerce_expiry,
    normalize_ticker,
)
from .registry import IB_DESCRIPTION

__all__ = ["IbOptionsProvider"]

#: Reused verbatim from ``market.contracts._section_months`` (which stays
#: untouched — §8.2 step 4); keeps month-token parsing in one shape.
_MONTH_RE = re.compile(r"[A-Z]{3}\d{2}")

_MONTH_ORDER = {
    name: index
    for index, name in enumerate(
        (
            "JAN", "FEB", "MAR", "APR", "MAY", "JUN",
            "JUL", "AUG", "SEP", "OCT", "NOV", "DEC",
        ),
        start=1,
    )
}


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        number = float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
    if number != number or number in (float("inf"), float("-inf")):  # NaN / inf
        return None
    return number


def _positive_or_none(value: float | None) -> float | None:
    """Zero/negative prices are missing, not $0.00 (§4.1 rule 2)."""
    if value is None or value <= 0:
        return None
    return float(value)


def _month_sort_key(token: str) -> tuple[int, int]:
    """"JUL22" -> (2022, 7): chronological order for MMMYY tokens."""
    try:
        year = 2000 + int(token[3:])
    except ValueError:
        year = 0
    return (year, _MONTH_ORDER.get(token[:3], 0))


def _section_months(item: Mapping[str, Any]) -> set[str]:
    """Collect ``MMMYY`` tokens advertised by an ``secdef/search`` result.

    Copied from ``market.contracts._section_months`` (frozen there; this module
    must not edit ``contracts.py`` — §8.2 step 4).
    """
    found: set[str] = set()
    for section in item.get("sections") or []:
        if not isinstance(section, Mapping):
            continue
        if str(section.get("secType", "")).upper() != "OPT":
            continue
        months = section.get("months") or section.get("month") or ""
        if isinstance(months, (list, tuple)):
            tokens: Iterable[str] = (str(m) for m in months)
        else:
            tokens = re.split(r"[;,|]", str(months))
        for token in tokens:
            token = token.strip().upper()
            if _MONTH_RE.fullmatch(token):
                found.add(token)
    return found


def _pick_stock(results: Iterable[Any], symbol: str) -> Mapping[str, Any] | None:
    """Same selection rule as ``ContractResolver._pick_stock`` (§8.2 step 3)."""
    candidates = [item for item in results if isinstance(item, Mapping)]
    exact = [
        item
        for item in candidates
        if str(item.get("symbol") or "").strip().upper() == symbol
    ]
    for item in exact or candidates:
        if _to_int(item.get("conid")) is not None:
            return item
    return None


def _parse_maturity(value: Any) -> date | None:
    text = normalise_maturity(value)
    if len(text) != 8 or not text.isdigit():
        return None
    try:
        return datetime.strptime(text, "%Y%m%d").date()
    except ValueError:
        return None


def _parse_iso_datetime(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


class IbOptionsProvider(OptionsDataProvider):
    """Options chains over the IBKR Client Portal Gateway (read-only reuse)."""

    provider_id = "ib"
    display_name = "Interactive Brokers"
    description = IB_DESCRIPTION

    #: Availability reasons (§8.1 table — frozen copy).
    REASON_GATEWAY = "IB chain data needs a live Client Portal Gateway (IB_MODE=cpgw)."
    REASON_OFF = "IB live data is disabled (IB_MODE=off)."
    REASON_FIXTURE = "fixture mode has no recorded option chain."

    def __init__(
        self,
        adapter: Any | None = None,            # IbRestAdapter (duck-typed: .resolver, .snapshots, .source_name)
        *,
        config: Any | None = None,             # IbConfig; defaults to getattr(adapter, "config", None)
        provider_config: ProviderConfig | None = None,  # TTLs (§10.2); default ProviderConfig()
        cache: TTLCache | None = None,
        clock: Any = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        self.adapter = adapter
        self.config = config if config is not None else getattr(adapter, "config", None)
        self.provider_config = provider_config or ProviderConfig()
        self._cache = cache if cache is not None else TTLCache(clock=clock)
        self._clock = clock
        self.log = logger or logging.getLogger(__name__)

    # ------------------------------------------------------------------ availability
    def is_available(self) -> tuple[bool, str | None]:
        """Local, synchronous, network-free (§5.2/§8.1)."""
        source = getattr(self.adapter, "source_name", None)
        mode = str(getattr(self.config, "mode", "") or "").lower()
        if source == "ib" and mode == "cpgw":
            return True, None
        if mode == "off" or source == "off":
            return False, self.REASON_OFF
        if mode == "fixture" or source == "fixture":
            return False, self.REASON_FIXTURE
        return False, self.REASON_GATEWAY

    def _require_available(self) -> None:
        available, reason = self.is_available()
        if not available:
            raise OptionsProviderError(
                reason or "IB chain data is unavailable.",
                code=CODE_UNAVAILABLE,
                provider_id=self.provider_id,
            )

    # -------------------------------------------------------------------------- data
    def list_expirations(self, ticker: str) -> tuple[date, ...]:
        self._require_available()
        symbol = normalize_ticker(ticker)
        try:
            cached, fresh = self._cache.get(("exp", symbol))
            if fresh and isinstance(cached, Mapping) and cached.get("expiries"):
                return tuple(cached["expiries"])
            entry = self._fetch_expirations(symbol)
        except OptionsProviderError:
            raise
        except IbError as exc:
            raise self._map_ib_error(exc) from exc
        except Exception as exc:  # noqa: BLE001 - §5.1 rule 4: never raw upstream
            raise self._wrap_unexpected(exc) from exc
        self._cache.put(
            ("exp", symbol), entry, self.provider_config.ib_expirations_ttl_seconds
        )
        return tuple(entry["expiries"])

    def get_chain(self, ticker: str, expiry: date) -> OptionsChain:
        self._require_available()
        symbol = normalize_ticker(ticker)
        exp = coerce_expiry(expiry)
        key = ("chain", symbol, exp)
        try:
            cached, fresh = self._cache.get(key)
            if fresh and isinstance(cached, OptionsChain):
                return cached.with_cached()
            chain = self._fetch_chain(symbol, exp)
        except OptionsProviderError as exc:
            self._attach_stale(exc, symbol, exp)
            raise
        except IbError as exc:
            mapped = self._map_ib_error(exc)
            self._attach_stale(mapped, symbol, exp)
            raise mapped from exc
        except Exception as exc:  # noqa: BLE001 - §5.1 rule 4
            mapped = self._wrap_unexpected(exc)
            self._attach_stale(mapped, symbol, exp)
            raise mapped from exc
        self._cache.put(key, chain, self.provider_config.ib_chain_ttl_seconds)
        return chain

    # --------------------------------------------------------------------- lifecycle
    def clear_cache(self) -> None:
        self._cache.clear()

    # -------------------------------------------------------------------- internals
    def _transport(self):
        """``adapter.resolver.transport`` (§8); the adapter's own attr is the fallback."""
        transport = getattr(getattr(self.adapter, "resolver", None), "transport", None)
        if transport is None and self.adapter is not None:
            transport = getattr(self.adapter, "transport", None)
        if transport is None:
            raise OptionsProviderError(
                "The IB adapter exposes no transport",
                code=CODE_UNAVAILABLE,
                provider_id=self.provider_id,
            )
        return transport

    # -- expirations ------------------------------------------------------------
    def _fetch_expirations(self, symbol: str) -> dict[str, Any]:
        transport = self._transport()

        # Step 3: stock lookup.  An unresolved contract *here* means the ticker
        # itself is unknown (§6.3); anywhere later it means "no options".
        try:
            results = transport.get(
                "/iserver/secdef/search", {"symbol": symbol, "secType": "STK"}
            )
        except IbContractUnresolved as exc:
            raise OptionsProviderError(
                f"IB knows no stock contract for {symbol!r}",
                code=CODE_UNKNOWN_TICKER,
                provider_id=self.provider_id,
                detail=redact(str(exc)),
            ) from exc
        if not isinstance(results, list):
            raise OptionsProviderError(
                "secdef/search returned an unexpected shape",
                code=CODE_PROTOCOL,
                provider_id=self.provider_id,
            )
        stock = _pick_stock(results, symbol)
        if stock is None:
            raise OptionsProviderError(
                f"IB knows no stock contract for {symbol!r}",
                code=CODE_UNKNOWN_TICKER,
                provider_id=self.provider_id,
            )
        underlying_conid = _to_int(stock.get("conid"))
        if underlying_conid is None:
            raise OptionsProviderError(
                f"IB returned no conid for underlying {symbol!r}",
                code=CODE_PROTOCOL,
                provider_id=self.provider_id,
            )

        months = sorted(_section_months(stock), key=_month_sort_key)
        if not months:
            raise OptionsProviderError(
                f"{symbol} has no listed option sections",
                code=CODE_NO_OPTIONS,
                provider_id=self.provider_id,
            )

        expiries: set[date] = set()
        months_by_token: dict[str, list[date]] = {}
        for token in months:
            strikes = transport.get(
                "/iserver/secdef/strikes",
                {
                    "conid": underlying_conid,
                    "secType": "OPT",
                    "month": token,
                    "exchange": "SMART",
                },
            )
            if not isinstance(strikes, Mapping):
                raise OptionsProviderError(
                    "secdef/strikes returned an unexpected shape",
                    code=CODE_PROTOCOL,
                    provider_id=self.provider_id,
                )
            token_dates: set[date] = set()
            for strike_raw, right in self._probe_strikes(strikes):
                records = transport.get(
                    "/iserver/secdef/info",
                    {
                        "conid": underlying_conid,
                        "secType": "OPT",
                        "month": token,
                        "strike": strike_raw,
                        "right": right,
                        "exchange": "SMART",
                    },
                )
                if not isinstance(records, list):
                    raise OptionsProviderError(
                        "secdef/info returned an unexpected shape",
                        code=CODE_PROTOCOL,
                        provider_id=self.provider_id,
                    )
                for record in records:
                    if not isinstance(record, Mapping):
                        continue
                    maturity = _parse_maturity(record.get("maturityDate"))
                    if maturity is None:
                        continue
                    token_dates.add(maturity)
                    expiries.add(maturity)
            if token_dates:
                months_by_token[token] = sorted(token_dates)

        if not expiries:
            raise OptionsProviderError(
                f"No option expiries listed for {symbol}",
                code=CODE_NO_OPTIONS,
                provider_id=self.provider_id,
            )
        return {
            "expiries": tuple(sorted(expiries)),
            "months": months_by_token,
            "underlying_conid": underlying_conid,
        }

    @staticmethod
    def _probe_strikes(strikes: Mapping[str, Any]) -> list[tuple[str, str]]:
        """Up to two probes: the lowest call and the lowest put (§8.2 step 5).

        ``secdef/info`` is the only endpoint revealing exact maturities and it
        requires a strike; IB's month strike grid is the union across
        maturities, so call+put probes are the documented compromise.  The raw
        payload values are sent back verbatim (IB parses them as floats).
        """
        probes: list[tuple[str, str]] = []
        for side, right in (("call", "C"), ("put", "P")):
            best_raw: Any = None
            best_value: float | None = None
            for raw in strikes.get(side) or []:
                value = _to_float(raw)
                if value is None or value <= 0:
                    continue
                if best_value is None or value < best_value:
                    best_raw, best_value = raw, value
            if best_raw is not None:
                probes.append((best_raw if isinstance(best_raw, str) else str(best_raw), right))
        return probes

    # -- chain -------------------------------------------------------------------
    def _fetch_chain(self, symbol: str, exp: date) -> OptionsChain:
        transport = self._transport()
        now = datetime.now(timezone.utc)

        entry, fresh = self._cache.get(("exp", symbol))
        if not fresh or not isinstance(entry, Mapping) or "underlying_conid" not in entry:
            entry = self._fetch_expirations(symbol)
            self._cache.put(
                ("exp", symbol), entry, self.provider_config.ib_expirations_ttl_seconds
            )
        if exp not in entry["expiries"]:
            raise OptionsProviderError(
                f"Expiry {exp.isoformat()} is not listed for {symbol}",
                code=CODE_UNKNOWN_EXPIRY,
                provider_id=self.provider_id,
            )
        underlying_conid = int(entry["underlying_conid"])

        month = f"{exp:%b%y}".upper()  # same token as contracts._month_token
        strikes = transport.get(
            "/iserver/secdef/strikes",
            {
                "conid": underlying_conid,
                "secType": "OPT",
                "month": month,
                "exchange": "SMART",
            },
        )
        if not isinstance(strikes, Mapping):
            raise OptionsProviderError(
                "secdef/strikes returned an unexpected shape",
                code=CODE_PROTOCOL,
                provider_id=self.provider_id,
            )

        # Step 5: resolve one contract per listed strike at the exact maturity.
        contracts: list[tuple[str, float, int, int]] = []  # (right, strike, conid, multiplier)
        seen_conids: set[int] = set()
        partial = False
        maturity_text = f"{exp:%Y%m%d}"
        for side, right in (("call", "CALL"), ("put", "PUT")):
            right_code = "C" if side == "call" else "P"
            for strike_raw in strikes.get(side) or []:
                strike_value = _to_float(strike_raw)
                if strike_value is None or strike_value <= 0:
                    partial = True  # unparseable listed strike: cannot resolve
                    continue
                query_strike = (
                    strike_raw if isinstance(strike_raw, str) else str(strike_raw)
                )
                records = transport.get(
                    "/iserver/secdef/info",
                    {
                        "conid": underlying_conid,
                        "secType": "OPT",
                        "month": month,
                        "strike": query_strike,
                        "right": right_code,
                        "exchange": "SMART",
                    },
                )
                if not isinstance(records, list):
                    raise OptionsProviderError(
                        "secdef/info returned an unexpected shape",
                        code=CODE_PROTOCOL,
                        provider_id=self.provider_id,
                    )
                match: Mapping[str, Any] | None = None
                for record in records:
                    if not isinstance(record, Mapping):
                        continue
                    maturity = _parse_maturity(record.get("maturityDate"))
                    if maturity is None or maturity != exp:
                        continue
                    record_strike = _to_float(record.get("strike"))
                    if record_strike is None or abs(record_strike - strike_value) >= 1e-6:
                        continue
                    if not str(record.get("right", right_code)).upper().startswith(right_code):
                        continue
                    match = record
                    break
                if match is None:
                    partial = True  # strike listed but no contract for this maturity
                    continue
                conid = _to_int(match.get("conid"))
                if conid is None or conid in seen_conids:
                    partial = True
                    continue
                seen_conids.add(conid)
                multiplier = _to_int(match.get("multiplier")) or 100
                contracts.append((right, strike_value, conid, multiplier))

        if not contracts:
            raise OptionsProviderError(
                f"IB returned no contracts for {symbol} {exp.isoformat()}",
                code=CODE_EMPTY_CHAIN,
                provider_id=self.provider_id,
                retryable=True,
            )

        # Step 6: two snapshot calls (quotes + underlying); the adapter chunks
        # and pre-flights internally.
        adapter = self.adapter
        conids = [conid for _, _, conid, _ in contracts]
        raw = adapter.snapshots(conids, DEFAULT_FIELDS)
        underlying_raw = adapter.snapshots([underlying_conid], UNDERLYING_FIELDS)

        quote_mode = str(getattr(self.config, "quote_mode", "mark") or "mark")
        underlying_price: float | None = None
        underlying_price_time: datetime | None = None
        underlying_quote = (
            underlying_raw.get(underlying_conid)
            if isinstance(underlying_raw, Mapping)
            else None
        )
        if underlying_quote is not None:
            underlying_ms = decode.decode_market_state(
                underlying_quote, source="ib", received_at=now
            )
            underlying_price = decode.decode_underlying_price(underlying_quote, quote_mode)
            underlying_price_time = _parse_iso_datetime(underlying_ms.as_of)

        # Steps 7-9: decode every contract into a normalized record.
        call_records: list[OptionQuoteRecord] = []
        put_records: list[OptionQuoteRecord] = []
        quoted_any = False
        for right, strike, conid, multiplier in contracts:
            quote = raw.get(conid) if isinstance(raw, Mapping) else None
            if quote is None:
                # Missing conid in the snapshot: emit an unquoted record rather
                # than silently dropping the strike (§8.3 step 6).
                bid = ask = last = mark = iv = None
                open_interest: int | None = None
                state = "UNRESOLVED"
            else:
                ms = decode.decode_market_state(
                    quote,
                    multiplier=multiplier,
                    quote_mode=quote_mode,
                    source="ib",
                    received_at=now,
                    underlying_conid=underlying_conid,
                )
                bid = _positive_or_none(ms.bid)
                ask = _positive_or_none(ms.ask)
                last = _positive_or_none(ms.last)
                # §8.4: trust decode.resolve_mark's mode precedence; never fall
                # back to `last`.  Zero/negative marks are missing (§4.1 r.2).
                mark = _positive_or_none(ms.mark)
                iv = ms.iv
                open_interest = (
                    int(ms.open_interest) if ms.open_interest is not None else None
                )
                state = ms.state if ms.state in QUOTE_STATES else "UNRESOLVED"

            quoted = bid is not None and ask is not None
            quoted_any = quoted_any or quoted
            intrinsic = decode.intrinsic_value(
                "C" if right == "CALL" else "P", strike, underlying_price
            )
            itm = None if underlying_price is None else bool(intrinsic is not None and intrinsic > 0)

            flags: list[str] = []
            if not quoted:
                flags.append("NO_QUOTE")
            if open_interest is None:
                flags.append("OI_MISSING")
            if multiplier != 100:
                flags.append("NON_STANDARD_CONTRACT_SIZE")

            record = OptionQuoteRecord(
                contract_symbol=symbology.format_osi(symbol, exp, right, strike),
                underlying=symbol,
                expiry=exp,
                right=right,  # type: ignore[arg-type]
                strike=strike,
                bid=bid,
                ask=ask,
                last=last,
                mark=mark,
                volume=None,  # IB field 87 is not decoded today (§17)
                open_interest=open_interest,
                iv=iv,
                in_the_money=itm,
                multiplier=multiplier,
                currency="USD",  # snapshots carry no currency field (§8.4)
                last_trade_at=None,
                quote_state=state,
                flags=tuple(flags),
                source=self.provider_id,
            )
            (call_records if right == "CALL" else put_records).append(record)

        chain_flags: list[str] = []
        if not quoted_any:
            chain_flags.append("UNQUOTED_CHAIN")
        if partial:
            chain_flags.append("PARTIAL")

        return OptionsChain(
            underlying=symbol,
            expiry=exp,
            calls=tuple(sorted(call_records, key=lambda record: record.strike)),
            puts=tuple(sorted(put_records, key=lambda record: record.strike)),
            underlying_price=underlying_price,
            underlying_price_time=underlying_price_time,
            as_of=now,
            source=self.provider_id,
            flags=tuple(chain_flags),
        )

    # ------------------------------------------------------------- error translation
    def _map_ib_error(self, exc: IbError, *, unresolved_code: str = CODE_NO_OPTIONS) -> OptionsProviderError:
        """§6.3 IB mapping table. Never let an ``IbError`` escape the boundary."""
        detail = redact(str(exc))
        common = {"provider_id": self.provider_id, "detail": detail}
        if isinstance(exc, IbSessionRequired):
            return OptionsProviderError(
                "IB session required — log in to the Client Portal Gateway.",
                code=CODE_NOT_AUTHENTICATED,
                **common,
            )
        if isinstance(exc, IbForbidden):
            return OptionsProviderError(
                "IB refused the request (entitlement or account).",
                code=CODE_FORBIDDEN,
                **common,
            )
        if isinstance(exc, IbRateLimited):
            wait = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 60.0
            return OptionsProviderError(
                f"IB rate limit hit — retry in {wait:.0f}s",
                code=CODE_RATE_LIMITED,
                retryable=True,
                retry_after=float(wait),
                **common,
            )
        if isinstance(exc, (IbGatewayUnreachable, IbTlsError, IbTimeout)):
            return OptionsProviderError(
                "Network error reaching the IB gateway.", code=CODE_NETWORK, **common
            )
        if isinstance(exc, IbConfigError):
            return OptionsProviderError(
                f"IB configuration unusable ({exc.code}).", code=CODE_UNAVAILABLE, **common
            )
        if isinstance(exc, IbContractUnresolved):
            return OptionsProviderError(str(exc), code=unresolved_code, **common)
        if isinstance(exc, IbProtocolError):
            return OptionsProviderError(
                "Unexpected IB response.", code=CODE_PROTOCOL, **common
            )
        # Other IbError subclasses (e.g. IbServerError): exc.code rides in detail.
        return OptionsProviderError(
            f"IB failure ({exc.code}).", code=CODE_PROTOCOL, **common
        )

    def _wrap_unexpected(self, exc: BaseException) -> OptionsProviderError:
        self.log.exception("unexpected IB provider failure")
        return OptionsProviderError(
            "Unexpected IB provider failure",
            code=CODE_PROTOCOL,
            provider_id=self.provider_id,
            detail=type(exc).__name__,
        )

    def _attach_stale(self, exc: OptionsProviderError, symbol: str, exp: date) -> None:
        """§6.2 rule 4: NETWORK/RATE_LIMITED failures carry the last good chain."""
        if exc.code not in (CODE_NETWORK, CODE_RATE_LIMITED):
            return
        previous, _fresh = self._cache.get(("chain", symbol, exp))
        if isinstance(previous, OptionsChain):
            exc.stale = previous.with_flags("STALE")