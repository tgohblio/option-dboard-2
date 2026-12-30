# yfinance — Options-Chain Data Source Brief

**Status:** research brief for the existing Flet options dashboard (`option-dboard-2`).
**Verified against:** `yfinance==1.9.0` (released 2026-12-17), Python 3.13.18, pandas 3.1.2, numpy 2.6.0, curl_cffi 0.18.0, on 2026-12-30 ~08:42–08:55 UTC (US pre-open).
**Scope:** read-only research. No application code changed.
**Audience:** the developer implementing the Yahoo provider from `t_92a21702` / `t_3e99343d`.

---

## 1. Executive recommendation

1. **Use yfinance as a secondary, cached, best-effort options source, not as the P/L source of truth.**
   It gives a clean 14-column calls/puts DataFrame for every listed expiry, but it is an unofficial
   scraper of Yahoo's public web endpoints: no SLA, IP-based throttling by an undocumented quota, and
   quote fields (`bid`/`ask`/`impliedVolatility`) are **placeholders outside regular US market hours**
   (observed: 84–100% of rows had `bid == ask == 0.0` at 03:42 ET, with IV collapsed to `0.00001`
   or `0.500005`). During regular hours it is usable for chain display and indicative marks.
2. **Pin `yfinance==1.9.0`** (exact pin, matching this repo's pinning style) and let its `curl_cffi`
   dependency resolve to `>=0.17` (1.8.0 enforces this for TLS-fingerprint / anti-429 reasons).
   Install it in the app environment **only when the provider is wired in**; do not pass your own
   `requests.Session` — 1.9.0 raises `YFDataException` for caching sessions and you lose the browser
   fingerprint that avoids immediate 429s.
3. **Normalize at the adapter boundary.** yfinance's frame must be converted into a provider-agnostic
   `OptionQuoteRecord` (§6) that reuses this repo's existing field vocabulary
   (`strike`, `expiry`, `right`, `bid`, `ask`, `last`, `iv`, `open_interest`, `multiplier`, `flags`)
   and `QUOTE_STATES` (`LIVE`/`DELAYED`/`FROZEN`/`CACHED`/…). The adapter owns all sentinel handling:
   `0.0` bid/ask and placeholder IV become `None` + a flag, never a number the P/L layer will trust.
4. **One request ≈ one expiry.** `Ticker.options` costs 1 HTTP call and is cached per instance;
   `option_chain(date)` costs **1 HTTP call per expiry** (2 on a brand-new `Ticker` — it first fetches
   the expiration list). Budget for it: a single in-process throttle (≤ ~1 request/s sustained),
   an in-memory + on-disk cache keyed by `(ticker, expiry)`, and jittered backoff on
   `YFRateLimitError` starting at 30 s (short retries extend the block).
5. **Error contract:** one provider-agnostic exception type with stable `code` values, modelled on the
   existing `IbError` (§7). The most important subtlety: **an unknown/delisted ticker and a valid
   ticker with no listed options both return the same empty `()` from `.options`** — disambiguate
   with a single cached `.info` call and `quoteType == "NONE"` vs a real asset type.

---

## 2. What yfinance actually is, and what that implies

- `yfinance` is a community package that scrapes/consumes Yahoo Finance's internal web endpoints
  (`query2.finance.yahoo.com/v7/finance/options/{ticker}` for this feature). It is **not affiliated
  with or endorsed by Yahoo**; the README states it is intended for research/educational use and Yahoo's
  terms limit the data to personal use. There is no API key, no quota, no support contract.
- Version 1.x (1.0 released 2025-12-22) moved configuration to `yf.config.*` and forces a
  `curl_cffi` HTTP backend that mimics a browser TLS fingerprint. Both facts are load-bearing for
  a desktop app: without `curl_cffi`, Yahoo answers plain-Python clients with HTTP 429 on the first call.
- Transport is synchronous/blocking. This repo's market package already wraps blocking adapters with
  `asyncio.to_thread` (`market/service.py`), so the Yahoo adapter should follow the same pattern and
  expose synchronous methods to the service.

---

## 3. API surface (verified against 1.9.0)

### 3.1 Available expirations — `Ticker.options`

```python
import yfinance as yf
tk = yf.Ticker("AAPL")
exps = tk.options            # ('2026-12-30', '2026-12-31', ..., '2029-06-15')
```

- **Type:** `tuple[str, ...]` — ISO `YYYY-MM-DD` strings, **ascending (nearest first)**.
- **Source:** Yahoo `expirationDates` epoch-seconds array, formatted with
  `pd.Timestamp(exp, unit='s').strftime('%Y-%m-%d')` (UTC).
- **Includes today** when today is an expiration (0DTE) — e.g. `2026-12-30` at the time of testing.
- **Cached on the `Ticker` instance** in `self._expirations`; repeated `.options` is free (0 HTTP calls).
  The cache is only refreshed by a subsequent `_download_options()` call (i.e. an `option_chain()` call
  updates it too). A long-lived `Ticker` object therefore shows stale expirations across sessions —
  construct a new `Ticker` or own your own TTL cache.
- **Empty tuple `()`** for: unknown symbol, delisted symbol, valid non-optionable symbol, some index
  symbols without the caret (`SPX` → `()`, `^SPX` → 54 expiries), and empty ticker (which raises
  `ValueError: Empty ticker name`). See §7 for disambiguation.

### 3.2 Option chain — `Ticker.option_chain(date)`

```python
oc = tk.option_chain(exps[5])          # date must be an exact string from tk.options
calls, puts, underlying = oc           # namedtuple fields, in order
```

- **Return type:** `yfinance.ticker.Options` = `collections.namedtuple('Options', ['calls', 'puts', 'underlying'])`.
  - `oc.calls`, `oc.puts` → `pandas.DataFrame`
  - `oc.underlying` → `dict` (≈91 quote keys for US equities, including `symbol`, `quoteType`,
    `currency`, `regularMarketPrice`, `regularMarketPreviousClose`, `regularMarketTime` (epoch s),
    `marketState` e.g. `'PREPRE'` / `'REGULAR'` / `'POST'`, `exchangeName`, `fiftyTwoWeekHigh`).
  - `oc.count` and `oc.index` are **tuple methods**, not data — do not read them as fields.
- **`date=None`** → nearest expiry (`options[0]`).
- **`date` must be the exact string key.** Passing `datetime.date(2027,1,15)` or `pd.Timestamp`
  raises `ValueError: Expiration ... cannot be found. Available expirations are: [...]` — the
  lookup is a dict-key membership test on the raw string. Convert with `date.isoformat()`.
- **`tz=` keyword** (optional) converts the `lastTradeDate` column from UTC to the given tz; default UTC.
- **Unknown expiry** → `ValueError` with the full available-expiration list. If `yf.config.network.retries`
  is > 0, yfinance retries `_download_options()` that many times before raising (Yahoo occasionally
  desyncs the expiration list — upstream issue #469, which is why the retry loop exists).
- **Empty chain** → returns `Options(calls=None, puts=None, underlying=None)` — **`None`, not an empty
  DataFrame**. Always guard `if oc.calls is None:`. (Observed live on an invalid ticker with
  `option_chain()` and reachable whenever Yahoo's `options` array is empty while expirations exist.)

### 3.3 DataFrame schema — both `calls` and `puts`

Fixed by `_options2df` → `DataFrame(...).reindex(columns=[...])`, so columns are **always** these 14,
in this exact order, with missing Yahoo fields NaN-filled and unexpected Yahoo fields dropped:

```
contractSymbol, lastTradeDate, strike, lastPrice, bid, ask, change,
percentChange, volume, openInterest, impliedVolatility, inTheMoney,
contractSize, currency
```

Measured dtypes under pandas 3.1.2 (note: pandas 3 uses `str` for text columns and widens an
integer column to `float64` when it contains NaN):

| Column | dtype (measured) | Notes |
|---|---|---|
| `contractSymbol` | `str` | OCC compact, e.g. `AAPL270115C00005000`; 100% populated, unique |
| `lastTradeDate` | `datetime64[us, UTC]` | UTC-aware; tz-convert with `tz=`; never NaT in sample |
| `strike` | `float64` | dollars, strictly ascending within a frame, no duplicates observed |
| `lastPrice` | `float64` | last trade price (stale), not a quote |
| `bid` | `float64` | `0.0` when unquoted (outside RTH) — never NaN in sample |
| `ask` | `float64` | same |
| `change` | `float64` | 0.0 when unquoted |
| `percentChange` | `float64` | 0.0 when unquoted |
| `volume` | `float64` with NaN, else `int64` | NaN = no trades that session |
| `openInterest` | `float64` with NaN, else `int64` | NaN is common on illiquid strikes |
| `impliedVolatility` | `float64` | **decimal fraction** (`0.25` = 25%); placeholder sentinels — see §4 |
| `inTheMoney` | `bool` | never NaN in sample |
| `contractSize` | `str` | value `'REGULAR'` — **a classification string, not the 100 multiplier** |
| `currency` | `str` | `'USD'` for US listings |

- **Index:** fresh `RangeIndex(start=0, stop=n-1, step=1)`, name `None`. There is no contract id in the
  index; key rows by `contractSymbol`.
- **Order:** strikes ascending. Calls and puts are **independent frames** with different row counts and
  strike grids (AAPL 2027-01-15: calls 109 rows, puts 99 rows; near-term 2026-12-30: 36 vs 52).
  Never align calls and puts by positional index; join on `strike` only when that is explicitly wanted.
- yfinance returns **no greeks** (no delta/gamma/theta/vega columns). If the app needs them, compute
  from IV (Black-Scholes) or leave null — Yahoo's endpoint does not provide them.

### 3.4 HTTP budget and caching behaviour (measured with a request counter)

| Call sequence | HTTP calls |
|---|---|
| new `Ticker(tk).options` | **1** (also primes `_expirations`) |
| `.options` again (same instance) | **0** |
| new `Ticker(tk).option_chain(date)` | **2** (expiration list + chain) |
| existing `Ticker(tk).option_chain(date)` | **1** per expiry |
| `option_chain(date)` for the same expiry twice | **2** — **no caching of chain frames** |
| `Ticker(tk).options` after `.option_chain(...)` | 0 (expirations refreshed by the chain call) |

So: **yfinance does not cache option chains** (`_download_options` calls `self._data.get`, not the
`lru_cache`-wrapped `cache_get`), while `.options` is cached on the instance forever. The adapter must
own caching (§5.3). Latency: ~0.1–0.2 s per fresh request from a warm connection on this host; a burst
of 30 sequential `option_chain` calls completed in ~0.4 s (see §5.1 for the 429 caveat).

---

## 4. Field reliability and sentinel values (measured)

Evidence collected at **08:42–08:55 UTC on 2026-12-30 — 03:42–03:55 ET, i.e. pre-open**. The US market
is closed at that time, which is exactly when Yahoo serves placeholder quotes. Numbers below are from
that snapshot; the *rules* they imply hold regardless of the clock.

| Field | Populated rate | What a naive reader gets wrong | Adapter rule |
|---|---|---|---|
| `contractSymbol` | 100% | — | Always take; key of a row |
| `strike` | 100% | — | Always take; `float` |
| `lastTradeDate` | 100% (no NaT) | may be days old; not a quote timestamp | `last_trade_at` with an age flag |
| `lastPrice` | 100% (no NaN) | 0.01 on deep OTM wings; it is *last trade*, not a live mid | map to `last`; **never** use as `mark` silently |
| `bid` / `ask` | 0% NaN, but **0.0 outside RTH** (84–100% of rows in the pre-open sample) | `0.0` is a placeholder, not "$0.00" | `bid if bid and bid > 0 else None`; same for `ask` |
| `volume` | ~95–99% on liquid, 100% on some; NaN when no trades | NaN appears mid-column; dtype widens to float | `None if pd.isna else int` |
| `openInterest` | ~89–100% on liquid; as low as 0% on illiquid (F calls 70% NaN, NIO calls 100% NaN) | NaN is normal, not an error | `None if pd.isna else int` |
| `impliedVolatility` | 0% NaN — **always "populated", often a placeholder** | sentinels `≈0.00001` and `≈0.500005`; 16–100% of rows in sample; deep-ITM quoted rows can show `0.0` or >1 | accept only when quoted (`bid>0 and ask>0`) and `iv > 1e-4`; else `None` + flag |
| `inTheMoney` | 100% (`bool`, no NaN) | derived by Yahoo from the underlying price | take as-is; `bool` |
| `contractSize` | 100% | **`'REGULAR'` is not `100`** | default `multiplier = 100`; flag if not `'REGULAR'` |
| `currency` | 100% | — | take as-is |

**Sentinel detail.** In the pre-open snapshot the IV column was unusable: for AAPL 2027-01-15, 78 of
107 zero-bid calls carried an IV sentinel (≤`1e-4` or ≈`0.5`), 66 of 94 zero-bid puts did, and even
quoted rows showed `0.0` (deep ITM, no time value) or values > 1. Treat
`iv <= 1e-4` and the `0.5`-bracket sentinel as **missing** unless the contract has a two-sided quote;
and treat an unquoted contract as having no usable IV even if a number is present. A simple, robust
rule that matches the data:

```python
quoted = (bid is not None) and (ask is not None) and bid > 0 and ask > 0
iv = raw_iv if (quoted and raw_iv is not None and raw_iv > 1e-4) else None
```

**What happens during regular hours.** With live two-sided quotes the same fields become real prices;
the observed zeros were a time-of-day artifact. Do not hard-code "bid is always 0" — hard-code the
*rule* (zero/NaN invalid) and let the same code work intraday. This is the single biggest correctness
trap in the whole package for a dashboard.

---

## 5. Rate limiting, failure modes, retry/backoff and caching

### 5.1 Rate limiting

- **Mechanism:** Yahoo answers HTTP 429; yfinance raises
  `yfinance.exceptions.YFRateLimitError("Too Many Requests. Rate limited. Try after a while.")`.
  It is raised from `data._make_request` after yfinance swaps its cookie strategy once and retries.
  There is **no published quota** — it is IP-based and shared-IP environments (CI, Colab, VPS) are
  throttled sooner. Community reports put the onset around ~100 rapid requests, with blocks clearing
  after ~30 s; a sustained 1 request/s is a safe target.
- **`yf.config.network.retries` does NOT cover 429.** Default `0`. It retries only transient transport
  exceptions (`Timeout`, `ConnectionError`, `ReadTimeout`, `ChunkedEncodingError`, `RemoteDisconnected`,
  `OSError`), sleeping `2**attempt` seconds (verified: with `retries=2` a dead proxy took 1+2 = 3.01 s
  before raising `curl_cffi.requests.exceptions.ConnectionError`). A 429 is a successful round-trip with
  a bad status, so it bypasses that loop entirely.
- **Measured local burst:** 30 sequential `option_chain` calls to Yahoo in 0.4 s all succeeded — this is
  *not* evidence of a high tolerance; it only shows the trigger is not trivially low. Design for a
  conservative budget anyway.
- **Recommended client policy:**
  - One in-process **token bucket**: sustained ≤ 1 request/s, burst ≤ 5, one worker (no `threads=True`
    fan-out for this adapter).
  - On `YFRateLimitError`: **stop hammering**. Jittered exponential backoff, base 30 s, cap 900 s,
    ~4 attempts; surface a `RATE_LIMITED` connection state to the UI while waiting (the existing
    `ConnectionState.RATE_LIMITED` already exists in `market/port.py`). Short 1 s retries prolong the block.
  - Do not rotate proxies/UA — against Yahoo's terms and brittle.
  - Set `yf.config.network.retries = 2` once at startup for transient network errors only.
  - Never construct `yf.Ticker(..., session=requests.Session())` or a requests_cache session: 1.9.0
    raises `YFDataException("Caching sessions ... are not supported")` and loses the curl_cffi fingerprint.

### 5.2 Failure modes and what they look like

| Failure | Signal at the API | Exception / return | Retryable? |
|---|---|---|---|
| Unknown or delisted symbol | `.options` → `()`; `.info` → sparse dict, `quoteType='NONE'`, `shortName=None`, `regularMarketPrice=None` | none raised | No |
| Valid symbol, no options (mutual fund, non-optionable) | `.options` → `()`; `.info` → real `quoteType` (`MUTUALFUND`, `EQUITY`, …) and price | none raised | No |
| Index symbol without caret | `.options` → `()`; `^SPX` works | none raised | No |
| Empty ticker | `yf.Ticker("").options` | `ValueError("Empty ticker name")` | No |
| Unknown/malformed expiry | `option_chain("1999-01-01")` | `ValueError: Expiration ... cannot be found. Available expirations are: [...]` | Once, after refetching `.options` |
| Yahoo expiration-list desync | same `ValueError` for a date that was just listed | yfinance retries `_download_options` only if `yf.config.network.retries > 0` | Once |
| Empty chain payload | `option_chain(date)` → `Options(calls=None, puts=None, underlying=None)` | returns Nones, no raise | Once after backoff |
| Network error / DNS / proxy refused / TLS | — | `curl_cffi.requests.exceptions.ConnectionError` (subclass of `OSError`); timeouts analogous | Yes (transient) |
| Rate limited | HTTP 429 | `yfinance.exceptions.YFRateLimitError` | Yes (long backoff) |
| JSON/shape change upstream | — | `KeyError`/`TypeError`/`YFDataException` and similar | No (treat as protocol error, alert) |

### 5.3 Caching and retry strategy (recommended)

- **Expirations cache:** key `(source="yahoo", ticker)`, TTL 15 min during a session (or recompute once
  at startup). Store the `tuple[str]` plus `fetched_at`; convert to `date` objects at the boundary.
  This is cheap to keep because it is 1 request, and it makes date→expiry validation local.
- **Chain cache:** key `(source="yahoo", ticker, expiry)` → normalized `OptionsChain` + `as_of`.
  - In-memory TTL: ~60 s while the US market is in a regular session; a longer TTL (e.g. 5 min) when
    closed, since the data does not change while Yahoo is serving placeholders.
  - On-disk JSON (same shape, per key) so a restart renders `CACHED` values without a network call;
    the existing `MarketState`/`QUOTE_STATES` convention already distinguishes `CACHED` from `LIVE`.
  - **Single-flight** per key so selecting two expiries quickly does not issue duplicate requests.
  - The adapter, not yfinance, does the caching — yfinance re-fetches every `option_chain()` call.
- **Retry wrapper:** wrap the raw call, not the UI. Map exceptions to the error contract (§7) *inside*
  the wrapper. Backoff policy: transient → base 2 s, 3 attempts, full jitter; rate-limit → base 30 s,
  cap 900 s, 4 attempts, full jitter; never retry `ValueError` for an unknown expiry more than once
  (and only after re-reading `.options`).
- **Stale fallback:** on rate-limit/network failure, serve the last cached chain (if any) with a
  `STALE` flag and a `DEGRADED` status; never blank the dashboard.

---

## 6. Recommended normalized schema (provider-agnostic)

The goal: exactly one record shape the rest of the app consumes, independent of yfinance (or IBKR).
It reuses this repo's existing field names from `OptionLeg` (`legs.py`) and `QUOTE_STATES`.

```python
from dataclasses import dataclass
from datetime import date, datetime
from typing import Literal, Sequence

@dataclass(frozen=True)
class OptionQuoteRecord:
    """One option contract. Prices are per share, in `currency`."""
    contract_symbol: str              # OCC compact, e.g. "AAPL270115C00005000"
    underlying: str                   # "AAPL" (or "^SPX" as resolved)
    expiry: date                      # expiry date, exchange-local calendar date
    right: Literal["CALL", "PUT"]     # matches OptionLeg.right
    strike: float

    bid: float | None                 # None = unquoted
    ask: float | None
    last: float | None                # last trade, NOT a mark
    mark: float | None                # derived midpoint when bid/ask both > 0, else None
    volume: int | None
    open_interest: int | None
    iv: float | None                  # decimal fraction (0.25 = 25%), None if untrustworthy
    in_the_money: bool | None

    multiplier: int = 100             # contract multiplier (yfinance: assume 100 for REGULAR)
    currency: str | None = None
    last_trade_at: datetime | None = None   # UTC
    quote_state: str = "UNRESOLVED"   # one of QUOTE_STATES in legs.py
    flags: tuple[str, ...] = ()       # e.g. ("NO_QUOTE", "IV_PLACEHOLDER", "STALE_OI")
    source: str = "yahoo"

@dataclass(frozen=True)
class OptionsChain:
    underlying: str
    expiry: date
    calls: Sequence[OptionQuoteRecord]
    puts: Sequence[OptionQuoteRecord]
    underlying_price: float | None = None
    underlying_price_time: datetime | None = None   # UTC
    as_of: datetime | None = None     # UTC fetch time
    source: str = "yahoo"
    flags: tuple[str, ...] = ()       # chain-level, e.g. ("UNQUOTED_CHAIN",)
```

`list_expirations(ticker) -> tuple[date, ...]` is the third provider method (leaf type `date`).

### 6.1 yfinance → normalized mapping

| Normalized field | yfinance source | Derivation rule |
|---|---|---|
| `contract_symbol` | `contractSymbol` | copy as-is (OCC compact) |
| `underlying` | caller's ticker (resolved, uppercase); fallback `oc.underlying["symbol"]` | `"^SPX"` etc. preserved |
| `expiry` | the `date` argument to `option_chain` (not a column) | `date.fromisoformat(d)` |
| `right` | which frame it came from | `calls` → `"CALL"`, `puts` → `"PUT"` |
| `strike` | `strike` | `float(row.strike)` |
| `bid` | `bid` | `None` if `isna` or `<= 0` |
| `ask` | `ask` | `None` if `isna` or `<= 0` |
| `last` | `lastPrice` | `None` if `isna`; **do not** use for `mark` |
| `mark` | *(derived — yfinance has none)* | `(bid + ask) / 2` iff `bid` and `ask` both > 0, else `None` |
| `volume` | `volume` | `None` if `isna` else `int` |
| `open_interest` | `openInterest` | `None` if `isna` else `int` |
| `iv` | `impliedVolatility` | accept iff quoted (`bid>0 and ask>0`) and `iv > 1e-4`; else `None` |
| `in_the_money` | `inTheMoney` | `bool`, `None` if `isna` |
| `multiplier` | `contractSize` | `100` when `'REGULAR'`; else `100` + flag `NON_STANDARD_CONTRACT_SIZE` |
| `currency` | `currency` | copy |
| `last_trade_at` | `lastTradeDate` | UTC datetime; `None` if NaT |
| `quote_state` | `underlying["marketState"]` + quote presence | never `LIVE` from Yahoo (no exchange timestamp; Yahoo option quotes are typically ~15 min delayed): `DELAYED` when a two-sided quote exists during `REGULAR`, `FROZEN` when quoted but market closed, `CACHED` when served from the local cache, `UNRESOLVED` when unquoted and no mark |
| `flags` | derived | `NO_QUOTE` (bid or ask missing/0), `IV_PLACEHOLDER`, `OI_MISSING`, `STALE_TRADE` (old `lastTradeDate`), `NON_STANDARD_CONTRACT_SIZE` |
| `underlying_price` | `oc.underlying["regularMarketPrice"]` | `float`, `None` if missing/0 |
| `underlying_price_time` | `oc.underlying["regularMarketTime"]` | epoch seconds → UTC datetime |
| `as_of` | fetch time | `datetime.now(timezone.utc)` at the end of the fetch |

### 6.2 Invariants the adapter must guarantee

1. `right ∈ {"CALL","PUT"}`; `strike > 0`; `expiry` is a `date` (never a datetime/string).
2. `bid`, `ask`, `last`, `iv`, `mark` are `None` or finite floats — never `0.0`-as-missing and never NaN.
3. `mark is not None` ⇒ `bid is not None and ask is not None and bid > 0 and ask < ...` (two-sided quote).
4. `volume`, `open_interest` are `int | None`.
5. `iv` is a decimal fraction in the same unit everywhere (`0.25` = 25%).
6. `quote_state` is one of `otp_tracker.legs.QUOTE_STATES`.
7. Chain rows are ordered by `strike`; calls and puts are separate.
8. A chain with `calls == ()` and `puts == ()` is never returned silently — it is an `EMPTY_CHAIN` error (§7).

---

## 7. Error-handling contract (recommended)

Modelled on `otp_tracker.market.errors.IbError`: one base class, a **stable `code`**, a human message,
`retry_after`, safe `detail`. Do not let raw yfinance / curl_cffi strings reach the UI; sanitise them
into `detail` (same discipline as `redact()`).

```python
class OptionsProviderError(Exception):
    code: str = "OPTIONS_PROVIDER_ERROR"
    retryable: bool = False
    retry_after: float | None = None
    def __init__(self, message: str, *, code=None, retryable=None,
                 retry_after=None, detail=None): ...
```

| Code | Trigger | Retryable | User-facing meaning |
|---|---|---|---|
| `YAHOO_UNKNOWN_TICKER` | `.options == ()` and `.info` says `quoteType == "NONE"` / no name/price | no | "Ticker not found (may be delisted)" |
| `YAHOO_NO_OPTIONS` | `.options == ()` and `.info` has a real asset type | no | "No listed options for this ticker" |
| `YAHOO_UNKNOWN_EXPIRY` | `ValueError("Expiration ... cannot be found")` | once, after refreshing `.options` | "Expiry no longer listed — refreshed list" |
| `YAHOO_EMPTY_CHAIN` | `option_chain()` returned `calls=None` (or calls & puts both empty) | once with backoff | "Yahoo returned an empty chain" |
| `YAHOO_RATE_LIMITED` | `YFRateLimitError` | yes, after `retry_after` (base 30 s, cap 900 s) | "Yahoo rate limit — retrying in N s" |
| `YAHOO_NETWORK` | `curl_cffi` `ConnectionError` / timeout / `OSError` | yes (transient, base 2 s) | "Network error reaching Yahoo" |
| `YAHOO_PROTOCOL` | unexpected JSON/shape (`KeyError`, `TypeError`, `YFDataException`) | limited (1×), else surface | "Unexpected Yahoo response" |
| `YAHOO_INVALID_TICKER` | `ValueError("Empty ticker name")` | no | "Enter a ticker symbol" |

**Disambiguating the empty tuple (mandatory).** `.options == ()` is ambiguous; do exactly one cached
`.info` call and inspect `quoteType` / `shortName` / `regularMarketPrice`:

```python
def classify_empty(ticker: str) -> str:
    info = yf.Ticker(ticker).info          # 1 request; cache it (long TTL)
    if not info or info.get("quoteType") in (None, "NONE") or not info.get("shortName"):
        return "YAHOO_UNKNOWN_TICKER"
    return "YAHOO_NO_OPTIONS"
```

Measured: unknown/delisted (`TWTR`, `ZZZZINVALIDQ9`) → `quoteType="NONE"`, `shortName=None`,
`regularMarketPrice=None`; a mutual fund (`VFIAX`) → `quoteType="MUTUALFUND"` with a price; a
non-optionable equity → `quoteType="EQUITY"`. `.info` is expensive (several requests) and is the
part of yfinance most likely to be rate-limited — call it **only** on the empty-tuple path and cache it.

**Status mapping for the existing service.** `RATE_LIMITED` ← `YAHOO_RATE_LIMITED`; `OFFLINE` ←
`YAHOO_NETWORK`; `DEGRADED` ← `YAHOO_EMPTY_CHAIN` / `YAHOO_PROTOCOL`; the two non-retryable ticker
codes are per-request validation errors, not connection states.

---

## 8. Version pin and breaking-change notes

**Pin: `yfinance==1.9.0`** (latest at 2026-12-17; the exact-pin style used by
`requirements.txt` / `pyproject.toml` in this repo). Key transitive constraints:

- `curl_cffi>=0.17` (enforced from 1.8.0 for a security fix; 0.18.0 installed in testing) — required
  for the browser TLS fingerprint; without it Yahoo 429s plain `requests` clients.
- `pandas>=1.3.0` (3.1.2 verified), `numpy>=1.16.5`, `peewee`, `platformdirs`, `protobuf`, `pytz`,
  `websockets>=13.0`, `beautifulsoup4`, `lxml`, `requests>=2.31`.

Recent releases worth knowing (from PyPI upload dates + GitHub release notes):

| Version | Date | Relevance |
|---|---|---|
| `1.0` | 2025-12-22 | Graduation to 1.x; **no breaking API changes**, but the config API moved to `yf.config.*` (old `yf.set_config(...)` now raises `DeprecationWarning`). `yf.config.network.retries` / `.proxy` are the supported knobs. |
| `1.2.0` | 2026-02-16 | `yf.history()` frames consolidated — unrelated to options, but a reminder 1.x still changes frame shape. |
| `1.2.1` / `1.5.2` / `1.8.0` | 2026 | `curl_cffi` floor bumps (CVE / compatibility) — do not pin `curl_cffi` below 0.17. `1.5.0` was **retracted**; use `1.5.1`+. |
| `1.9.0` | 2026-12-17 | **Deprecates `Ticker.fast_info`** (emits `DeprecationWarning`, "use `Ticker.info`") and `Ticker.sustainability`. Options API itself unchanged. |

**No options-specific breaking change** was found in 1.x: `Ticker.options` / `option_chain(date)` keep
the same signature and 14-column frame throughout 1.0–1.9.0. The real breakage risk is **upstream Yahoo
endpoint drift** (unofficial API; e.g. the expiration-list desync behind issue #469, and historical
"options returned blank" episodes), which is why the adapter must treat empty `()` / `ValueError` /
`YFRateLimitError` as first-class conditions rather than assuming they cannot happen.

**Do not** add `yfinance` to `pyproject.toml`/`requirements.txt` in this research task —
the wiring ticket (`t_3e99343d`) owns the dependency change.

---

## 9. Minimal working adapter sketch (verified API call shapes)

```python
from datetime import date, datetime, timezone
import math
import pandas as pd
import yfinance as yf
from yfinance.exceptions import YFRateLimitError

def list_expirations(ticker: str) -> tuple[date, ...]:
    raw = yf.Ticker(ticker).options                   # 1 request; () is ambiguous, see §7
    if not raw:
        raise OptionsProviderError("no expirations", code=classify_empty(ticker))
    return tuple(date.fromisoformat(d) for d in raw)

def fetch_chain(ticker: str, expiry: date):
    tk = yf.Ticker(ticker)
    if not tk.options:                                 # check BEFORE option_chain: an unknown
        raise OptionsProviderError(                    # ticker's ValueError would otherwise be
            "no expirations", code=classify_empty(ticker))  # mislabelled as UNKNOWN_EXPIRY
    try:
        oc = tk.option_chain(expiry.isoformat())       # exact ISO string from .options
    except ValueError as exc:                          # unknown expiry / desync
        raise OptionsProviderError(str(exc), code="YAHOO_UNKNOWN_EXPIRY") from exc
    if oc.calls is None:                               # empty payload -> None, not []
        raise OptionsProviderError("empty chain", code="YAHOO_EMPTY_CHAIN",
                                   retryable=True)
    return oc                                          # .calls / .puts DataFrames, .underlying dict

def _num(v):
    return None if (v is None or pd.isna(v) or v <= 0) else float(v)

# per-row mapping (inside a row loop / itertuples):
#   bid = _num(row.bid); ask = _num(row.ask)
#   quoted = bid is not None and ask is not None
#   mark = (bid + ask) / 2 if quoted else None
#   iv = float(row.impliedVolatility) if quoted and row.impliedVolatility > 1e-4 else None
#   oi = None if pd.isna(row.openInterest) else int(row.openInterest)
#   vol = None if pd.isna(row.volume) else int(row.volume)
#   multiplier = 100  # contractSize == 'REGULAR'
```

Guardrails for the implementer:
- Wrap every yfinance call in `asyncio.to_thread` at the service layer; keep one `Ticker` per
  `(ticker)` per refresh rather than a global singleton (its expiration cache never expires).
- Convert frames to plain Python floats/ints/dates at the boundary — never leak pandas dtypes or
  `NaN` into the app (`models.MarketState` already uses `None` for missing).
- Never read `oc.count`/`oc.index` (tuple methods).
- Handle `oc.calls is None` and `len(df) == 0` identically.
- `date` input: always `expiry.isoformat()`; never pass a `date`/`Timestamp` object.

---

## 10. Implementation checklist

- [ ] Pin `yfinance==1.9.0` (+ transitive `curl_cffi>=0.17`) in the dependency file when wiring the provider.
- [ ] Configure `yf.config.network.retries = 2` once at startup; never pass a custom `Session`.
- [ ] Implement `list_expirations` / `get_chain` returning the normalized `OptionsChain` (§6).
- [ ] Disambiguate empty `.options` via one cached `.info` call → `YAHOO_UNKNOWN_TICKER` / `YAHOO_NO_OPTIONS`.
- [ ] Map yfinance/curl_cffi exceptions to the stable codes in §7; sanitise `detail`.
- [ ] Treat `bid<=0`/`ask<=0`/NaN as `None`, and IV placeholders as `None`; set `flags`.
- [ ] Add the in-memory + on-disk chain cache with TTL, single-flight, and `CACHED`/`STALE` states.
- [ ] Add a token bucket (≤1 req/s sustained, burst ≤5) and jittered backoff (30 s base on `YFRateLimitError`).
- [ ] Never map `lastPrice` to `mark`; `mark = midpoint` only with a two-sided quote, else `None`.
- [ ] Add tests with captured fixtures: pre-open (all-zero bid/ask, sentinel IV), intraday (quoted),
      call/put asymmetry (36/52 rows), `calls=None` empty chain, invalid ticker, unknown expiry.

---

## 11. References

- PyPI project page and release metadata (versions, upload dates, dependencies):
  <https://pypi.org/project/yfinance/> and <https://pypi.org/pypi/yfinance/json>
- yfinance documentation: <https://ranaroussi.github.io/yfinance/>
- yfinance source used for all behavioural claims (1.9.0, installed under the probe venv):
  `yfinance/ticker.py` (`options`, `option_chain`, `_download_options`, `_options2df`, `Options` namedtuple),
  `yfinance/data.py` (`_make_request`, `_is_transient_error`, `cache_get`, 429 handling),
  `yfinance/config.py`, `yfinance/exceptions.py`.
- GitHub release notes: <https://github.com/ranaroussi/yfinance/releases> (1.0, 1.2.0, 1.5.2, 1.8.0, 1.9.0).
- Upstream issue for expiration-list desync: <https://github.com/ranaroussi/yfinance/issues/469>.
- Live probes (yfinance 1.9.0, 2026-12-30 ~08:42–08:55 UTC, scratch venv:
  `~/.hermes/profiles/sw-researcher/cache/scratch/yf-probe`): expirations, chain schema/dtypes,
  fill rates, pre-open bid/ask zeros and IV sentinels, error paths, HTTP-call counts, 30-call burst.
