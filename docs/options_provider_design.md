# Options Data Provider — Interface, Registry & Integration Plan

**Status:** architecture spec, implementation-ready. Frozen contracts for two parallel tracks
(backend `t_4331411d`, UI `t_dbe777f3`).
**Repo:** `option-dboard-2` (Flet 1.0.5 desktop app, Python 3.13).
**Inputs:** `docs/yfinance_options_brief.md` (yfinance 1.9.0, live-verified 2026-12-30),
`docs/options-strategy-dashboard-architecture.md` (layering, IB live-data layer),
the existing `src/otp_tracker/market/**` package and the app shell.
**Verified baseline before this work:** `731 passed, 11 skipped` (pytest; the 11 skips need
the reference workbook at `~/Downloads/OTPTracker.xlsx`). See §13.4 for the command.

---

## 0. Document control

| Item | Value |
|---|---|
| Deliverable | This document + the ordered task list in §14 |
| Out of scope | Production implementation (this is a spec only) |
| Authority order | This document → `docs/yfinance_options_brief.md` → existing architecture spec. Where this document **deliberately deviates** from the brief, the deviation is listed below with its reason (this document wins). |
| "Frozen" | A name, signature, file path, widget key or error code marked *frozen* is a contract between the two tracks. Neither coder may rename or reshape it. If it must change, add a `kanban_comment` on `t_92a21702` first. |
| Baseline claim | Any "existing suite still passes" acceptance criterion means `731 passed, 11 skipped` **plus** the new tests. |

Three deviations from the yfinance brief, each decided here so no coder has to choose:

1. **`iv` unit is percentage points, not a decimal fraction.** The repo's existing domain
   type `MarketState.iv` / `OptionLeg.iv` is in percent points (`decode.parse_iv("41.7%") == 41.7`,
   asserted in `tests/test_decode.py`). The normalized record follows the repo:
   `iv = 41.7` means 41.7 %. The Yahoo mapping multiplies yfinance's fraction by 100.
   See §4.2 for the display rule (do **not** pass it through `format_cell(..., "percent")`).
2. **Error codes are provider-agnostic** (`PROVIDER_*`) with a `provider_id` attribute, rather
   than the brief's `YAHOO_*` names. The UI must not switch on provider names.
3. **The Yahoo provider performs no long inline retries** (no 30 s–900 s backoff loops inside a
   request). A 429 becomes `PROVIDER_RATE_LIMITED` with `retry_after`, and the provider instance
   refuses further calls until that moment. An interactive click must never block a worker
   thread for minutes.

---

## 1. Scope, non-goals, and the gap being filled

### 1.1 Goal

Make the **options-chain data source** pluggable:

- one abstract provider interface (`list_expirations` + `get_chain`),
- one normalized chain/contract model the UI renders without knowing the source,
- a registry keyed by a stable string id (`"ib"`, `"yahoo"`) that can be enumerated for the UI,
- one provider-agnostic error contract,
- a persisted "active provider" selection,
- a new **Options Chain** screen with a provider selector.

### 1.2 Non-goals (explicit — do not build these)

- **The existing per-leg live-quote refresh loop is not refactored behind this interface.**
  `market/service.py::LiveDataService` + `market/port.py::MarketDataPort` keep polling IB
  snapshots for the persisted legs exactly as today. "No behaviour change" means those files
  are untouched (§8.6). A future `get_quote(osi)` method can be added to the interface later;
  v1 does not have one.
- Moving a chain row into the portfolio ("add leg from chain"), or writing chain values into
  `leg.market`, or into the store. The chain screen is read-only.
- Greeks in the chain model (yfinance has none; the UI chain table does not show them, v1).
- IB fixture-mode chain data (see §17).
- Any change to `store.py`, `models.py`, `legs.py`, `pnl.py`, `calculations.py`,
  `strategies.py`, `excel_io.py`, `market/**`.

### 1.3 What exists today

The app is a workbook/strategy tracker. Its only options-data retrieval is **IBKR quote
snapshots for already-known contracts** (per persisted leg). There is **no options-chain
browser, no expiration listing, and no ticker→chain lookup anywhere in the codebase** —
`list_expirations` / `get_chain` are new for every provider. §2 inventories the existing path
so the new package wraps the right seams and does not disturb them.

---

## 2. Current state: existing options-data retrieval and every call site

### 2.1 The existing IBKR options-data path (module by module)

| Module | Responsibility | Network? |
|---|---|---|
| `market/transport.py` (`HttpTransport`) | **The only socket opener** in the repo: URL/query building, TLS policy, bearer header, 9 req/s token bucket, 429 cooldown, one retry on timeout/5xx, JSON decode. `get(path, params)` / `post(path, body)`. | yes |
| `market/contracts.py` (`ContractResolver`, `ContractCache`) | OCC → conid: `/iserver/secdef/search` → `/iserver/secdef/strikes` → `/iserver/secdef/info`; `/iserver/contract/{conid}/info`; 30-day on-disk cache (`data/ib_contract_cache.json`) | via transport |
| `market/ib_adapter.py` (`IbRestAdapter`) | `MarketDataPort` over CPGW: auth, `ssodh/init`, `/tickle`, `/iserver/accounts` pre-flight, chunked `/iserver/marketdata/snapshot` with first-call pre-flight, `positions`, `resolve_*` delegating to the resolver | via transport |
| `market/decode.py` | The **only** module that parses IB field IDs/strings: `resolve_mark`, `parse_price`, `parse_iv` (→ percent), `quality_class`, `decode_market_state(RawQuote) -> MarketState`, `decode_underlying_price`, `intrinsic_value` | no |
| `market/fixtures.py` | `FixtureAdapter` (offline, animated marks) and `NullAdapter` (`off`) implementing `MarketDataPort` | no |
| `market/service.py` (`LiveDataService`) | Async loop: auth gate, tickle, resolution budget, batched snapshots, decode → `MarketState`, `ConnectionStatus`; calls the adapter in `asyncio.to_thread` | via adapter |
| `market/port.py` | `MarketDataPort` protocol, `QuoteTarget`, `RawQuote`, `ContractRef`, `AuthStatus`, `ConnectionStatus`, `ConnectionState`, `MarketSink` | no |
| `market/config.py` | `IbConfig`, `load_config` (env > `.env` > `data/ib_config.json` > defaults), `PROJECT_ROOT` | no |
| `market/errors.py` | `IbError` + `IB_*` codes, HTTP mapping, `redact()` | no |

### 2.2 Call-site map (every place options data is requested or consumed)

Line numbers are as of commit `a5edb4d`. **"Changed?"** is what this work is allowed to touch.

| Call site | Call | Direction | Changed? |
|---|---|---|---|
| `src/main.py:99-105` `_load_market_config` | `load_config()` | builds IB config | no |
| `src/main.py:108-133` `_build_service` | `build_adapter(config)`, `LiveDataService(AppStateSink(state), adapter, config)` | constructs the live service | **yes — additive** (also build `ChainService`, set `state.chain_service`; §11.2) |
| `src/main.py:39-96` `AppStateSink` | `quote_targets()`, `on_market_update()`, `on_market_status()` | service → state bridge | no |
| `src/main.py:162-188`, `205`, `229` | `state.save_now()`, `service.stop()`, `service.start(page)` | lifecycle | no |
| `src/otp_tracker/market/service.py:419` | `adapter.auth_status()` | session gate | no |
| `…/market/service.py:437` | `adapter.init_brokerage_session()` | session init | no |
| `…/market/service.py:285` | `adapter.keepalive()` | `/tickle` | no |
| `…/market/service.py:311, 314-316` | `adapter.snapshots(conids, DEFAULT_FIELDS / UNDERLYING_FIELDS)` | **only quote fetch in the app** | no |
| `…/market/service.py:480` | `adapter.resolve_option(osi)` | contract resolution | no |
| `…/market/ib_adapter.py:180-184` | `resolve_option`, `resolve_underlying` (→ resolver) | delegation | no |
| `…/market/ib_adapter.py:191-228`, `234-246` | `GET /iserver/marketdata/snapshot` (`_snapshot_call`) | quotes | no |
| `…/market/ib_adapter.py:117-146` | `GET /iserver/accounts` (pre-flight before first snapshot) | accounts | no |
| `…/market/contracts.py:243-324` | `GET /iserver/secdef/strikes` (257), `GET /iserver/secdef/info` (275) | OCC → conid | no (reused read-only by the new IB provider, §8) |
| `…/market/contracts.py:326-356` | `GET /iserver/secdef/search` (334) | ticker → stock conid | no (reused read-only, §8) |
| `…/market/contracts.py:358-375` | `GET /iserver/contract/{conid}/info` | conid → OCC | no |
| `…/market/decode.py:213-255`, `258-264` | `decode_market_state`, `decode_underlying_price` | wire → `MarketState` | no (reused by the IB provider, §8.4) |
| `…/market/fixtures.py:170-189`, `192-228` | `FixtureAdapter.snapshots`, `NullAdapter.*` | offline adapters | no |
| `src/otp_tracker/components/ib_status_dialog.py:191` | `config.gateway_login_url` | dialog | no |
| `…/ib_status_dialog.py:207-217` | `service.set_refresh_seconds(...)` | dialog | no |
| `…/ib_status_dialog.py:220-236` | `service.refresh_once()` | dialog "Refresh now" | no |
| `…/ib_status_dialog.py:239-251` | `adapter.invalidate_contracts()` | dialog "Resolve contracts" | no |
| `src/otp_tracker/views/strategy_view.py:185` | `state.live_service` → `open_ib_status_dialog` | view → dialog | no |
| `…/strategy_view.py:267-274` | `state.live_service.refresh_once` | view toolbar | no |
| `…/strategy_view.py:276-283` | `state.live_service.resolve_contracts` (duck-typed; absent today → status message) | view toolbar | no |
| `src/otp_tracker/app_state.py:283-309` | `apply_market_update` → `leg.market = MarketState` | sink target | no |
| `…/app_state.py:311-325` | `on_market_status` → `state.market_status` | sink target | no |
| `src/otp_tracker/legs.py:218-264` | `project_leg` reads `leg.market` (`bid/ask/last/iv/greeks/open_interest/state`) | consumer | no |
| `src/otp_tracker/store.py:89`, `180-184`, `337-367`, `533-542` | `_MARKET_FIELDS` (incl. `"iv"`), `market_to_payload` / `market_from_payload`, boot relabel to `CACHED` | persistence | no |
| `tests/test_ib_adapter.py`, `test_live_service.py`, `test_transport.py`, `test_decode.py`, `test_market_config.py`, `test_ib_status_dialog.py` | exercise the above with `FakeTransport` / `FixtureAdapter` | tests | no (must stay green) |

### 2.3 What does **not** exist (the gap)

- No `Ticker.options`-style expiration listing, no strikes/chain fetch, no chain UI, no route
  for it. `app.py::ROUTES` is `("/", "/strategies", "/summary", "/ledger")` (4 views).
- No pluggable data-source abstraction: the only source is IB, chosen by `IB_MODE`
  (`cpgw` / `fixture` / `off`), and it serves *quotes*, not *chains*.
- No `yfinance` dependency (`requirements.txt`: flet, flet-datatable2, openpyxl).

### 2.4 Consequences for the design

1. The new abstraction is a **chain provider** (`list_expirations`, `get_chain`). It lives in a
   new package `otp_tracker/providers/` so `market/` stays IB-only and untouched.
2. The IB chain provider is **built from the same seams** the resolver already uses
   (`GET /iserver/secdef/{search,strikes,info}` through the injected `HttpTransport`, plus
   `IbRestAdapter.snapshots()` + `decode`), so the wire rules stay in one place and the provider
   is testable offline with the existing `FakeTransport` pattern (`tests/test_ib_adapter.py`).
3. The existing quote loop, the store, the contract table and every existing test are untouched.

---

## 3. Architecture overview

### 3.1 Layers and dependency direction

