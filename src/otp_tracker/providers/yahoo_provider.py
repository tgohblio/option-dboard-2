"""``YahooFinanceProvider`` ("yahoo") — delayed chains from Yahoo via yfinance (§9).

Layer rules honoured here (§3.1): this is the **only** network-capable module
outside ``market/transport.py``, and ``yfinance``/``pandas`` are imported lazily
inside :class:`YFinanceClient` — never at module import time, so the app starts
(and the UI track stays testable) without the dependency installed.

Design decisions frozen by the architecture spec (deviations from the
yfinance brief, §0 of the design doc):

* ``iv`` is stored in **percentage points** (``41.7`` == 41.7 %) to match
  :attr:`otp_tracker.models.MarketState.iv`;
* error codes are the provider-agnostic ``PROVIDER_*`` vocabulary;
* **no long inline retries**: a 429 blocks the instance until the ladder wait
  elapses (30 s .. 900 s) instead of sleeping inside a request. An interactive
  click must never block a worker thread for minutes.
"""

from __future__ import annotations

import importlib.util
import logging
import math
import threading
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from typing import Any, Callable, Mapping, Protocol, Sequence, runtime_checkable

from .. import symbology
from ..market.errors import redact
from .base import OptionsDataProvider
from .cache import TTLCache
from .config import ProviderConfig
from .errors import (
    CODE_EMPTY_CHAIN,
    CODE_INVALID_TICKER,
    CODE_NETWORK,
    CODE_NO_OPTIONS,
    CODE_PROTOCOL,
    CODE_RATE_LIMITED,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_EXPIRY,
    CODE_UNKNOWN_TICKER,
    OptionsProviderError,
)
from .models import STALE_TRADE_DAYS, OptionQuoteRecord, OptionsChain, coerce_expiry, normalize_ticker
from .registry import YAHOO_DESCRIPTION

__all__ = [
    "YahooClient",
    "YahooChainPayload",
    "YFinanceClient",
    "YahooFinanceProvider",
]


@runtime_checkable
class YahooClient(Protocol):
    """The seam every client (real or fake) implements (§9.2, frozen names)."""

    def expirations(self, ticker: str) -> Sequence[str]: ...

    def chain(self, ticker: str, expiry_iso: str) -> "YahooChainPayload": ...

    def info(self, ticker: str) -> Mapping[str, Any]: ...


@dataclass(frozen=True)
class YahooChainPayload:
    """yfinance's Options namedtuple flattened to plain Python values.

    ``None`` frames mean ``Options(calls=None, puts=None, underlying=None)`` —
    an empty payload, which the provider reports as ``CODE_EMPTY_CHAIN``.
    """

    calls: Sequence[Mapping[str, Any]] | None
    puts: Sequence[Mapping[str, Any]] | None
    underlying: Mapping[str, Any] | None


# --------------------------------------------------------------------------
# Value coercion helpers (defensive: a row may carry NaN floats, numpy scalars
# or strings depending on which client produced it).
# --------------------------------------------------------------------------

def _finite_float(value: Any) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return None
    else:
        item = getattr(value, "item", None)  # numpy scalar
        if callable(item):
            try:
                inner = value.item()
            except (ValueError, TypeError):
                return None
            return _finite_float(inner) if not isinstance(inner, bool) else None
        return None
    if not math.isfinite(number):
        return None
    return number


def _positive(value: Any) -> float | None:
    """Prices/sizes: zero-or-below is missing, not $0.00 (§4.1 rule 2)."""
    number = _finite_float(value)
    if number is None or number <= 0:
        return None
    return number


def _optional_int(value: Any) -> int | None:
    number = _finite_float(value)
    if number is None:
        return None
    try:
        return int(number)
    except (OverflowError, ValueError):
        return None