```
 ┌──────────────────────────── Flet UI (only these import flet) ─────────────────────────────┐
 │  app.py            + /chain route (5th destination, appended at the END)                   │
 │  views/chain_view.py          ChainScreen controller + build_chain_view(page)              │
 │  components/chain_table.py    calls/puts DataTable2s from OptionsChain data (pure render) │
 │  components/provider_selector.py  ft.Dropdown built from ProviderInfo list                 │
 └───────────────────────────────▲───────────────────────────────────────────────────────────┘
                                 │  reads state.chain_service (duck-typed), calls its async API
 ┌───────────────────────────────┴──────────── Python, no flet, no app_state ─────────────────┐
 │  providers/service.py    ChainService   async façade: active provider, to_thread, single-flight
 │  providers/registry.py   ProviderRegistry + ProviderSpec + build_default_registry           │
 │  providers/base.py       OptionsDataProvider (ABC)                                          │
 │  providers/models.py     OptionQuoteRecord · OptionsChain · ProviderInfo · normalize_ticker │
 │  providers/errors.py     OptionsProviderError · CODE_* · USER_MESSAGES                      │
 │  providers/config.py     ProviderConfig · load_provider_config · save_active_provider       │
 │  providers/cache.py      TTLCache (monotonic clock)                                         │
 │  providers/ib_provider.py      IbOptionsProvider     ── imports → market.* (read-only)      │
 │  providers/yahoo_provider.py   YahooFinanceProvider  ── own YahooClient seam          │
 └───────────────────────────────▲───────────────────────────────────────────────────────────┘
                                 │  market.* is used read-only; market/** is UNCHANGED
 │  market/  (existing: transport · contracts · ib_adapter · decode · config · errors · service)
 │  symbology.py  (+ additive format_osi())     legs.py  models.py  store.py  (all UNCHANGED)
```

**Layer rules (review-blocking):**

| Rule | Why |
|---|---|
| `providers/**` must not import `flet` or `app_state` | headless tests; mirrors the `market/**` rule |
| `providers/**` must not import `yfinance` or `pandas` at module import time — only inside `YFinanceClient` methods, lazily | the app must start, and the UI track must be testable, when `yfinance` is not installed |
| Only `market/decode.py` parses IBKR field IDs; only `providers/yahoo_provider.py` reads yfinance row dicts | wire format stays contained |
| Only `market/transport.py` opens IB sockets (`IbOptionsProvider` calls `transport.get(...)` on the adapter's existing transport instance) | one rate limiter, one TLS policy |
| No new network-capable module outside `providers/yahoo_provider.py` (`YFinanceClient`) and `market/transport.py` | "the only two places that talk to the internet" |
| `views`/`components` never import `providers.ib_provider` / `providers.yahoo_provider` and never construct a provider; they only use the public names in §18.1 via `state.chain_service` | provider-agnostic UI |
| `providers/**` is synchronous/blocking; only `ChainService` is `async` | same split as `market/port.py` vs `market/service.py` |

### 3.2 New files (complete inventory)

| Path | Owner track | Responsibility |
|---|---|---|
| `src/otp_tracker/providers/__init__.py` | B | frozen public export surface (§18.1) |
| `src/otp_tracker/providers/models.py` | B | normalized data model + `normalize_ticker`, `coerce_expiry` |
| `src/otp_tracker/providers/errors.py` | B | `OptionsProviderError`, `CODE_*`, `USER_MESSAGES` |
| `src/otp_tracker/providers/base.py` | B | `OptionsDataProvider` ABC |
| `src/otp_tracker/providers/registry.py` | B | `ProviderSpec`, `ProviderRegistry`, `build_default_registry` |
| `src/otp_tracker/providers/cache.py` | B | `TTLCache` (monotonic TTL, thread-safe) |
| `src/otp_tracker/providers/config.py` | B | `ProviderConfig`, `load_provider_config`, `save_active_provider` |
| `src/otp_tracker/providers/ib_provider.py` | B | `IbOptionsProvider` (`"ib"`) |
| `src/otp_tracker/providers/yahoo_provider.py` | B | `YahooFinanceProvider` (`"yahoo"`), `YahooClient`, `YFinanceClient`, `YahooChainPayload` |
| `src/otp_tracker/providers/service.py` | B | `ChainService` |
| `src/otp_tracker/providers/README.md` | B | 40-line module map + smoke instructions |
| `src/otp_tracker/symbology.py` | B | **additive only**: `format_osi(root, expiry, right, strike) -> str` |
| `src/main.py` | B | **additive only**: build registry + `ChainService`, set `state.chain_service` |
| `requirements.txt`, `pyproject.toml` | B | add `yfinance==1.9.0` |
| `.gitignore` | B | add `data/options_provider.json`, `data/yahoo_chain_cache.json` |
| `scripts/verify_options_provider.py` | B | live smoke: prints provider list, AAPL expirations, chain sizes, bogus-ticker code |
| `src/otp_tracker/components/chain_table.py` | U | `build_chain_tables(chain)`, formatting helpers |
| `src/otp_tracker/components/provider_selector.py` | U | `build_provider_selector(...)` |
| `src/otp_tracker/views/chain_view.py` | U | `TITLE`, `ChainScreen`, `build_chain_view(page)` |
| `src/otp_tracker/app.py` | U | append `/chain` route + rail destination + dispatch |
| `tests/test_providers_models.py` | B | model, ticker normalisation, errors, `format_osi` |
| `tests/test_provider_registry.py` | B | registry, ordering, lazy factory, availability |
| `tests/test_provider_config.py` | B | precedence, persistence, corrupt file |
| `tests/test_chain_service.py` | B | to_thread, single-flight, override, error wrapping |
| `tests/test_ib_provider.py` | B | offline `FakeTransport` routes (§13.1) |
| `tests/test_yahoo_provider.py` | B | fake `YahooClient`, fixtures, cache, 429, stale |
| `tests/fixtures/yahoo/*.json` | B | recorded-shape rows: pre-open, intraday, empty, info-unknown, info-mutualfund |
| `tests/provider_fakes.py` | B | `FakeProvider`, `make_chain_service(...)` (optional for U) |
| `tests/test_chain_table.py` | U | formatting + table rows |
| `tests/test_provider_selector.py` | U | options/disabled/selection |
| `tests/test_chain_view.py` | U | widget tests with `StubPage` + local stub service |
| `tests/test_provider_wiring.py` | B | `main()` attaches `ChainService`; default ids/order |

### 3.3 Threading and async model

- Flet 1.0.5 runs one asyncio loop; a blocking handler freezes the UI. Provider methods are
  **synchronous and blocking**; `ChainService` wraps every call in `asyncio.to_thread`.
- Provider instances are **shared** and may be called from several worker threads (different
  keys may be in flight at once). All mutable provider state (cache, rate limiter, blocked
  until, backoff step) must be guarded by a `threading.Lock`.
- UI handlers are sync `on_click` / `on_select` callbacks that schedule
  `page.run_task(screen.load_current)`; the coroutine mutates controls and calls `page.update()`
  **once** at the end. No `page.update()` inside the provider calls.
- `tests/conftest.py::StubPage.run_task` **parks** coroutines instead of awaiting them, so widget
  tests drive the screen by awaiting `state.chain_screen.load_current()` directly (§13.2).

---

## 4. Data model (frozen) — `otp_tracker/providers/models.py`

```python
from __future__ import annotations

import re
from dataclasses import dataclass, replace
from datetime import date, datetime
from typing import Any, Literal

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

STALE_TRADE_DAYS = 5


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

    def with_cached(self) -> "OptionQuoteRecord": ...
    def with_flags(self, *flags: str) -> "OptionQuoteRecord": ...


@dataclass(frozen=True)
class OptionsChain:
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
    def is_empty(self) -> bool: ...
    @property
    def strikes(self) -> tuple[float, ...]: ...     # sorted union of call+put strikes
    def rows(self) -> tuple[OptionQuoteRecord, ...]: ...  # calls + puts
    def with_cached(self) -> "OptionsChain": ...    # replaces records + adds "CACHED"
    def with_flags(self, *flags: str) -> "OptionsChain": ...


@dataclass(frozen=True)
class ProviderInfo:
    """Descriptor the UI lists in the provider selector. Static per provider."""

    id: str
    display_name: str
    description: str = ""
    available: bool = True
    unavailable_reason: str | None = None
```

Helper functions in the same module (frozen names):

```python
_TICKER_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-^]{0,11}$")

def normalize_ticker(raw: Any) -> str:
    """Strip + upper-case. Raises OptionsProviderError(CODE_INVALID_TICKER) when malformed."""
    ...

def coerce_expiry(value: Any) -> date:
    """date (not datetime) or ISO 'YYYY-MM-DD' -> date.
    Anything else -> OptionsProviderError(CODE_UNKNOWN_EXPIRY)."""
    ...
```

Rules:

- `normalize_ticker`: `" aapl " → "AAPL"`, `"brk-b" → "BRK-B"`, `"^spx" → "^SPX"`,
  `"000001.ss" → "000001.SS"`. Empty, whitespace inside, `len > 12`, or any other character →
  `OptionsProviderError(code=CODE_INVALID_TICKER)` **before any network call**.
- `coerce_expiry(datetime(2027, 1, 15, 9))` uses `.date()`; a `str` goes through
  `date.fromisoformat`; `int`, `None`, `"next friday"` → `CODE_UNKNOWN_EXPIRY`.
- `with_flags` / `with_cached` never duplicate a flag and preserve order (existing flags first,
  new ones appended).
- `OptionsChain.strikes` is sorted ascending **numeric**; `rows()` returns `calls + puts` (calls
  first, each side sorted by `strike` ascending — providers guarantee the ordering, §5.2).

### 4.1 Invariants every provider must guarantee

1. `right ∈ {"CALL", "PUT"}`, `strike > 0`, `expiry` is a `date` (never `datetime`, never `str`).
2. `bid`, `ask`, `last`, `mark`, `iv`, `underlying_price` are `None` or **finite** floats —
   never `NaN`, never `inf`, never `0.0`-as-missing (a zero bid/ask is `None` + `NO_QUOTE`).
3. `mark is not None` ⇒ `bid > 0 and ask > 0` and `mark == (bid + ask) / 2` (within 1e-9).
4. `volume` and `open_interest` are `int | None`.
5. `iv` is in percentage points (§4.2) or `None`.
6. `quote_state ∈ QUOTE_STATES`; `flags ⊆ RECORD_FLAGS`.
7. `calls` and `puts` are each sorted by `strike` ascending; they are independent (different
   lengths and strike grids are normal — never align them by index).
8. A chain with `calls == ()` and `puts == ()` is **never returned**: it is
   `OptionsProviderError(code=CODE_EMPTY_CHAIN)`.
9. `source` == the provider's `provider_id` on every record and on the chain.
10. `as_of` is timezone-aware UTC.

### 4.2 Units and formatting (consumed by the UI, §12.6)

| Field | Unit | UI text |
|---|---|---|
| `strike`, `bid`, `ask`, `last`, `mark`, `underlying_price` | dollars per share | `f"{v:,.2f}"`, `"—"` when `None` |
| `iv` | **percent points** (`41.7` = 41.7 %) | `f"{v:.1f}%"`, `"—"` when `None`. **Never** `format_cell(v, "percent")` (that multiplies by 100 → "4170.00%") |
| `volume`, `open_interest` | contracts | `f"{v:,}"`, `"—"` when `None` |
| `in_the_money` | bool or None | `"ITM"` (green) / `"OTM"` (grey) / `"—"` |
| `expiry` | `date` | `"2027-01-15"` (+ `" · 16d"` DTE where space allows) |

Do **not** reuse `formatting.format_cell(..., "money")` for chain prices: it colours positives
blue and negatives red, which is wrong for a bid/ask grid. The UI owns three tiny local helpers
(`_price`, `_count`, `_iv`) with the formats above.

### 4.3 OCC symbol helper — additive to `symbology.py`

`IbOptionsProvider` needs to build `contract_symbol` from `(root, expiry, right, strike)` (IB
returns those pieces, not an OCC string). Add to `symbology.py` (no existing function changes):

```python
def format_osi(root: str, expiry: date, right: str, strike: float) -> str:
    """OCC compact symbol: ROOT + YYMMDD + C|P + 8-digit strike in thousandths.

    Inverse of parse(): parse(format_osi(r, e, 'CALL', 85)).osi == 'AMD220715C00085000'.
    """
    side = "C" if (right or "").upper().startswith("C") else "P"
    return f"{root.upper()}{expiry:%y%m%d}{side}{int(round(float(strike) * 1000)):08d}"
```

Contract: for any `root` matching `[A-Z]{1,6}` and `strike > 0`,
`symbology.parse(symbology.format_osi(root, d, right, strike)).osi == format_osi(...)`.
Add this round-trip as a unit test in `tests/test_providers_models.py` (or `test_symbology.py`;
backend owns both).

---

## 5. Provider interface (frozen) — `otp_tracker/providers/base.py`

```python
from abc import ABC, abstractmethod
from datetime import date
from typing import ClassVar

from .models import OptionsChain, ProviderInfo


class OptionsDataProvider(ABC):
    """Blocking, synchronous options-chain source. Called from worker threads."""

    provider_id: ClassVar[str] = ""
    display_name: ClassVar[str] = ""
    description: ClassVar[str] = ""

    # ---- metadata / availability -------------------------------------------------
    def is_available(self) -> tuple[bool, str | None]:
        """(available, human reason when unavailable). Must not do network I/O."""
        return True, None

    def info(self) -> ProviderInfo:
        available, reason = self.is_available()
        return ProviderInfo(
            id=self.provider_id,
            display_name=self.display_name,
            description=self.description,
            available=bool(available),
            unavailable_reason=reason,
        )

    # ---- data --------------------------------------------------------------------
    @abstractmethod
    def list_expirations(self, ticker: str) -> tuple[date, ...]:
        """Listed expiries for ``ticker``, ascending, de-duplicated. Never empty:
        raises OptionsProviderError (UNKNOWN_TICKER / NO_OPTIONS / INVALID_TICKER / …)."""

    @abstractmethod
    def get_chain(self, ticker: str, expiry: date) -> OptionsChain:
        """Full normalized chain for one expiry. Never empty (CODE_EMPTY_CHAIN)."""

    # ---- lifecycle ---------------------------------------------------------------
    def clear_cache(self) -> None:
        """Drop any in-memory cache. Default: nothing to drop."""

    def close(self) -> None:
        """Release resources. Default: no-op."""
```

### 5.1 Method contracts (both providers, in this validation order)

`list_expirations(ticker)`:

1. `symbol = normalize_ticker(ticker)` → `CODE_INVALID_TICKER` on garbage (no network).
2. Fetch/cached retrieval; empty result is classified by the provider into
   `CODE_UNKNOWN_TICKER` or `CODE_NO_OPTIONS` (never an empty tuple returned).
3. Return `tuple[date, ...]` ascending, no duplicates, every element a `date`.
4. Any failure raises `OptionsProviderError` (§6); never a raw upstream exception.

`get_chain(ticker, expiry)`:

1. `symbol = normalize_ticker(ticker)`; `exp = coerce_expiry(expiry)`.
2. The expiry must be one the provider lists → otherwise `CODE_UNKNOWN_EXPIRY`
   (message names the expiry and ticker).
3. Empty payload → `CODE_EMPTY_CHAIN` (`retryable=True`).
4. Return an `OptionsChain` satisfying §4.1; `as_of` set; `source == provider_id`.
5. Same error discipline as above.

Thread-safety: both methods may be called concurrently from different threads on the same
instance. Caches / rate-limiter state guarded by a `threading.Lock`.

Idempotence: calling `get_chain` twice within the provider TTL must not hit the network twice;
the second result carries `"CACHED"` in `chain.flags` and on every record's `quote_state`
(and `"CACHED"` in `flags`).

### 5.2 Availability semantics

`is_available()` is a **local, synchronous, network-free** check (dependency installed? config
mode allows it?). A provider that is available can still fail at call time
(`NOT_AUTHENTICATED`, `NETWORK`, `RATE_LIMITED` …). A provider that is unavailable must raise
`OptionsProviderError(code=CODE_UNAVAILABLE, provider_id=self.provider_id, message=<reason>)`
from both data methods.

| Provider | `available` when | reason otherwise |
|---|---|---|
| `"ib"` | an `IbRestAdapter` with a live transport is attached **and** `ib_config.mode == "cpgw"` | `"IB chain data needs a live Client Portal Gateway (IB_MODE=cpgw)."` / `"IB live data is disabled (IB_MODE=off)."` / `"fixture mode has no recorded option chain."` |
| `"yahoo"` | `yahoo_enabled` and `yfinance` is importable (`importlib.util.find_spec("yfinance")`) **or** a `client` was injected | `"yfinance is not installed — run: uv add yfinance==1.9.0"` / `"Yahoo provider is disabled in configuration."` |

### 5.3 What the interface deliberately does not cover

- Per-leg quotes for the portfolio (stays on `MarketDataPort`, §1.2).
- Underlying price lookups on their own (`OptionsChain.underlying_price` is the only exposure).
- Ticker search / symbol resolution beyond validation.

---

## 6. Error contract (frozen) — `otp_tracker/providers/errors.py`

Modelled on `market/errors.py::IbError`, but provider-agnostic: one class, one stable `code`
vocabulary, a `provider_id` attribute, a sanitised `detail` for logs only, and an optional
`stale` chain for the "never blank the screen" fallback.

```python
class OptionsProviderError(Exception):
    """The only exception type the providers and ChainService raise."""

    code: str = "PROVIDER_ERROR"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        provider_id: str | None = None,
        retryable: bool | None = None,
        retry_after: float | None = None,
        detail: str | None = None,
        stale: "OptionsChain | None" = None,
    ) -> None:
        self.message = str(message)
        if code:
            self.code = code
        self.provider_id = provider_id
        if retryable is not None:
            self.retryable = bool(retryable)
        self.retry_after = retry_after   # seconds, for RATE_LIMITED / NETWORK
        self.detail = detail             # sanitised, logs only — never rendered
        self.stale = stale               # last-known-good chain, if any
        super().__init__(self.message)

    @property
    def user_message(self) -> str:
        """The text the UI renders (stable, no upstream stack traces)."""
        return USER_MESSAGES.get(self.code, self.message)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"
```

### 6.1 Code table (frozen constants + frozen default user copy)

`USER_MESSAGES: dict[str, str]` is exported; the UI renders `exc.user_message` verbatim.

| Constant | Value | Trigger | retryable | `USER_MESSAGES[code]` | UI severity (§12.5) |
|---|---|---|---|---|---|
| `CODE_INVALID_TICKER` | `PROVIDER_INVALID_TICKER` | empty/malformed ticker (local validation) | no | "Enter a ticker symbol (letters, digits, '.', '-' or '^')." | error |
| `CODE_UNKNOWN_TICKER` | `PROVIDER_UNKNOWN_TICKER` | symbol unknown or delisted | no | "Ticker not found — it may be unknown or delisted." | error |
| `CODE_NO_OPTIONS` | `PROVIDER_NO_OPTIONS` | valid symbol, no listed options | no | "No listed options for this ticker." | error |
| `CODE_UNKNOWN_EXPIRY` | `PROVIDER_UNKNOWN_EXPIRY` | expiry not in the provider's list | no | "That expiry is no longer listed — reload the expirations." | error |
| `CODE_EMPTY_CHAIN` | `PROVIDER_EMPTY_CHAIN` | expiry listed, contract payload empty | **yes** | "The provider returned an empty chain for this expiry." | warning |
| `CODE_RATE_LIMITED` | `PROVIDER_RATE_LIMITED` | HTTP 429 / IB rate limit | **yes** (`retry_after`) | "Rate limited by the data source — wait a moment and retry." | warning |
| `CODE_NETWORK` | `PROVIDER_NETWORK` | DNS/TLS/timeout/refused/offline | **yes** | "Network error reaching the data source." | warning |
| `CODE_NOT_AUTHENTICATED` | `PROVIDER_NOT_AUTHENTICATED` | IB session not logged in (401 / `authenticated:false`) | no | "Interactive Brokers session is not logged in — log in to the Client Portal Gateway." | auth |
| `CODE_FORBIDDEN` | `PROVIDER_FORBIDDEN` | entitlement / account refusal (403) | no | "The data source refused the request (entitlement or account problem)." | error |
| `CODE_PROTOCOL` | `PROVIDER_PROTOCOL` | unexpected upstream shape / unexpected bug | no | "The data source returned an unexpected response." | error |
| `CODE_UNAVAILABLE` | `PROVIDER_UNAVAILABLE` | provider disabled / dependency missing | no | "This data provider is not available in the current configuration." | unavailable |
| `CODE_UNSUPPORTED` | `PROVIDER_UNSUPPORTED` | provider cannot do the operation | no | "This provider does not support that operation." | unavailable |
| `CODE_UNKNOWN_PROVIDER` | `PROVIDER_UNKNOWN_ID` | `get()` / `set_active_provider()` with an unregistered id | no | "Unknown options data provider." | error |

### 6.2 Rules

1. **No raw upstream text in `.message`.** yfinance/curl_cffi/IB response bodies go into
   `.detail`, passed through `market.errors.redact()` and capped at 240 chars. `.detail` is never
   rendered in the UI and never put in a status line.
2. Every error raised by a provider carries `provider_id` (the stable id) and the provider's
   `source` on any attached `stale` chain.
3. `CODE_RATE_LIMITED` carries `retry_after` (seconds, float) and `retryable=True`.
4. `stale`: when a provider has a **previous** chain for `(ticker, expiry)` and the refresh
   fails with `CODE_NETWORK` or `CODE_RATE_LIMITED`, it attaches
   `stale=previous.with_flags("STALE")` to the raised error and still raises. The UI may render
   that stale chain dimmed next to the message (§12.5).
5. `ChainService` converts any **non**-`OptionsProviderError` exception escaping a provider
   into `OptionsProviderError(code=CODE_PROTOCOL, provider_id=pid, message="Unexpected provider failure", detail=type(exc).__name__)` and logs it with `logger.exception`. A UI handler must
   therefore only ever need to catch `OptionsProviderError` (plus a belt-and-braces `Exception`).
6. `OptionsProviderError` is unrelated to `IbError`; the IB provider **maps** `IbError` (§8.5),
   it does not let it escape.

### 6.3 Provider mapping tables

**IB (`market.errors.*` → generic):**

| IB exception | Generic code | Notes |
|---|---|---|
| `IbContractUnresolved` raised by `/iserver/secdef/search` (unknown symbol) | `CODE_UNKNOWN_TICKER` | |
| `IbContractUnresolved` elsewhere / no `OPT` section in `sections` | `CODE_NO_OPTIONS` | valid symbol, nothing listed |
| `IbSessionRequired` | `CODE_NOT_AUTHENTICATED` | message: log in to the gateway |
| `IbForbidden` | `CODE_FORBIDDEN` | |
| `IbRateLimited` | `CODE_RATE_LIMITED` | `retry_after = exc.retry_after` |
| `IbGatewayUnreachable`, `IbTlsError`, `IbTimeout` | `CODE_NETWORK` | `retryable=True` |
| `IbProtocolError` | `CODE_PROTOCOL` | |
| `IbConfigError` | `CODE_UNAVAILABLE` | |
| other `IbError` | `CODE_PROTOCOL` | log `exc.code` in `detail` |

**Yahoo (yfinance 1.9.0 / curl_cffi → generic):**

| Upstream signal | Generic code | Notes |
|---|---|---|
| `ValueError("Empty ticker name")` | `CODE_INVALID_TICKER` | local pre-check makes this rare |
| `.options == ()` and `.info` → `quoteType in (None, "NONE")` or `shortName` falsy | `CODE_UNKNOWN_TICKER` | mandatory disambiguation (brief §7) |
| `.options == ()` and `.info` has a real `quoteType`/`shortName` | `CODE_NO_OPTIONS` | |
| `ValueError("Expiration ... cannot be found")` | `CODE_UNKNOWN_EXPIRY` | expiry checked against cached expirations first; a desync (expirations refreshed, still missing) → `CODE_UNKNOWN_EXPIRY` |
| `option_chain()` returns `Options(calls=None, puts=None, underlying=None)` or both frames empty | `CODE_EMPTY_CHAIN` | `retryable=True` |
| `YFRateLimitError` | `CODE_RATE_LIMITED` | `retry_after` from the backoff ladder (§9.6) |
| `curl_cffi.requests.exceptions.ConnectionError`, `Timeout`, `OSError` | `CODE_NETWORK` | `retryable=True` |
| `KeyError`, `TypeError`, `YFDataException`, pandas errors, JSON errors | `CODE_PROTOCOL` | `detail` sanitised |
| `yfinance` not importable | `CODE_UNAVAILABLE` | `is_available()` is False too |

---

## 7. Registry and factory (frozen) — `otp_tracker/providers/registry.py`

```python
from dataclasses import dataclass
from typing import Callable

@dataclass(frozen=True)
class ProviderSpec:
    id: str                              # stable id: lowercase [a-z0-9_]+
    display_name: str
    description: str = ""
    factory: Callable[[], OptionsDataProvider] | None = None


class ProviderRegistry:
    """Id -> provider. Lazy singletons; enumeration never raises."""

    def __init__(self) -> None: ...

    def register(self, spec: ProviderSpec, *, replace: bool = False) -> None:
        """Duplicate id without replace=True -> ValueError."""

    def ids(self) -> tuple[str, ...]:
        """Registered ids in registration order."""

    def has(self, provider_id: str) -> bool: ...

    def get(self, provider_id: str) -> OptionsDataProvider:
        """Cached instance; built lazily on first call. Unknown id ->
        OptionsProviderError(code=CODE_UNKNOWN_PROVIDER, provider_id=provider_id)."""

    def create(self, provider_id: str) -> OptionsDataProvider:
        """Fresh instance from the factory (not cached). Unknown id -> CODE_UNKNOWN_PROVIDER."""

    def list_providers(self) -> tuple[ProviderInfo, ...]:
        """One ProviderInfo per registered spec, in registration order. NEVER raises:
        a factory that raises yields available=False + unavailable_reason."""

    def clear(self) -> None:
        """Drop cached instances (tests / provider switch). Specs stay registered."""
```

`build_default_registry` (same module, re-exported from `providers/__init__.py`):

```python
def build_default_registry(
    *,
    ib_config: Any | None = None,          # market.config.IbConfig
    ib_adapter: Any | None = None,         # market.port.MarketDataPort (IbRestAdapter or Null/Fixture)
    provider_config: Any | None = None,    # providers.config.ProviderConfig
    yahoo_client: Any | None = None,       # test seam: providers.yahoo_provider.YahooClient
    clock: Any = time.monotonic,
) -> ProviderRegistry: ...
```

- Registers, **in this order**: `"ib"` → `"yahoo"`. Order is frozen (it is the dropdown order and
  the `"ib"`-first fallback).
- `"ib"` spec: `display_name="Interactive Brokers"`,
  `description="Live option chains through the IBKR Client Portal Gateway (needs a logged-in session)."`.
  Factory: uses `ib_adapter` when given; else builds one from `ib_config` or `load_config()`
  (a config error becomes `OptionsProviderError(CODE_UNAVAILABLE)` inside the factory, which
  `list_providers()` turns into `available=False`).
- `"yahoo"` spec: `display_name="Yahoo Finance"`,
  `description="Delayed option chains from Yahoo Finance via yfinance (no login required)."`.
  Factory: `YahooFinanceProvider(client=yahoo_client, config=provider_config or load_provider_config(), clock=clock)`.
- Construction performs **no network I/O** and imports `yfinance` only inside the yahoo
  provider's client on first use.

### 7.1 Rules

- Provider ids are lowercase ASCII (`"ib"`, `"yahoo"`); never shown to the user — the UI shows
  `display_name`.
- `list_providers()` catches `OptionsProviderError` and any `Exception` per entry and returns
  `ProviderInfo(id=…, display_name=…, description=…, available=False, unavailable_reason=<message capped at 120 chars>)`.
- `get()` calls the factory at most once per id (guarded by a lock — the UI thread and worker
  threads may race the first call).
- There is **no module-level global registry**. `main.py` builds one and owns it; tests build
  their own.

---

## 8. Existing provider — `IbOptionsProvider` (`"ib"`) — `providers/ib_provider.py`

Wraps the **existing** IB market layer read-only: the same transport, the same
`/iserver/secdef/*` endpoints the resolver already calls, `IbRestAdapter.snapshots()` for
quotes, and `market.decode` for wire parsing. Nothing in `market/**` changes.

```python
class IbOptionsProvider(OptionsDataProvider):
    provider_id = "ib"
    display_name = "Interactive Brokers"

    def __init__(
        self,
        adapter: Any | None = None,            # IbRestAdapter (duck-typed: .resolver, .snapshots, .source_name)
        *,
        config: Any | None = None,             # IbConfig; defaults to getattr(adapter, "config", None)
        provider_config: ProviderConfig | None = None,  # TTLs (§10.2); default ProviderConfig()
        cache: TTLCache | None = None,
        clock: Any = time.monotonic,
        logger: logging.Logger | None = None,
    ) -> None: ...
```

(`config` is the IB connection config — same name `IbRestAdapter` uses; `provider_config` is the
provider tuning/TTL record from §10.2. `build_default_registry` passes both.)

Attributes it relies on from `IbRestAdapter` (all exist today): `adapter.resolver.transport`
(an `HttpTransport` with `.get(path, params)`), `adapter.snapshots(conids, fields)`,
`adapter.config`, `adapter.source_name == "ib"`.
Tests build it offline with `make_adapter(FakeTransport(routes))` exactly as
`tests/test_ib_adapter.py` does; add `/iserver/accounts` and a param-aware
`/iserver/marketdata/snapshot` route (the adapter pre-flights accounts and snapshots).

### 8.1 Availability

| Condition | `is_available()` |
|---|---|
| `adapter` has `source_name == "ib"` and `config.mode == "cpgw"` | `(True, None)` |
| `config.mode == "off"` (or `NullAdapter`) | `(False, "IB live data is disabled (IB_MODE=off).")` |
| `config.mode == "fixture"` (`FixtureAdapter`) | `(False, "fixture mode has no recorded option chain.")` |
| `adapter is None` | `(False, "IB chain data needs a live Client Portal Gateway (IB_MODE=cpgw).")` |

When unavailable, `list_expirations` / `get_chain` raise `CODE_UNAVAILABLE` with the same reason.
No network call in `is_available()`.

### 8.2 `list_expirations(ticker)` — algorithm

1. `symbol = normalize_ticker(ticker)`.
2. Cache key `("exp", symbol)` in the provider's `TTLCache`, TTL `ProviderConfig.ib_expirations_ttl_seconds` (default 3600 s). Hit → return.
3. `results = transport.get("/iserver/secdef/search", {"symbol": symbol, "secType": "STK"})`
   — must be a `list` (else `CODE_PROTOCOL`); pick the first mapping whose `symbol` matches
   (case-insensitive) — same selection rule as `ContractResolver._pick_stock`; if none →
   `CODE_UNKNOWN_TICKER`.
4. Read the `OPT` sections: `sections[*].months` is `"JUL22;OCT22"` **or** a list of tokens
   (reuse the `_section_months` logic — copy it into `ib_provider.py`; do **not** edit
   `contracts.py`). `months == {}` → `CODE_NO_OPTIONS`. Keep `underlying_conid = int(results[i]["conid"])`.
5. For each month token `MMMYY` (ascending):
   - `strikes = transport.get("/iserver/secdef/strikes", {"conid": underlying_conid, "secType": "OPT", "month": token, "exchange": "SMART"})` → `{call: [...], put: [...]}` (must be a mapping else `CODE_PROTOCOL`); pick up to **two** probe strikes: the lowest `call` value and the lowest `put` value (if present).
   - for each probe `(strike, "C" | "P")`:
     `records = transport.get("/iserver/secdef/info", {"conid": underlying_conid, "secType": "OPT", "month": token, "strike": str(strike), "right": r, "exchange": "SMART"})`
     → list; collect every `maturityDate` (`YYYYMMDD`) → `date`.
6. Union, de-duplicate, sort ascending. Empty result → `CODE_NO_OPTIONS`.
7. Cache under `("exp", symbol)`: `{"expiries": tuple[date, ...], "months": {token: [dates]}, "underlying_conid": int}`; return `tuple[date, ...]`.

Why probes: `secdef/info` is the only IB endpoint that reveals exact maturities (weeklies +
monthlies) and it requires a strike; IB's month strike grid is the union across maturities, so a
single probe can miss a maturity whose strike grid excludes that strike. Two probes (call and
put) are the documented compromise. A missed weekly is acceptable (the chain would have come
back `PARTIAL` anyway).

Request budget: `1 search + Σ_months (1 strikes + ≤2 info)`. With ~12 month tokens that is
~37 requests at IB's 9 req/s ceiling, amortised by the 1 h cache. `list_expirations` is only
called when the user presses **Load** or the Ticker changes — never on a timer.

### 8.3 `get_chain(ticker, expiry)` — algorithm

1. `symbol = normalize_ticker(ticker)`; `exp = coerce_expiry(expiry)`.
2. Cache key `("chain", symbol, exp)` TTL `ProviderConfig.ib_chain_ttl_seconds` (default 60 s).
   Fresh hit → `chain.with_cached()`.
3. `expirations = self.list_expirations(symbol)` (cached above; the cache entry also carries
   `underlying_conid`). `exp not in expirations` → `CODE_UNKNOWN_EXPIRY`
   (`message=f"Expiry {exp.isoformat()} is not listed for {symbol}"`).
4. `month = f"{exp:%b%y}".upper()` (same token as `contracts._month_token`);
   `strikes = transport.get("/iserver/secdef/strikes", {"conid": underlying_conid, "secType": "OPT", "month": month, "exchange": "SMART"})`.
5. Resolve contracts for the exact maturity: for each `strike` in `call` (right `"C"`) and each
   `strike` in `put` (right `"P"`):
   `records = transport.get("/iserver/secdef/info", {…, "strike": str(strike), "right": r, …})`;
   keep records whose `maturityDate == f"{exp:%Y%m%d}"` and whose strike matches within `1e-6`;
   take the first match → `(right, strike, conid=int(rec["conid"]), multiplier=int(rec.get("multiplier") or 100))`.
   A strike with no record for this maturity is **skipped** and sets `partial = True`.
   If no contracts at all → `CODE_EMPTY_CHAIN`.
6. `raw = adapter.snapshots(contract_conids, DEFAULT_FIELDS)` — one call; the adapter
   chunks/pre-flights internally (import `DEFAULT_FIELDS` and `UNDERLYING_FIELDS` from
   `market.service`). Then `underlying_raw = adapter.snapshots([underlying_conid], UNDERLYING_FIELDS)`.
   Missing conid in `raw` → the record is still emitted with `bid/ask/last/mark = None`,
   `quote_state="UNRESOLVED"`, `flags=("NO_QUOTE",)` (never silently dropped).
7. Per contract: `ms = decode.decode_market_state(raw[conid], multiplier=multiplier, quote_mode=config.quote_mode, source="ib", received_at=now, underlying_conid=underlying_conid)` → build one `OptionQuoteRecord` (§8.4).
8. `underlying_price = decode.decode_underlying_price(underlying_raw.get(underlying_conid), config.quote_mode)` (only when a quote exists); `underlying_price_time = ms.as_of` of that underlying.
9. Build `OptionsChain(underlying=symbol, expiry=exp, calls=sorted_calls, puts=sorted_puts, underlying_price=…, underlying_price_time=…, as_of=datetime.now(timezone.utc), source="ib", flags=chain_flags)` where `chain_flags` includes `"UNQUOTED_CHAIN"` if no record `is_quoted`, and `"PARTIAL"` if step 5 skipped a strike.
10. Store in cache; return.

Budget: `1 strikes + 2·N_strikes info + 2 snapshot calls` per uncached expiry (IB: ~40 strikes →
~83 requests ≈ 9 s at 9 req/s). Mitigations: 60 s chain cache, 1 h expirations cache, and a
`"PARTIAL"` flag instead of failing. The UI shows a spinner for the duration (§12.5).

### 8.4 Field mapping — `MarketState` → `OptionQuoteRecord`

| `OptionQuoteRecord` | Source | Rule |
|---|---|---|
| `contract_symbol` | derived | `symbology.format_osi(symbol, exp, right, strike)` |
| `underlying` | `symbol` | normalised ticker |
| `expiry`, `right`, `strike` | step 5 | from `secdef/info` + the strikes payload |
| `bid`, `ask`, `last` | `ms.bid`, `ms.ask`, `ms.last` | `None` if `None` or `<= 0` |
| `mark` | `ms.mark` | `decode.resolve_mark` already implemented the mode precedence; if `None` → `None` (never fall back to `last`) |
| `volume` | — | **always `None`** (IB field `87` is not decoded into `MarketState` today; do not parse it here) |
| `open_interest` | `ms.open_interest` | `int(v)` if not `None` else `None` + flag `OI_MISSING` |
| `iv` | `ms.iv` | already percent points (`decode.parse_iv`) |
| `in_the_money` | derived | `decode.intrinsic_value(right, strike, underlying_price)`; `> 0` → True; `None` when the underlying price is unknown |
| `multiplier` | `secdef/info` `multiplier` | default 100; flag `NON_STANDARD_CONTRACT_SIZE` when `!= 100` |
| `currency` | — | `"USD"` (IB snapshot has no currency field; fixed for the US listings this app uses) |
| `last_trade_at` | — | `None` |
| `quote_state` | `ms.state` | one of `QUOTE_STATES` |
| `flags` | derived | `NO_QUOTE` when `not is_quoted`; `OI_MISSING`; `NON_STANDARD_CONTRACT_SIZE` |
| `source` | — | `"ib"` |

### 8.5 Errors

`IbError` subclasses are caught at the public boundary of `list_expirations` / `get_chain` and
re-raised as `OptionsProviderError` using the §6.3 table (`provider_id="ib"`,
`detail=market.errors.redact(str(exc))`). `IbContractUnresolved` gets the context-dependent code
(unknown ticker vs no options). Never let `IbError` escape.

### 8.6 Proof that existing behaviour is unchanged

- Files that must be **byte-identical** after the backend track:
  `src/otp_tracker/market/**`, `src/otp_tracker/legs.py`, `src/otp_tracker/models.py`,
  `src/otp_tracker/pnl.py`, `src/otp_tracker/store.py`, `src/otp_tracker/app_state.py`,
  `src/otp_tracker/components/**`, `src/otp_tracker/views/**`, `src/otp_tracker/app.py`.
- `git diff --name-only <base>..HEAD -- src/otp_tracker/market src/otp_tracker/store.py src/otp_tracker/app_state.py`
  must be empty at the end of the backend track.
- `src/otp_tracker/symbology.py` only gains `format_osi` (a new function; no existing line changes).
- `src/main.py` only gains an additive block (§11.2). `_build_service` still returns the same
  `LiveDataService`, still sets `state.live_service` / `state.market_service` / `state.market_mode`.
- The existing suite (731 passed, 11 skipped) is re-run at every backend step.

---

## 9. New provider — `YahooFinanceProvider` (`"yahoo"`) — `providers/yahoo_provider.py`

### 9.1 Dependency

Pin **`yfinance==1.9.0`** (brief §8) in `requirements.txt` and `pyproject.toml` `[project].dependencies`.
Do not pin `curl_cffi`; 1.9.0 enforces `curl_cffi>=0.17` (keep it). Do not pass a custom
`requests.Session` (1.9.0 raises `YFDataException`). `yf.config.network.retries = 2` is set
once in `YFinanceClient._load()`.

### 9.2 Seams (frozen names) — the only place yfinance is imported

```python
# providers/yahoo_provider.py
class YahooClient(Protocol):
    def expirations(self, ticker: str) -> Sequence[str]: ...
    def chain(self, ticker: str, expiry_iso: str) -> "YahooChainPayload": ...
    def info(self, ticker: str) -> Mapping[str, Any]: ...

@dataclass(frozen=True)
class YahooChainPayload:
    """yfinance's Options namedtuple flattened to plain Python values.
    None frames == Options(calls=None, puts=None, underlying=None)."""
    calls: Sequence[Mapping[str, Any]] | None
    puts: Sequence[Mapping[str, Any]] | None
    underlying: Mapping[str, Any] | None

class YFinanceClient:
    """The real YahooClient. Imports yfinance + pandas lazily in _load()."""

class YahooFinanceProvider(OptionsDataProvider):
    provider_id = "yahoo"
    display_name = "Yahoo Finance"

    def __init__(self, *, client: YahooClient | None = None,
                 config: ProviderConfig | None = None,
                 cache: TTLCache | None = None,
                 clock: Callable[[], float] = time.monotonic,
                 logger: logging.Logger | None = None) -> None: ...
```

All provider logic (sentinel rules, mapping, cache, rate limit, error translation of its own
validation errors) is pure Python over `YahooClient`. Only `YFinanceClient` touches yfinance.

`YFinanceClient` responsibilities (frozen behaviour):

| Method | yfinance call | Returns / raises |
|---|---|---|
| `expirations(ticker)` | `yf.Ticker(ticker).options` | `tuple[str, ...]` (raw ISO strings, may be empty). `ValueError` empty-ticker → `CODE_INVALID_TICKER`; `YFRateLimitError` → `CODE_RATE_LIMITED`; `OSError`/curl_cffi connection/timeout → `CODE_NETWORK`; `KeyError/TypeError/YFDataException` → `CODE_PROTOCOL` |
| `chain(ticker, expiry_iso)` | `yf.Ticker(ticker).option_chain(expiry_iso)` | `YahooChainPayload` (rows = plain dicts; `NaN → None`; `lastTradeDate` → ISO-8601 UTC `str` or `None`; `inTheMoney`/`contractSize`/`currency` as-is). `ValueError("Expiration ... cannot be found")` → `CODE_UNKNOWN_EXPIRY`. **`calls is None` is returned as `calls=None`, not raised** |
| `info(ticker)` | `yf.Ticker(ticker).info` | `dict` (may be sparse) |

`YFinanceClient` must construct a **new `yf.Ticker` per call** and never cache one (yfinance caches
`.options` forever per instance). `_load()` sets `yf.config.network.retries = 2` once.

### 9.3 `list_expirations(ticker)`

1. `symbol = normalize_ticker(ticker)`; if `not self.is_available()[0]` → `CODE_UNAVAILABLE`.
2. Cache `("exp", symbol)` TTL `config.yahoo_expirations_ttl_seconds` (default 900 s) → hit returns.
3. `raw = self._call(self.client.expirations, symbol)` (rate-limited, see §9.6).
4. `raw` empty: disambiguate with **one** cached `.info` call (cache `("info", symbol)`, TTL 3600 s):
   - `not info or info.get("quoteType") in (None, "NONE") or not info.get("shortName")` → `CODE_UNKNOWN_TICKER`;
   - else → `CODE_NO_OPTIONS`.
   (`.info` is only ever called on this path, never for a healthy ticker.)
5. Parse each string with `date.fromisoformat`; unparseable → `CODE_PROTOCOL`. Sort, de-duplicate.
   Empty → `CODE_NO_OPTIONS`.
6. Cache, return `tuple[date, ...]`.

### 9.4 `get_chain(ticker, expiry)`

1. `symbol = normalize_ticker(ticker)`; `exp = coerce_expiry(expiry)`; unavailable → `CODE_UNAVAILABLE`.
2. Cache `("chain", symbol, exp)` TTL `config.yahoo_chain_ttl_seconds` (default 60 s):
   - fresh → return `chain.with_cached()` (records `quote_state="CACHED"`, `"CACHED"` flag on chain + records);
   - stale/absent → continue (keep the stale entry in hand for step 7).
3. `exps = self.list_expirations(symbol)`; `exp not in exps` → `CODE_UNKNOWN_EXPIRY`.
4. `payload = self._call(self.client.chain, symbol, exp.isoformat())`.
5. `payload.calls is None and payload.puts is None` (or both empty) → `CODE_EMPTY_CHAIN` (`retryable=True`).
6. Map rows (§9.5): `calls = tuple(sorted(records, key=lambda r: r.strike))`, same for puts.
   A row whose `strike` is missing/≤ 0/NaN is skipped; if every row is skipped → `CODE_EMPTY_CHAIN`.
7. Build the chain (§9.5 chain fields); store in cache; return.
8. **On failure** (caught `OptionsProviderError` with `code in {CODE_NETWORK, CODE_RATE_LIMITED}`):
   if a previous chain for this key exists, attach `stale=previous.with_flags("STALE")` and
   re-raise. Other codes propagate without `stale`.

### 9.5 Row mapping — yfinance row dict → `OptionQuoteRecord` (authoritative)

`quoted := bid is not None and ask is not None and bid > 0 and ask > 0`.

| Record field | yfinance key | Rule |
|---|---|---|
| `contract_symbol` | `contractSymbol` | copy; if missing/blank → `symbology.format_osi(symbol, exp, right, strike)` |
| `underlying` | — | `symbol` (normalised) |
| `expiry` | — | `exp` (argument) |
| `right` | frame origin | calls → `"CALL"`, puts → `"PUT"` |
| `strike` | `strike` | `float`; missing/NaN/≤ 0 → **skip row** |
| `bid` | `bid` | `None` if missing/NaN/≤ 0, else `float` |
| `ask` | `ask` | same |
| `last` | `lastPrice` | `None` if missing/NaN/≤ 0 else `float` (never used for `mark`) |
| `mark` | *(derived)* | `(bid + ask) / 2` iff `quoted`, else `None` |
| `volume` | `volume` | `None` if missing/NaN else `int` |
| `open_interest` | `openInterest` | `None` if missing/NaN else `int`; `None` ⇒ flag `OI_MISSING` |
| `iv` | `impliedVolatility` | raw accepted iff `quoted` and raw is not None and `raw > 1e-4` and `raw < 5.0`; then `iv = raw * 100.0` (**percent points**). Otherwise `iv = None` and, if a raw value was present, flag `IV_PLACEHOLDER` |
| `in_the_money` | `inTheMoney` | `bool(v)` if not None/NaN else `None` |
| `multiplier` | `contractSize` | `100` always; if the string is present and `!= "REGULAR"` → flag `NON_STANDARD_CONTRACT_SIZE` (never parse it as a number — it is a classification string) |
| `currency` | `currency` | copy or `None` |
| `last_trade_at` | `lastTradeDate` | parse ISO → UTC-aware `datetime`; `None` if absent. `STALE_TRADE` flag when `as_of - last_trade_at > timedelta(days=STALE_TRADE_DAYS)` |
| `quote_state` | `underlying["marketState"]` + `quoted` | see below |
| `flags` | derived | `NO_QUOTE` if not `quoted`; `IV_PLACEHOLDER`; `OI_MISSING`; `STALE_TRADE`; `NON_STANDARD_CONTRACT_SIZE` |
| `source` | — | `"yahoo"` |

`quote_state` (never `"LIVE"` — Yahoo option quotes are delayed and carry no exchange timestamp):

| `marketState` | `quoted` | `quote_state` |
|---|---|---|
| `"REGULAR"` | yes | `"DELAYED"` |
| `"REGULAR"` | no | `"UNRESOLVED"` |
| anything else / missing | yes | `"FROZEN"` |
| anything else / missing | no | `"UNRESOLVED"` |

Chain-level fields:

| Chain field | Rule |
|---|---|
| `underlying_price` | `underlying["regularMarketPrice"]` → float if > 0 else `None` |
| `underlying_price_time` | `underlying["regularMarketTime"]` epoch seconds → UTC `datetime`; `None` if absent/≤ 0 |
| `as_of` | `datetime.now(timezone.utc)` at the end of the fetch |
| `source` | `"yahoo"` |
| `flags` | `UNQUOTED_CHAIN` if no record `is_quoted`; `MARKET_CLOSED` if `marketState` is present and `!= "REGULAR"` |

### 9.6 Rate limiting, backoff, no inline long retries

- **Token bucket / pacing**: minimum interval between network calls
  `config.yahoo_min_interval_seconds` (default `1.0` s; burst 1) guarded by a
  `threading.Lock`. Implement as `_pace()` called before every `YahooClient` call (and the
  `.info` fallback). `0` disables pacing (tests).
- **429 ladder**: on `CODE_RATE_LIMITED`, set `self._blocked_until = now + retry_after` and raise
  with `retry_after ∈ {30, 60, 120, 240, 480, 900}` (first hit 30 s; double per consecutive hit;
  cap 900 s; reset to 30 s after any successful call). While `clock() < self._blocked_until`, both
  public methods raise `CODE_RATE_LIMITED` **immediately, without calling the client** and without
  advancing the ladder (impatient re-clicks cannot extend the block).
- **Transient network**: one immediate retry after `1.0` s for `CODE_NETWORK`, then raise
  (`retryable=True`). Never retry `CODE_PROTOCOL`, `CODE_UNKNOWN_EXPIRY`, ticker codes.
- No sleep longer than 1 s anywhere in the provider.

### 9.7 Caching

`providers/cache.py` (frozen):

```python
class TTLCache:
    """Thread-safe TTL map. One lock; monotonic clock (injectable for tests)."""

    def __init__(self, *, clock: Callable[[], float] = time.monotonic,
                 max_entries: int = 128) -> None: ...

    def get(self, key: Any) -> tuple[Any | None, bool]:
        """(value, fresh). Absent -> (None, False). Expired -> (value, False) so the
        caller can use it as a stale fallback."""

    def put(self, key: Any, value: Any, ttl_seconds: float) -> None: ...
    def clear(self) -> None: ...
```

When `max_entries` is exceeded the oldest-inserted entry is dropped.

Keys: `("exp", symbol)`, `("info", symbol)`, `("chain", symbol, expiry)`.

- Cache hits inside TTL are served without a client call and tagged `CACHED` (§5.1).
- Stale entries stay in the cache for the stale-fallback path (§9.4 step 8) until overwritten or
  `clear_cache()`.
- `clear_cache()` empties the cache (and does **not** reset the 429 ladder).
- **On-disk cache is deferred** (§17); the 60 s memory TTL is what v1 ships.

### 9.8 Errors

All upstream exceptions are translated inside `YFinanceClient` per §6.3 and carry
`provider_id="yahoo"`, `detail=redact(str(exc))`. The provider itself raises only
`CODE_INVALID_TICKER`, `CODE_UNKNOWN_TICKER`, `CODE_NO_OPTIONS`, `CODE_UNKNOWN_EXPIRY`,
`CODE_EMPTY_CHAIN`, `CODE_RATE_LIMITED`, `CODE_NETWORK`, `CODE_UNAVAILABLE` (plus pass-through
of client errors).

---

## 10. Selection, configuration and persistence — `providers/config.py`

### 10.1 Where the active provider lives

| Layer | Where | Notes |
|---|---|---|
| Process env | `OPTIONS_PROVIDER` (`"ib"` / `"yahoo"`) | highest precedence; for scripts/tests |
| Config file | `data/options_provider.json` (`{"active_provider": "yahoo", …}`) | written by the UI when the user changes the selector; **gitignored** |
| Runtime | `ChainService.active_id` | the single source of truth the UI reads |
| Default | `"ib"` | preserves today's behaviour |

Precedence: **env `OPTIONS_PROVIDER` > file `active_provider` > `"ib"`**.
The file is the *persisted UI choice*; `set_active_provider()` rewrites it.

### 10.2 API (frozen)

```python
PROVIDER_CONFIG_PATH = Path("data/options_provider.json")   # relative to PROJECT_ROOT
ENV_ACTIVE_PROVIDER = "OPTIONS_PROVIDER"
DEFAULT_PROVIDER_ID = "ib"

@dataclass(frozen=True)
class ProviderConfig:
    active_provider: str = "ib"
    yahoo_enabled: bool = True
    yahoo_min_interval_seconds: float = 1.0      # 0..10
    yahoo_chain_ttl_seconds: float = 60.0        # 5..3600
    yahoo_expirations_ttl_seconds: float = 900.0 # 5..3600
    ib_chain_ttl_seconds: float = 60.0           # 5..3600
    ib_expirations_ttl_seconds: float = 3600.0   # 5..3600

def provider_config_path(root: str | Path | None = None) -> Path: ...
def load_provider_config(env: Mapping[str, str] | None = None,
                         root: str | Path | None = None) -> ProviderConfig: ...
def save_active_provider(provider_id: str, *, root: str | Path | None = None) -> bool: ...
```

Rules:

- `root=None` → `market.config.PROJECT_ROOT`. JSON keys mirror the dataclass field names.
- Unknown JSON keys are ignored on load and **preserved** on save (read-modify-write).
- Invalid JSON / unreadable file → built-in defaults + `logger.warning`, **never raise** (same
  discipline as `market.config`'s config-error handling in `main._load_market_config`).
- Numeric values are clamped to the ranges above; a bad type falls back to the default.
- `save_active_provider`: atomic (`tmp` + `os.replace`), `chmod 0600`, creates `data/` if needed,
  returns `False` (and logs) on `OSError` — the UI must not crash because a preference could not
  be written.
- `load_provider_config` does **not** validate the id against the registry (it has no registry);
  `ChainService` resolves it (§11.1).

### 10.3 Rules for selecting a provider

- The UI writes the choice only through `ChainService.set_active_provider(id)` → persists.
- Never auto-substitute a different provider when the active one is unavailable or failing.
  A dead IB gateway must not silently turn the screen into Yahoo data. The UI shows the error
  and the user picks again.
- An unknown id from config/env is resolved by `ChainService`: fall back to `"ib"` if registered,
  else the first registered id, and record a warning (§11.1).

---

## 11. `ChainService` — the async façade the UI talks to (frozen) — `providers/service.py`

Mirrors `market/service.py`: owns the async boundary, the active selection, and the
single-flight map; holds no domain data of its own.

```python
class ChainService:
    def __init__(
        self,
        registry: ProviderRegistry,
        *,
        active_id: str | None = None,
        config: ProviderConfig | None = None,
        persist: bool = True,
        config_root: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None: ...

    @property
    def active_id(self) -> str: ...
    @property
    def warnings(self) -> tuple[str, ...]: ...        # e.g. unknown configured id fallback

    def list_providers(self) -> tuple[ProviderInfo, ...]: ...

    def set_active_provider(self, provider_id: str) -> ProviderInfo: ...

    async def list_expirations(self, ticker: str, *, provider_id: str | None = None) -> tuple[date, ...]: ...

    async def get_chain(self, ticker: str, expiry: date, *, provider_id: str | None = None) -> OptionsChain: ...

    def clear_cache(self) -> None: ...
```

### 11.1 Contract

- **Construction**: `registry` with no specs → raises `OptionsProviderError(code=CODE_UNAVAILABLE,
  message="no options providers registered")`. Active resolution:
  `active_id` if `registry.has(active_id)`; else `"ib"` if registered; else `registry.ids()[0]`;
  when the requested id was unknown, append to `warnings`:
  `"Unknown options provider {requested!r} in configuration — using {resolved!r}."`
  `config=None` → `load_provider_config()`.
- `list_providers()` → `self.registry.list_providers()` (sync, no network, never raises).
- `set_active_provider(provider_id)`: unknown id → `OptionsProviderError(code=CODE_UNKNOWN_PROVIDER,
  provider_id=provider_id)`; otherwise set, persist when `persist` (`save_active_provider(id, root=config_root)`),
  and return the `ProviderInfo` for that id from `self.list_providers()`.
- `list_expirations` / `get_chain`: `pid = provider_id or self.active_id`; `provider = registry.get(pid)`;
  call `provider.list_expirations(ticker)` / `provider.get_chain(ticker, expiry)` in a worker thread
  (`asyncio.to_thread`), single-flight per key:
  `("exp", pid, ticker)` and `("chain", pid, ticker, coerce_expiry(expiry))`.
- **Single-flight**: two concurrent identical requests share one worker call; awaiters use
  `asyncio.shield(task)` so cancelling one caller does not kill the shared call. The entry is
  removed when the task completes (success or failure).
- **Errors**: `OptionsProviderError` from the provider propagates unchanged (same object). Any
  other exception → wrapped `CODE_PROTOCOL` (§6.2 rule 5), logged.
- The optional `provider_id=` keyword lets the UI pin a request to the provider it displayed when
  the request started (deterministic across a mid-flight selector change, §12.2).
- `clear_cache()` → `provider.clear_cache()` for every registered provider (ignore errors).

Illustrative single-flight body:

```python
async def _run(self, key: tuple, func, *args):
    task = self._inflight.get(key)
    if task is None or task.done():
        task = asyncio.ensure_future(asyncio.to_thread(func, *args))
        self._inflight[key] = task
        task.add_done_callback(lambda t, k=key: self._inflight.pop(k, None))
    return await asyncio.shield(task)
```

### 11.2 Wiring in `main.py` (additive; the only backend edit to `main.py`)

```python
# inside _build_service(state), after the LiveDataService is built and state.live_service set:
provider_config = load_provider_config()
registry = build_default_registry(
    ib_config=config,
    ib_adapter=adapter,
    provider_config=provider_config,
)
chain_service = ChainService(
    registry,
    active_id=provider_config.active_provider,
    config=provider_config,
)
state.chain_service = chain_service
```

Plus the matching import line at the top of `main.py`:
```python
from otp_tracker.providers import ChainService, build_default_registry, load_provider_config
```

- `state.chain_service` is **not** declared on the `AppState` dataclass (same pattern as
  `state.live_service`), so `app_state.py` is not edited by either track. The UI reads
  `getattr(state, "chain_service", None)`.
- All of the above sits inside the existing `with suppress(Exception):` block of `_build_service`
  (or its own `try/except Exception`) so a provider-config problem never prevents startup — same
  spirit as `_load_market_config`. When it fails, `state.chain_service` stays unset and the chain
  screen shows its "service not available" notice.
- `main()` still builds/starts exactly one `LiveDataService`; no new asyncio task, no shutdown hook
  (`ChainService` has no lifecycle — providers are lazy and stateless beyond their caches).

---

## 12. UI contract — `/chain` screen

The UI coder owns layout/visual design; this section freezes the **data binding, widget keys,
state machine, and rendering rules** that tests and the backend depend on.

### 12.1 Route and shell (`app.py`)

- Append `/chain` **at the end** — indices 0–3 keep their meaning (a frozen widget test walks
  rail indices 1..3):

```python
ROUTES = ("/", "/strategies", "/summary", "/ledger", "/chain")
_TITLES = ("Positions", "Strategies", "Summary", "Ledger", "Chain")
```

- 5th `ft.NavigationRailDestination` with `label="Chain"`, an options-style icon
  (`ft.Icons.CANDLESTICK_CHART_OUTLINED` / `ft.Icons.CANDLESTICK_CHART`).
- `_build_view`: `if route == "/chain": return build_chain_view(page)`.

### 12.2 Screen state machine — `views/chain_view.py`

```python
TITLE = "Options Chain"

@dataclass
class ChainScreenState:            # UI-internal; attribute names are frozen for tests
    ticker: str = "AAPL"
    provider_id: str = ""
    expirations: tuple[date, ...] = ()
    expiry: date | None = None
    chain: "OptionsChain | None" = None
    loading: bool = False
    error: "OptionsProviderError | None" = None
    request_seq: int = 0
```

`ChainScreen(page, state, service)` owns the controls; `build_chain_view(page)` constructs it,
assigns **`state.chain_screen = screen`** (mirrors `state.contract_table`), returns `screen.build()`.
Expose on the screen (frozen names used by widget tests):
`state` (`ChainScreenState`), `provider_select`, `ticker_field`, `load_button`,
`expiry_select`, `refresh_button`, `error_text`, `loading_ring`, `table_slot`, `source_line`.

**Construction** (`__init__` / `build()`):

- `providers = service.list_providers() if service is not None else ()`.
- `provider_select = build_provider_selector(providers, service.active_id if service else "", self.on_provider_change)`.
- `state.provider_id = service.active_id if service else ""`; `state.ticker = "AAPL"`.
- `expiry_select` starts with no options and `disabled=True`; `loading_ring.visible = False`;
  `error_text.visible = False`; `table_slot` holds the `chain-notice` placeholder.

**Operations** (all async ones mutate state, then call `self.render()` + one `page.update()`):

| Trigger | Handler | Behaviour |
|---|---|---|
| mount | `build_chain_view` | if `service` is present → schedule `load_current()` (auto-load the prefilled ticker) |
| Load button / Enter | `on_load_click` | `page.run_task(screen.load_current)` |
| Provider dropdown `on_select` | `on_provider_change` | `state.provider_id = new_id`; `state.chain = None` (never show the old provider's chain under the new name); `service.set_active_provider(new_id)` (catch `OptionsProviderError` → show error, revert `provider_select.value` to `state.provider_id`); then `page.run_task(screen.load_current)` |
| Expiry dropdown `on_select` | `on_expiry_change` | `page.run_task(screen.refresh_chain)` |
| Refresh button | `on_refresh_click` | `page.run_task(screen.load_current)` (full: expirations + chain) |

`async def load_current(self) -> None` (the one function tests await):

1. `if self.service is None:` → render the "no service" notice, return.
2. `self.state.request_seq += 1; seq = self.state.request_seq`
3. `provider_id = self.provider_select.value` (the id currently displayed); `ticker = normalize_ticker(self.ticker_field.value)` — an `OptionsProviderError` here is shown like any other.
4. `state.loading = True; state.error = None; render(); page.update()`
5. `exps = await self.service.list_expirations(ticker, provider_id=provider_id)`
6. `if seq != self.state.request_seq: return` (a newer request superseded this one → discard, no render)
7. update `state.expirations`, rebuild the expiry dropdown (nearest first: `exps` is ascending; label `"YYYY-MM-DD · Nd"`), choose `expiry = state.expiry if state.expiry in exps else exps[0]`
8. `chain = await self.service.get_chain(ticker, expiry, provider_id=provider_id)`
9. `if seq != self.state.request_seq: return`
10. `state.chain = chain; state.loading = False; state.error = None; render(); page.update()`

`async def refresh_chain(self) -> None`: same sequence from step 2 but skipping
`list_expirations` (it uses `state.expirations` and the dropdown's expiry).

Error handling in both: `except OptionsProviderError as exc:` → `state.loading = False;
state.error = exc;` (keep `state.chain` unless the provider changed), render. `except Exception as exc:`
→ log, wrap into `OptionsProviderError(code=CODE_PROTOCOL, detail=type(exc).__name__)` and render
the same way. **No traceback ever reaches the user.**

Out-of-order rule: the `request_seq` guard above is mandatory — switching provider or ticker
quickly must never let an older response overwrite a newer one.

### 12.3 Frozen widget keys

| Key | Control | Notes |
|---|---|---|
| `chain-provider-select` | `ft.Dropdown` (`on_select`) | options from `service.list_providers()`; value = active id |
| `chain-ticker-field` | `ft.TextField` | default `"AAPL"`; `on_submit` = Load; `capitalization=CHARACTERS` optional; `width≈120` |
| `chain-load-button` | `ft.FilledButton` | "Load chain" |
| `chain-expiry-select` | `ft.Dropdown` (`on_select`) | one option per expiry, key = ISO date (`"2027-01-15"`) |
| `chain-refresh-button` | `ft.Button` | "Refresh" |
| `chain-error` | `ft.Text` (inside `chain-error-slot` container) | `value = exc.user_message` (+ stale note); hidden when no error |
| `chain-loading` | `ft.ProgressRing` | `visible = state.loading` |
| `chain-source-line` | `ft.Text` | e.g. `"Yahoo Finance · 2027-01-15 · AAPL @ 187.42 · as of 15:04:05 UTC"` |
| `chain-notice` | `ft.Text` | service-missing / no-providers / empty-expirations notices |
| `calls-panel`, `puts-panel` | `ft.Container` | each holds a title (`Calls` / `Puts`) + table |
| `calls-table`, `puts-table` | `fdt.DataTable2` | built by `components/chain_table.py` |

### 12.4 Provider selector behaviour

- `build_provider_selector(providers: Sequence[ProviderInfo], active_id: str, on_select: Callable[[str], None]) -> ft.Dropdown`
  (in `components/provider_selector.py`):
  ```python
  selector = ft.Dropdown(
      key="chain-provider-select",
      label="Data source",
      value=active_id,
      width=280,
      dense=True,
      options=[
          ft.DropdownOption(
              key=p.id,
              text=p.display_name + ("" if p.available else " (unavailable)"),
              disabled=not p.available,
          )
          for p in providers
      ],
  )
  selector.on_select = lambda e=None: on_select(selector.value)
  return selector
  ```
  (Flet 1.0.5: `ft.Dropdown` uses **`on_select`**, not `on_change`; the chosen id is `control.value`.
  `ft.DropdownOption(disabled=...)` exists — verified.)
- The selector is populated **from the registry via `service.list_providers()`** — never a
  hard-coded list. Tooltip/help text may show `p.description` or `p.unavailable_reason`.
- If the active id is unavailable, it stays the `value` (the screen shows the failure on load);
  the UI must **not** auto-pick another provider.
- Changing the provider: `set_active_provider(new_id)` → re-run `load_current()` for the current
  ticker; keep `state.expiry` if the new provider lists it, else nearest.
- The selector is disabled while `state.loading`.

### 12.5 Rendering matrix

Severity palette is UI-owned; map error codes as in §6.1 (error / warning / auth / unavailable).

| Condition | Table area | `chain-error` | Controls |
|---|---|---|---|
| `service is None` | `chain-notice`: "Options data service is not available in this session." | hidden | selector + buttons `disabled=True` |
| `service.list_providers() == ()` | `chain-notice`: "No options data providers are registered." | hidden | disabled |
| loading, no chain yet | spinner (`chain-loading`) + "Loading…" | hidden | disabled |
| loading, previous chain on screen | previous tables kept, `opacity=0.5` | hidden | disabled |
| error, `exc.stale is None` | `chain-notice`: "No chain to display." | `exc.user_message`, severity colour | enabled |
| error, `exc.stale` is a chain | render `exc.stale` (dimmed, `STALE` in source line) | `exc.user_message + " Showing the last cached chain."` | enabled |
| chain loaded, non-empty | `calls-panel` + `puts-panel` | hidden | enabled |
| chain loaded, empty | `chain-notice`: "No contracts for this expiry." | hidden | enabled |
| expirations empty (defensive) | `chain-notice`: "No expirations listed for {ticker}." | hidden | enabled |

`chain-source-line` shows `"{provider display_name} · {expiry} · {ticker} @ {underlying_price:,.2f} · as of {as_of:%H:%M:%S} UTC"`
with `—` for a missing underlying price, plus `" · CACHED"` / `" · STALE"` when the chain flags
say so, and `" · PARTIAL"` when `"PARTIAL"` is flagged.

### 12.6 Chain table (`components/chain_table.py`)

```python
def build_chain_tables(chain: OptionsChain) -> ft.Control: ...
```

- Two side-by-side panels (`ft.Row(vertical_alignment=START, spacing=12, scroll=ft.ScrollMode.AUTO, expand=True)`);
  on narrow windows the Row wraps (`wrap=True` + fixed panel widths ≈ 560) so nothing overflows
  the 1100×700 minimum window.
- Columns (frozen minimum, in this order): **Strike · Bid · Ask · Last · Mark · Vol · OI · IV · ITM**.
- Cells follow §4.2 (`_price`, `_count`, `_iv`, ITM badge). `None` → `"—"`.
- One `ft.DataRow` per `OptionQuoteRecord`, `key=f"row-{record.contract_symbol}"` (stable key).
- Each table's `empty` text: `"No calls"` / `"No puts"`.
- Optionally show `record.flags` as a tooltip — never as visible text.
- Do not merge calls and puts positionally; they have independent strike grids.

### 12.7 Defaults, responsiveness, polish

- Default ticker `"AAPL"`; auto-load on mount; expiry = **nearest** listed (`expirations[0]`).
- Toolbar is `ft.Row(wrap=True, spacing=8, run_spacing=8)`; root is `ft.Column(expand=True, spacing=12)`
  inside the shell's padded content container.
- Typography: screen title 18–20 bold; panel titles 13–14 bold; table text 12; status/error 12.
  Spacing scale 8/12/16.
- The screen must not assume a wide window; the shell minimum is 1100×700
  (`main.py:195-196`).
- No new `state` fields in `app_state.py`; use `getattr(state, "chain_service", None)` and set
  `state.chain_screen` dynamically (same pattern as `state.live_service`).

### 12.8 What the UI track must not do

- No `import yfinance`, no `from ..providers.ib_provider import …` / `yahoo_provider`, no network
  calls, no `market.*` imports.
- No edits to `providers/**`, `market/**`, `main.py`, `app_state.py`, `requirements.txt`,
  `pyproject.toml`, `app.py` route indices 0–3.
- No silent provider fallback; no catching bare `Exception` without rendering an error.

---

## 13. Test plan

### 13.1 Backend tests (new files, offline only)

`tests/test_providers_models.py`
- `normalize_ticker` (`" aapl "`→`"AAPL"`, `"brk-b"`, `"^spx"`, `"000001.ss"`, `""` → code, `"bad ticker"` → code, 13-char → code).
- `coerce_expiry(date)`, `datetime→date`, `"2027-01-15"`, garbage → `CODE_UNKNOWN_EXPIRY`.
- record/chain flags: `with_cached()` sets `quote_state="CACHED"` and adds `"CACHED"` once; `is_quoted` matrix.
- `OptionsChain.is_empty`, `.strikes` (union, sorted), `.rows()` ordering.
- `format_osi` round-trip through `symbology.parse`.
- `OptionsProviderError`: `str`, `user_message` for each code, `detail` is redacted/capped, defaults.

`tests/test_provider_registry.py`
- registration order, `ids()`, duplicate without/replace, `get` singleton vs `create` fresh.
- unknown id → `CODE_UNKNOWN_PROVIDER` (both `get` and `create`).
- factory raising → `list_providers()` returns `available=False` + non-empty reason, no raise.
- `build_default_registry()` ids `("ib","yahoo")`; yahoo `available` mirrors `find_spec("yfinance")`.

`tests/test_provider_config.py`
- defaults; env override; file value; env > file; unknown keys preserved on save; corrupt JSON → defaults;
- clamping; `save_active_provider` round-trip; unwritable root → returns False, no raise.

`tests/test_chain_service.py` (use `asyncio.run`, like `tests/test_live_service.py`)
- provider called on a **non-main thread** (`threading.current_thread() is not threading.main_thread()`).
- single-flight: two `asyncio.gather`ed identical `get_chain` → one provider call.
- `provider_id=` override; `set_active_provider` persists (tmp root) and returns `ProviderInfo`;
  unknown id raises; config with unknown id falls back + `warnings`.
- provider `RuntimeError` → `CODE_PROTOCOL`; `OptionsProviderError` propagated unchanged.
- empty registry → `CODE_UNAVAILABLE`.

`tests/test_ib_provider.py` (offline `FakeTransport`, pattern of `tests/test_ib_adapter.py`)
- `list_expirations("AMD")` from `search_amd.json` + a param-aware `strikes`/`info` route
  (fixtures `info_amd_jul22_85c.json` already carry two maturities for one month).
- `get_chain("AMD", date(2022,7,15))`: calls/puts from a param-aware snapshot route;
  asserts bid/ask/mark, `iv == 41.7` (percent), `quote_state` from `6509`, `source == "ib"`,
  sorted strikes, `contract_symbol` OCC, `multiplier`.
- unknown ticker / no OPT section / unknown expiry / empty chain → the four codes.
- `IbSessionRequired` → `NOT_AUTHENTICATED`; `IbRateLimited` → `RATE_LIMITED` with `retry_after`;
  `IbGatewayUnreachable` → `NETWORK`; `IbProtocolError` → `PROTOCOL`.
- `NullAdapter` / `FixtureAdapter` → `is_available()[0] is False`; method calls → `CODE_UNAVAILABLE`.
- TTL: second `get_chain` within TTL adds zero transport calls and sets `CACHED`.
- `PARTIAL` flag when a strike has no record for the maturity.

`tests/test_yahoo_provider.py` (fake `YahooClient`, fixtures under `tests/fixtures/yahoo/`)
- **pre-open fixture** (all `bid==ask==0.0`, `impliedVolatility` ∈ {0.00001, 0.500005}):
  bid/ask/mark None, iv None, `NO_QUOTE` + `IV_PLACEHOLDER` flags, `quote_state == "UNRESOLVED"`.
- **intraday fixture** (bid 1.20 / ask 1.30 / lastPrice 1.25 / IV 0.25 / volume 12 /
  openInterest NaN / inTheMoney true / contractSize "REGULAR"): `mark == 1.25`,
  `iv == 25.0`, `volume == 12`, `open_interest is None` + `OI_MISSING`, `in_the_money is True`,
  `multiplier == 100`, `quote_state == "DELAYED"`, `NO_QUOTE` absent.
- `contractSize "ADJUSTED"` → `NON_STANDARD_CONTRACT_SIZE`, multiplier stays 100.
- `calls=None` → `CODE_EMPTY_CHAIN` (`retryable`).
- empty expirations + `info` `quoteType "NONE"` → `UNKNOWN_TICKER`; `quoteType "MUTUALFUND"` with
  `shortName` → `NO_OPTIONS`.
- expiry not listed → `UNKNOWN_EXPIRY` and the client's `chain` is not called.
- cache hit → `CACHED` flags; TTL expiry (fake clock) → refetch.
- 429 → `RATE_LIMITED` with `retry_after == 30`; immediate second call raises with **zero**
  extra client calls; ladder 30→60→120; reset after success.
- stale: successful chain cached, then `NETWORK` → `exc.stale` present with `"STALE"` flag.
- `is_available()`: `(False, …)` without yfinance and no client; `(True, None)` with injected client.

`tests/test_provider_wiring.py`
- `main()` on a `StubPage` sets `state.chain_service`; `list_providers()` ids `("ib","yahoo")`;
  `active_id` honours `OPTIONS_PROVIDER`; `main()` still starts exactly one `LiveDataService`.

### 13.2 UI tests (new files)

`tests/test_chain_table.py`
- rows/columns/keys; `None` → `"—"`; IV `41.7` renders `"41.7%"`; ITM badge; empty side text;
  no colouring by sign.

`tests/test_provider_selector.py`
- options order/text; unavailable option `disabled=True` and suffix; `value == active_id`;
  selecting fires the callback with the id.

`tests/test_chain_view.py` (`StubPage`, local `StubProviderService` per §13.3)
- mount auto-load: after `asyncio.run(state.chain_screen.load_current())`, expiry dropdown lists
  expirations nearest-first, value == `expirations[0]`, both tables present.
- provider switch: `on_provider_change("yahoo")` → service got `set_active_provider("yahoo")`,
  and after driving the scheduled coroutine the table shows the yahoo chain.
- error: `UNKNOWN_TICKER` → `chain-error` text == `USER_MESSAGES[code]`, no exception escapes.
- stale error → table shows stale chain + error text mentions cached.
- out-of-order: slow load A, fast load B → final `state.chain` is B's.
- expiry change → `get_chain` called with the new expiry, `list_expirations` not called again.
- `service is None` → `chain-notice`, selector disabled.
- `app.py`: `ROUTES[-1] == "/chain"`; rail index 4 renders `TITLE`; indices 0–3 unchanged.

### 13.3 Test-double contract (so UI tests never wait for the backend)

Backend ships `tests/provider_fakes.py`:
```python
class FakeProvider(OptionsDataProvider):
    provider_id = "fake"; display_name = "Fake"
    def __init__(self, expirations=(), chains=None, errors=None): ...
```

UI tests define a local `StubProviderService` with exactly the §11 public shape:
`active_id` property, `list_providers()`, `set_active_provider(id)`,
`async list_expirations(ticker, *, provider_id=None)`, `async get_chain(ticker, expiry, *, provider_id=None)`,
plus `calls: list[tuple]` recording `("exp", provider_id, ticker)` / `("chain", provider_id, ticker, expiry)`
and configurable per-call failures or delays. The UI coder must not import the real
`ChainService` in widget tests (it must not need IB config or yfinance).

### 13.4 No-network rule and baseline command

- Every test in §13.1/§13.2 is offline: no socket, no yfinance import, no IB gateway.
- Baseline and acceptance command:
  `.venv/bin/python -m pytest -q` → or `uv run --with pytest --with pytest-asyncio pytest -q`
  (the venv has no pytest; `uv run` is how the suite is run on this host).
  Pre-work result: **731 passed, 11 skipped in ~7 s**. After backend work: same existing tests pass
  plus the new ones.

---

## 14. Ordered implementation task list

Two tracks run in parallel and meet at the frozen contracts in §4–§7, §11, §12. Commit after each
step whose tests pass (root task requirement: "commit to git after each feature pass its tests").

### 14.1 Track B — backend (`t_4331411d`) — order matters

| Step | Files | What | Acceptance (all must hold) |
|---|---|---|---|
| **B0** | — | Record the baseline. | `uv run --with pytest --with pytest-asyncio pytest -q` → 731 passed, 11 skipped. |
| **B1** | `providers/__init__.py` (partial), `models.py`, `errors.py`, `symbology.format_osi`, `tests/test_providers_models.py` | Data model + error contract + OCC formatter. | New tests pass; `import otp_tracker.providers.models` pulls in neither `flet` nor `yfinance`; suite still 731+new; commit `providers: chain data model and error contract`. |
| **B2** | `providers/base.py`, `providers/registry.py`, `tests/test_provider_registry.py` | Interface ABC + registry. | §13.1 registry cases pass; commit `providers: OptionsDataProvider interface and registry`. |
| **B3** | `providers/config.py`, `tests/test_provider_config.py` | `ProviderConfig`, load/save, precedence. | §13.1 config cases pass; commit `providers: provider selection config and persistence`. |
| **B4** | `providers/service.py`, `providers/cache.py` (if not in B1), `tests/test_chain_service.py` | `ChainService` async façade. | §13.1 service cases pass (thread assertion, single-flight, override, wrapping); commit `providers: ChainService async facade`. |
| **B5** | `providers/ib_provider.py`, `tests/test_ib_provider.py` (+ any new IB fixtures under `tests/fixtures/ib/`) | `IbOptionsProvider` over the existing market layer, read-only. | §13.1 IB cases pass offline; `git diff -- market/` empty; commit `providers: IB options chain provider`. |
| **B6** | `providers/yahoo_provider.py` (provider + `YahooClient`/`YahooFinanceProvider`; `YFinanceClient` may be a stub raising `CODE_UNAVAILABLE`), `tests/fixtures/yahoo/*.json`, `tests/test_yahoo_provider.py` | Yahoo mapping, sentinel rules, cache, 429 ladder, stale. | §13.1 Yahoo cases pass with a fake client; commit `providers: Yahoo Finance chain provider (normalized mapping)`. |
| **B7** | `YFinanceClient` implementation; `requirements.txt`, `pyproject.toml` (`yfinance==1.9.0`), `.gitignore`, `scripts/verify_options_provider.py` | Real yfinance binding + dependency pin + live smoke script. | `import otp_tracker.providers` does not import yfinance; with the package installed the smoke script prints ≥1 expiration and non-empty AAPL chain and `PROVIDER_UNKNOWN_TICKER` for a bogus symbol; suite green; commit `providers: yfinance 1.9.0 client and dependency pin`. |
| **B8** | `providers/__init__.py` (final exports), `providers/README.md`, `main.py`, `tests/provider_fakes.py`, `tests/test_provider_wiring.py` | `build_default_registry`, `main.py` wiring, docs, fakes. | §13.1 wiring cases pass; `main()` test still green; `git diff -- app_state.py market/` empty; commit `providers: wire registry and ChainService into main`. |
| **B9** | — | Final verification. | Full suite green; `git diff --stat` shows only files in §3.2; handoff notes record the commit range and the smoke-script output. |

### 14.2 Track U — UI (`t_dbe777f3`) — can start immediately

| Step | Files | What | Acceptance |
|---|---|---|---|
| **U1** | `components/chain_table.py`, `tests/test_chain_table.py` | Calls/puts tables + formatting helpers (§12.6, §4.2). | Table renders records per §12.6; `None`→`—`; IV `41.7`→`"41.7%"`; keys set; no `format_cell` sign colours; commit `ui: options chain tables`. |
| **U2** | `components/provider_selector.py`, `tests/test_provider_selector.py` | Provider dropdown from `ProviderInfo` list (§12.4). | Options in order, unavailable disabled + suffix, selection callback, key `chain-provider-select`; commit `ui: provider selector`. |
| **U3** | `views/chain_view.py`, `tests/test_chain_view.py` | `ChainScreen` + `build_chain_view` (state machine §12.2, matrix §12.5). | Widget tests of §13.2 pass against the local `StubProviderService`; no traceback path; `state.chain_screen` exposed; commit `ui: options chain screen`. |
| **U4** | `app.py` | Append `/chain` route + rail destination + dispatch (§12.1). | `ROUTES[-1] == "/chain"`; index 4 renders `TITLE`; existing rail test still passes; commit `ui: add chain route`. |
| **U5** | `views/chain_view.py`, `components/chain_table.py` | Polish pass: spacing/typography, stalled-load dimming, responsive wrap, source line, empty states, ITM badge. | No key or contract changes; renders at 1100×700 without overflow (manual + `test_chain_view` assertions on `wrap`/`expand`); commit `ui: polish options chain screen`. |
| **U6** | — | Final verification. | Full suite green; manual run `IB_MODE=fixture .venv/bin/flet run --web -p 8550 src/main.py` shows the Chain route with both providers listed (IB disabled in fixture mode) and Yahoo loading a chain; commit if anything changed. |

### 14.3 Meeting point

- **U1/U2** need nothing from B. **U3** codes to the §11 `ChainService` shape and the §4/§6
  dataclasses; if `otp_tracker/providers` has not landed yet, guard the import
  (`try/except ModuleNotFoundError` → notice) exactly like `strategy_view._open_ib_status` does,
  and develop against the local `StubProviderService`. **Do not create** `src/otp_tracker/providers/**`
  from the UI track.
- **U4** is independent. **U5** last.
- The real integration check is backend B8 + UI U3/U4 together: `main()` attaches a real
  `ChainService`, the selector lists `"ib"` and `"yahoo"`, `on_provider_change` calls the real
  `set_active_provider`, and the chain loads through `asyncio.to_thread`.

---

## 15. Collision protocol and file ownership

| File / glob | Owner | Other track may |
|---|---|---|
| `src/otp_tracker/providers/**` | **B** | read/import (public names only) |
| `src/otp_tracker/market/**` | nobody (frozen) | read only |
| `src/otp_tracker/symbology.py` (add `format_osi`) | **B** | — |
| `src/main.py` (additive) | **B** | — |
| `requirements.txt`, `pyproject.toml`, `.gitignore`, `scripts/verify_options_provider.py` | **B** | — |
| `tests/test_providers_*.py`, `tests/test_provider_*.py`, `tests/test_chain_service.py`, `tests/test_ib_provider.py`, `tests/test_yahoo_provider.py`, `tests/test_provider_wiring.py`, `tests/provider_fakes.py`, `tests/fixtures/yahoo/**` | **B** | read/import `provider_fakes` |
| `src/otp_tracker/views/chain_view.py`, `components/chain_table.py`, `components/provider_selector.py` | **U** | — |
| `src/otp_tracker/app.py` | **U** | — |
| `tests/test_chain_table.py`, `tests/test_provider_selector.py`, `tests/test_chain_view.py` | **U** | — |
| `docs/options_provider_design.md` | this card | read only |

Rules: touch only your own files; integration happens through §4–§7, §11, §12, never by editing
the other track's file. If a frozen signature must change, comment on `t_92a21702` before editing.
`src/otp_tracker/app_state.py` is owned by **neither** track — do not edit it.

---

## 16. Acceptance mapping

| Requirement (task body) | Where satisfied | Verified by |
|---|---|---|
| Abstract `OptionsDataProvider` with `list_expirations` / `get_chain` | §5 | `tests/test_provider_registry.py`, both providers' tests |
| Normalized data model for contracts and chains | §4 | `tests/test_providers_models.py` |
| Registry/factory keyed by stable id + enumeration for UI | §7 | `tests/test_provider_registry.py`, `tests/test_provider_selector.py` |
| Existing provider wrapped with no behaviour change | §8, §8.6 | existing 731 tests + `git diff` proof (§8.6) |
| Single provider-agnostic error type for network / unknown ticker / no expirations / empty chain | §6 | `tests/test_providers_models.py`, `tests/test_ib_provider.py`, `tests/test_yahoo_provider.py` |
| Where the selection is stored/configured + how UI reads/sets it | §10, §11, §12.4 | `tests/test_provider_config.py`, `tests/test_chain_service.py`, `tests/test_chain_view.py` |
| Ordered implementation task list with acceptance criteria | §14 | — |
| Two coders can work in parallel without conflicting assumptions | §3.2, §13.3, §15 | file ownership + frozen keys/signatures |
| Yahoo Finance selectable alongside the existing provider | §9, §12.4 | B7 smoke script + U6 manual run |

---

## 17. Deferred / explicitly out of scope

| Item | Note |
|---|---|
| On-disk Yahoo chain cache (`data/yahoo_chain_cache.json`) | brief §5.3 recommends it; v1 ships memory TTL only. `.gitignore` entry is still added so enabling it later is a one-line change. |
| IB chain data in `IB_MODE=fixture` | fixture mode reports `available=False` with a reason. An offline IB demo chain would need a recorded chain fixture; not required for acceptance. |
| `volume` for IB chain rows | `MarketState` has no volume (field `87` is not decoded). IB records carry `volume=None`; adding it is a `market/decode.py` + `models.py` + `store.py` change, deliberately not in this work. |
| Greeks in `OptionQuoteRecord` | Yahoo provides none; the chain table does not show them. Add later as optional fields. |
| `get_quote(osi)` on the provider interface | would let the per-leg refresh loop use the interface; not in v1 (§1.2). |
| "Add leg from chain" | read-only chain screen in v1. |
| Auto-switching providers on failure | rejected by design (§10.3). |
| IB provider's own HTTP client | does not exist; it reuses `adapter.resolver.transport`. |

---

## 18. Quick reference

### 18.1 Public import surface — `from otp_tracker.providers import …` (frozen)

`OptionQuoteRecord`, `OptionsChain`, `ProviderInfo`, `OptionsDataProvider`, `ProviderSpec`,
`ProviderRegistry`, `build_default_registry`, `ChainService`, `ProviderConfig`,
`load_provider_config`, `save_active_provider`, `OptionsProviderError`, `USER_MESSAGES`,
`CODE_INVALID_TICKER`, `CODE_UNKNOWN_TICKER`, `CODE_NO_OPTIONS`, `CODE_UNKNOWN_EXPIRY`,
`CODE_EMPTY_CHAIN`, `CODE_RATE_LIMITED`, `CODE_NETWORK`, `CODE_NOT_AUTHENTICATED`,
`CODE_FORBIDDEN`, `CODE_PROTOCOL`, `CODE_UNAVAILABLE`, `CODE_UNSUPPORTED`,
`CODE_UNKNOWN_PROVIDER`, `RECORD_FLAGS`, `CHAIN_FLAGS`, `normalize_ticker`, `coerce_expiry`,
`IbOptionsProvider`, `YahooFinanceProvider`.

`import otp_tracker.providers` must not import `flet`, `yfinance` or `pandas`.

### 18.2 Provider ids and display names

| id | display_name | source |
|---|---|---|
| `ib` | `Interactive Brokers` | `market/ib_adapter.py` + `market/contracts.py` + `market/decode.py` |
| `yahoo` | `Yahoo Finance` | `yfinance==1.9.0` |

### 18.3 Environment / files

| Name | Default | Meaning |
|---|---|---|
| `OPTIONS_PROVIDER` | unset | active provider id; wins over the file |
| `data/options_provider.json` | absent | persisted selection + provider tuning; gitignored |
| `data/yahoo_chain_cache.json` | absent | reserved for the deferred disk cache; gitignored |
| `IB_MODE` (existing) | `cpgw` | `cpgw` makes `"ib"` available; `fixture`/`off` make it unavailable |

### 18.4 Chain-screen widget keys (frozen)

`chain-provider-select`, `chain-ticker-field`, `chain-load-button`, `chain-expiry-select`,
`chain-refresh-button`, `chain-error`, `chain-loading`, `chain-source-line`, `chain-notice`,
`calls-panel`, `puts-panel`, `calls-table`, `puts-table`.