def _bool_or_none(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    if isinstance(value, float) and not math.isfinite(value):
        return None  # NaN / inf sentinels mean "unknown"
    item = getattr(value, "item", None)  # numpy scalar (np.bool_, np.float64, ...)
    if callable(item):
        try:
            converted = value.item()
        except (ValueError, TypeError):
            return None
        if isinstance(converted, float) and not math.isfinite(converted):
            return None
        try:
            return bool(converted)
        except (TypeError, ValueError):
            return None
    try:
        return bool(value)
    except (TypeError, ValueError):
        return None


def _parse_trade_timestamp(value: Any) -> datetime | None:
    """ISO string / datetime -> UTC-aware datetime; anything else -> None."""
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    elif isinstance(value, str):
        try:
            parsed = datetime.fromisoformat(value.strip())
        except ValueError:
            return None
    else:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


# --------------------------------------------------------------------------
# The real client — the only place yfinance/pandas are ever imported.
# --------------------------------------------------------------------------
class YFinanceClient:
    """Real :class:`YahooClient` over ``yfinance==1.9.0``.

    Constructs a **new** ``yf.Ticker`` per call and never caches one (yfinance
    caches ``.options`` forever per instance).  ``_load()`` imports the
    dependencies lazily and sets ``yf.config.network.retries = 2`` once; no
    custom ``requests.Session`` is ever passed (1.9.0 rejects those).
    """

    def __init__(self, *, logger: logging.Logger | None = None) -> None:
        self.log = logger or logging.getLogger(__name__)
        self._loaded = False
        self._yf: Any = None
        self._pd: Any = None
        self._rate_limit_cls: type[BaseException] | None = None
        self._data_exception_cls: type[BaseException] | None = None
        self._net_types: tuple[type[BaseException], ...] = ()
        self._net_types_tried = False

    # -- loading ----------------------------------------------------------------
    def _load(self) -> None:
        if self._loaded:
            return
        try:
            import yfinance as yf
        except ImportError as exc:
            raise OptionsProviderError(
                "yfinance is not installed — run: uv add yfinance==1.9.0",
                code=CODE_UNAVAILABLE,
                provider_id="yahoo",
            ) from exc
        try:
            import pandas as pd
        except ImportError as exc:  # pragma: no cover - yfinance requires pandas
            raise OptionsProviderError(
                "pandas is not installed (required by yfinance)",
                code=CODE_UNAVAILABLE,
                provider_id="yahoo",
            ) from exc

        try:
            from yfinance.exceptions import YFDataException, YFRateLimitError

            self._rate_limit_cls = YFRateLimitError
            self._data_exception_cls = YFDataException
        except ImportError:  # pragma: no cover - exception module moved upstream
            self.log.debug("yfinance.exceptions unavailable; using generic mapping")

        try:
            # Transient transport errors only; 429s bypass this loop entirely.
            yf.config.network.retries = 2
        except Exception:  # noqa: BLE001 - config knob is best-effort
            self.log.debug("could not set yf.config.network.retries", exc_info=True)

        self._yf = yf
        self._pd = pd
        self._loaded = True

    def _network_exception_types(self) -> tuple[type[BaseException], ...]:
        if not self._net_types_tried:
            self._net_types_tried = True
            try:
                from curl_cffi.requests import exceptions as cx

                names = (
                    "ConnectionError", "ConnectTimeout", "ReadTimeout", "Timeout",
                    "SSLError", "ChunkedEncodingError", "RemoteDisconnected",
                )
                self._net_types = tuple(
                    candidate
                    for name in names
                    for candidate in (getattr(cx, name, None),)
                    if isinstance(candidate, type) and issubclass(candidate, BaseException)
                )
            except Exception:  # noqa: BLE001 - OSError fallback covers us
                self._net_types = ()
        return self._net_types

    # -- translation -------------------------------------------------------------
    def _translate(self, exc: BaseException) -> OptionsProviderError:
        """Upstream exception -> the generic contract (§6.3 yahoo table)."""
        detail = redact(str(exc))
        common: dict[str, Any] = {"provider_id": "yahoo", "detail": detail}

        rate_cls = self._rate_limit_cls
        if rate_cls is not None and isinstance(exc, rate_cls):
            return OptionsProviderError(
                "Yahoo rate limit hit.", code=CODE_RATE_LIMITED, retryable=True, **common
            )
        if any(isinstance(exc, net_type) for net_type in self._network_exception_types()):
            return OptionsProviderError(
                "Network error reaching Yahoo.", code=CODE_NETWORK, **common
            )
        if isinstance(exc, OSError):
            # curl_cffi connection/timeout errors subclass OSError (brief §5.2).
            return OptionsProviderError(
                "Network error reaching Yahoo.", code=CODE_NETWORK, **common
            )
        if isinstance(exc, ValueError):
            text = str(exc).lower()
            if "empty ticker" in text:
                return OptionsProviderError(
                    "Enter a ticker symbol (letters, digits, '.', '-' or '^').",
                    code=CODE_INVALID_TICKER,
                    **common,
                )
            if "expiration" in text and "cannot be found" in text:
                return OptionsProviderError(
                    "That expiration is not listed by Yahoo.",
                    code=CODE_UNKNOWN_EXPIRY,
                    **common,
                )
        data_cls = self._data_exception_cls
        if data_cls is not None and isinstance(exc, data_cls):
            return OptionsProviderError(
                "Unexpected Yahoo response.", code=CODE_PROTOCOL, **common
            )
        if isinstance(exc, (KeyError, TypeError)):
            return OptionsProviderError(
                "Unexpected Yahoo response.", code=CODE_PROTOCOL, **common
            )
        return OptionsProviderError(
            f"Unexpected Yahoo failure ({type(exc).__name__}).",
            code=CODE_PROTOCOL,
            **common,
        )

    # -- client surface -----------------------------------------------------------
    def expirations(self, ticker: str) -> tuple[str, ...]:
        self._load()
        try:
            options = self._yf.Ticker(ticker).options  # fresh Ticker per call
        except Exception as exc:  # noqa: BLE001 - translated below
            raise self._translate(exc) from exc
        raw: list[str] = []
        for item in options or ():
            text = str(item).strip()
            if text:
                raw.append(text)
        return tuple(raw)

    def chain(self, ticker: str, expiry_iso: str) -> YahooChainPayload:
        self._load()
        try:
            payload = self._yf.Ticker(ticker).option_chain(expiry_iso)
        except Exception as exc:  # noqa: BLE001 - translated below
            raise self._translate(exc) from exc
        return YahooChainPayload(
            calls=self._frame_rows(getattr(payload, "calls", None)),
            puts=self._frame_rows(getattr(payload, "puts", None)),
            underlying=(
                dict(getattr(payload, "underlying"))
                if isinstance(getattr(payload, "underlying"), Mapping)
                else None
            ),
        )

    def info(self, ticker: str) -> Mapping[str, Any]:
        self._load()
        try:
            data = self._yf.Ticker(ticker).info
        except Exception as exc:  # noqa: BLE001 - translated below
            raise self._translate(exc) from exc
        if not isinstance(data, Mapping):
            raise OptionsProviderError(
                "Yahoo info returned an unexpected shape",
                code=CODE_PROTOCOL,
                provider_id="yahoo",
            )
        return dict(data)

    # -- frame normalisation -------------------------------------------------------
    def _frame_rows(self, frame: Any) -> Sequence[Mapping[str, Any]] | None:
        """DataFrame -> plain dicts with NaN -> None and Timestamps -> ISO UTC.

        ``None`` in means ``None`` out (``Options(calls=None)`` stays distinct
        from an empty frame — §9.2).
        """
        if frame is None:
            return None
        to_dict = getattr(frame, "to_dict", None)
        if callable(to_dict):
            try:
                records = list(to_dict("records"))
            except Exception:  # noqa: BLE001 - fall through to duck-typing
                records = list(frame)  # type: ignore[arg-type]
        else:
            records = list(frame)  # type: ignore[arg-type]
        cleaned: list[dict[str, Any]] = []
        for record in records:
            if not isinstance(record, Mapping):
                continue
            cleaned.append(
                {str(key): self._clean_value(value) for key, value in record.items()}
            )
        return cleaned

    def _clean_value(self, value: Any) -> Any:
        if value is None:
            return None
        if isinstance(value, str):
            return value.strip() or None
        if isinstance(value, bool):  # before any numeric handling
            return value
        if isinstance(value, datetime):  # datetime and pd.Timestamp
            parsed = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
            return parsed.astimezone(timezone.utc).isoformat()
        item = getattr(value, "item", None)  # numpy scalar
        if callable(item):
            try:
                converted = value.item()
            except (ValueError, TypeError):
                return None
            if converted is None:
                return None
            if isinstance(converted, (datetime, str, bool)):
                return self._clean_value(converted)
            value = converted
        if isinstance(value, (int, float)):
            number = float(value)
            if not math.isfinite(number):
                return None
            return value
        pandas = self._pd
        if pandas is not None:
            try:
                if pandas.isna(value):
                    return None
            except Exception:  # noqa: BLE001 - unprobeable type
                pass
        text = str(value).strip()
        return text or None


# --------------------------------------------------------------------------
# The provider itself — pure Python over the YahooClient seam.
# --------------------------------------------------------------------------
class YahooFinanceProvider(OptionsDataProvider):
    """Delayed Yahoo Finance option chains, normalized to the shared model."""

    provider_id = "yahoo"
    display_name = "Yahoo Finance"
    description = YAHOO_DESCRIPTION

    #: Frozen availability reasons (§5.2).
    REASON_DISABLED = "Yahoo provider is disabled in configuration."
    REASON_MISSING_DEPENDENCY = "yfinance is not installed — run: uv add yfinance==1.9.0"

    #: 429 ladder (§9.6): first hit 30 s, double per consecutive hit, cap 900 s.
    RETRY_LADDER_SECONDS = (30.0, 60.0, 120.0, 240.0, 480.0, 900.0)

    INFO_CACHE_TTL_SECONDS = 3600.0

    def __init__(
        self,
        *,
        client: YahooClient | None = None,
        config: ProviderConfig | None = None,
        cache: TTLCache | None = None,
        clock: Callable[[], float] = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None:
        self._client_injected = client is not None
        self.client: YahooClient = client if client is not None else YFinanceClient(logger=logger)
        self.config = config if config is not None else ProviderConfig()
        self._cache = cache if cache is not None else TTLCache(clock=clock)
        self._clock = clock
        self.log = logger or logging.getLogger(__name__)
        # Pacer + ladder state (§9.6); guarded because instances are shared
        # across worker threads (§5.1).
        self._lock = threading.Lock()
        self._next_allowed_at = 0.0
        self._blocked_until = 0.0
        self._ladder_step = 0
        self._dependency_present: bool | None = None

    # ------------------------------------------------------------------ availability
    def is_available(self) -> tuple[bool, str | None]:
        """Local + synchronous: config switch AND (dependency OR injected client)."""
        if not self.config.yahoo_enabled:
            return False, self.REASON_DISABLED
        if self._client_injected or self._dependency_installed():
            return True, None
        return False, self.REASON_MISSING_DEPENDENCY

    def _dependency_installed(self) -> bool:
        if self._dependency_present is None:
            try:
                self._dependency_present = (
                    importlib.util.find_spec("yfinance") is not None
                )
            except (ImportError, ValueError):
                self._dependency_present = False
        return self._dependency_present

    def _require_available(self) -> None:
        available, reason = self.is_available()
        if not available:
            raise OptionsProviderError(
                reason or "Yahoo provider is unavailable.",
                code=CODE_UNAVAILABLE,
                provider_id=self.provider_id,
            )

    # -------------------------------------------------------------------------- data
    def list_expirations(self, ticker: str) -> tuple[date, ...]:
        self._check_blocked()
        symbol = normalize_ticker(ticker)
        self._require_available()

        key = ("exp", symbol)
        cached, fresh = self._cache.get(key)
        if fresh and isinstance(cached, tuple):
            return cached

        raw = self._call(self.client.expirations, symbol)
        if not raw:
            # Empty tuple is ambiguous: one cached .info call disambiguates (§9.3).
            raise self._classify_empty(symbol)

        dates: set[date] = set()
        for item in raw:
            try:
                dates.add(date.fromisoformat(str(item).strip()))
            except ValueError:
                raise OptionsProviderError(
                    f"Yahoo returned an unparseable expiration {item!r}",
                    code=CODE_PROTOCOL,
                    provider_id=self.provider_id,
                ) from None
        if not dates:
            raise OptionsProviderError(
                f"No listed options for {symbol}.",
                code=CODE_NO_OPTIONS,
                provider_id=self.provider_id,
            )
        expirations = tuple(sorted(dates))
        self._cache.put(key, expirations, self.config.yahoo_expirations_ttl_seconds)
        return expirations

    def get_chain(self, ticker: str, expiry: date) -> OptionsChain:
        self._check_blocked()
        symbol = normalize_ticker(ticker)
        exp = coerce_expiry(expiry)
        self._require_available()

        key = ("chain", symbol, exp)
        cached, fresh = self._cache.get(key)
        if fresh and isinstance(cached, OptionsChain):
            return cached.with_cached()

        try:
            expirations = self.list_expirations(symbol)
            if exp not in expirations:
                raise OptionsProviderError(
                    f"Expiry {exp.isoformat()} is not listed for {symbol}",
                    code=CODE_UNKNOWN_EXPIRY,
                    provider_id=self.provider_id,
                )
            payload = self._call(self.client.chain, symbol, exp.isoformat())

            call_rows = payload.calls if payload.calls is not None else ()
            put_rows = payload.puts if payload.puts is not None else ()
            if not call_rows and not put_rows:
                raise OptionsProviderError(
                    f"Yahoo returned an empty chain for {symbol} {exp.isoformat()}.",
                    code=CODE_EMPTY_CHAIN,
                    provider_id=self.provider_id,
                    retryable=True,
                )

            underlying = (
                payload.underlying if isinstance(payload.underlying, Mapping) else {}
            )
            as_of = datetime.now(timezone.utc)  # end-of-fetch timestamp (§9.5)

            call_records = [
                record
                for record in (
                    self._map_row(row, symbol=symbol, exp=exp, right="CALL",
                                  underlying=underlying, as_of=as_of)
                    for row in call_rows
                )
                if record is not None
            ]
            put_records = [
                record
                for record in (
                    self._map_row(row, symbol=symbol, exp=exp, right="PUT",
                                  underlying=underlying, as_of=as_of)
                    for row in put_rows
                )
                if record is not None
            ]
            if not call_records and not put_records:
                # Every row was skipped (missing/invalid strikes) — still empty.
                raise OptionsProviderError(
                    f"Yahoo returned no usable contracts for {symbol} {exp.isoformat()}.",
                    code=CODE_EMPTY_CHAIN,
                    provider_id=self.provider_id,
                    retryable=True,
                )

            market_state = underlying.get("marketState")
            chain_flags: list[str] = []
            if not any(record.is_quoted for record in call_records + put_records):
                chain_flags.append("UNQUOTED_CHAIN")
            if market_state is not None and market_state != "REGULAR":
                chain_flags.append("MARKET_CLOSED")

            epoch = _finite_float(underlying.get("regularMarketTime"))
            price_time: datetime | None = None
            if epoch is not None and epoch > 0:
                try:
                    price_time = datetime.fromtimestamp(epoch, tz=timezone.utc)
                except (OverflowError, OSError, ValueError):
                    price_time = None

            chain = OptionsChain(
                underlying=symbol,
                expiry=exp,
                calls=tuple(sorted(call_records, key=lambda r: r.strike)),
                puts=tuple(sorted(put_records, key=lambda r: r.strike)),
                underlying_price=_positive(underlying.get("regularMarketPrice")),
                underlying_price_time=price_time,
                as_of=as_of,
                source=self.provider_id,
                flags=tuple(chain_flags),
            )
        except OptionsProviderError as exc:
            # §9.4 step 8 / §6.2 rule 4: stale fallback for transient failures.
            if exc.code in (CODE_NETWORK, CODE_RATE_LIMITED):
                previous, _fresh = self._cache.get(key)
                if isinstance(previous, OptionsChain):
                    exc.stale = previous.with_flags("STALE")
            raise

        self._cache.put(key, chain, self.config.yahoo_chain_ttl_seconds)
        return chain

    # --------------------------------------------------------------------- lifecycle
    def clear_cache(self) -> None:
        """Drop cached data. Does **not** reset the 429 ladder (§9.7)."""
        self._cache.clear()

    # -------------------------------------------------------------------- internals
    def _classify_empty(self, symbol: str) -> OptionsProviderError:
        """UNKNOWN_TICKER vs NO_OPTIONS via one cached ``.info`` call (§9.3 step 4)."""
        info_key = ("info", symbol)
        info, fresh = self._cache.get(info_key)
        if not fresh or not isinstance(info, Mapping):
            fetched = self._call(self.client.info, symbol)
            if not isinstance(fetched, Mapping):
                raise OptionsProviderError(
                    "Yahoo info returned an unexpected shape",
                    code=CODE_PROTOCOL,
                    provider_id=self.provider_id,
                )
            info = dict(fetched)
            self._cache.put(info_key, info, self.INFO_CACHE_TTL_SECONDS)
        quote_type = info.get("quoteType")
        short_name = info.get("shortName")
        if not info or quote_type in (None, "NONE") or not short_name:
            return OptionsProviderError(
                f"{symbol} was not found on Yahoo.",
                code=CODE_UNKNOWN_TICKER,
                provider_id=self.provider_id,
            )
        return OptionsProviderError(
            f"{symbol} has no listed options on Yahoo.",
            code=CODE_NO_OPTIONS,
            provider_id=self.provider_id,
        )

    def _map_row(
        self,
        row: Any,
        *,
        symbol: str,
        exp: date,
        right: str,
        underlying: Mapping[str, Any],
        as_of: datetime,
    ) -> OptionQuoteRecord | None:
        """One yfinance row -> normalized record; ``None`` when the row is unusable."""
        if not isinstance(row, Mapping):
            return None
        strike = _finite_float(row.get("strike"))
        if strike is None or strike <= 0:
            return None  # missing/NaN/<= 0 strike: skip the row (§9.5)

        bid = _positive(row.get("bid"))
        ask = _positive(row.get("ask"))
        quoted = bid is not None and ask is not None
        last = _positive(row.get("lastPrice"))
        mark = (bid + ask) / 2.0 if quoted else None

        volume = _optional_int(row.get("volume"))
        open_interest = _optional_int(row.get("openInterest"))

        # IV trust rule (§9.5): accepted only for quoted contracts within the
        # sane band, then converted fraction -> percent points.
        raw_iv = _finite_float(row.get("impliedVolatility"))
        iv: float | None = None
        iv_placeholder = False
        if quoted and raw_iv is not None and 1e-4 < raw_iv < 5.0:
            iv = raw_iv * 100.0
        elif raw_iv is not None:
            iv_placeholder = True

        in_the_money = _bool_or_none(row.get("inTheMoney"))

        # contractSize is a classification string, never a number (§9.5).
        size_raw = row.get("contractSize")
        non_standard_size = False
        if size_raw is not None and str(size_raw).strip():
            non_standard_size = str(size_raw).strip().upper() != "REGULAR"

        currency_raw = row.get("currency")
        currency = str(currency_raw).strip() or None if currency_raw is not None else None

        last_trade_at = _parse_trade_timestamp(row.get("lastTradeDate"))
        stale_trade = (
            last_trade_at is not None
            and (as_of - last_trade_at) > timedelta(days=STALE_TRADE_DAYS)
        )

        contract_symbol = ""
        symbol_raw = row.get("contractSymbol")
        if symbol_raw is not None:
            contract_symbol = str(symbol_raw).strip()
        if not contract_symbol:
            contract_symbol = symbology.format_osi(symbol, exp, right, strike)

        market_state = underlying.get("marketState")
        if market_state == "REGULAR":
            quote_state = "DELAYED" if quoted else "UNRESOLVED"
        else:
            quote_state = "FROZEN" if quoted else "UNRESOLVED"

        flags: list[str] = []
        if not quoted:
            flags.append("NO_QUOTE")
        if iv_placeholder:
            flags.append("IV_PLACEHOLDER")
        if open_interest is None:
            flags.append("OI_MISSING")
        if stale_trade:
            flags.append("STALE_TRADE")
        if non_standard_size:
            flags.append("NON_STANDARD_CONTRACT_SIZE")

        return OptionQuoteRecord(
            contract_symbol=contract_symbol,
            underlying=symbol,
            expiry=exp,
            right=right,  # type: ignore[arg-type]
            strike=strike,
            bid=bid,
            ask=ask,
            last=last,
            mark=mark,
            volume=volume,
            open_interest=open_interest,
            iv=iv,
            in_the_money=in_the_money,
            multiplier=100,  # always; non-"REGULAR" sizes are flagged, never parsed
            currency=currency,
            last_trade_at=last_trade_at,
            quote_state=quote_state,
            flags=tuple(flags),
            source=self.provider_id,
        )

    # -- pacing, blocking and the call wrapper (§9.6) -------------------------------
    def _check_blocked(self) -> None:
        """Impatient re-clicks fail fast and cannot extend the block (§9.6)."""
        with self._lock:
            remaining = self._blocked_until - self._clock()
        if remaining > 0:
            raise OptionsProviderError(
                "Rate limited by the data source — wait a moment and retry.",
                code=CODE_RATE_LIMITED,
                provider_id=self.provider_id,
                retryable=True,
                retry_after=remaining,
            )

    def _pace(self) -> None:
        """Reserve a slot ``yahoo_min_interval_seconds`` apart; sleeps chunked.

        ``0`` disables pacing (tests).  No single sleep exceeds 1 s even for
        larger configured intervals (§9.6).
        """
        try:
            interval = min(max(float(self.config.yahoo_min_interval_seconds), 0.0), 10.0)
        except (TypeError, ValueError):
            interval = 0.0
        if interval <= 0:
            return
        with self._lock:
            now = self._clock()
            start = max(now, self._next_allowed_at)
            wait = start - now
            self._next_allowed_at = start + interval
        while wait > 0:
            time.sleep(min(wait, 1.0))
            wait -= 1.0

    def _register_rate_limit(self, exc: OptionsProviderError) -> None:
        with self._lock:
            step = min(self._ladder_step, len(self.RETRY_LADDER_SECONDS) - 1)
            ladder_wait = self.RETRY_LADDER_SECONDS[step]
            self._ladder_step += 1
        # Respect a server-supplied hint when it is longer than the ladder step.
        try:
            hinted = float(exc.retry_after or 0.0)
        except (TypeError, ValueError):
            hinted = 0.0
        wait = max(ladder_wait, hinted if math.isfinite(hinted) else 0.0)
        with self._lock:
            self._blocked_until = self._clock() + wait
        exc.retry_after = wait
        exc.retryable = True

    def _reset_ladder(self) -> None:
        with self._lock:
            self._ladder_step = 0

    def _call(self, func: Callable[..., Any], *args: Any) -> Any:
        """Paced client call with the 429 ladder and one transient-network retry."""
        self._check_blocked()
        network_error: OptionsProviderError | None = None
        for attempt in range(2):
            if attempt:
                # One immediate retry after 1.0 s for CODE_NETWORK, then raise.
                time.sleep(1.0)
            self._pace()
            try:
                result = func(*args)
            except OptionsProviderError as exc:
                if exc.code == CODE_RATE_LIMITED:
                    self._register_rate_limit(exc)
                    raise
                if exc.code == CODE_NETWORK:
                    network_error = exc
                    continue
                raise  # PROTOCOL / UNKNOWN_EXPIRY / ticker codes: never retried
            self._reset_ladder()
            return result
        assert network_error is not None  # loop exits only via raise or success
        raise network_error