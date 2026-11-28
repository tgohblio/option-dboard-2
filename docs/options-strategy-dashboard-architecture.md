# Options Strategy Dashboard — Architecture & Data Contracts

**Status:** Implementation-ready specification (v1.0)
**Task:** `t_07c378a9` (sw-architect) · **Project:** `option-dboard-2`
**Target app:** existing Flet 1.0.5 OTP-tracker desktop/web app in `/home/xavier/projects/option-dboard-2`
**Consumers:** `t_db6d3ee4` (contract table UI), `t_d4dbbb51` (grouping + P/L), `t_7c1db41c` (IB Web API integration), root `t_90b336e1` (manager)
**Upstream research:** `docs/ib-web-api-brief.md` (verbatim copy of `t_0a0d1a53`, kept in this repo for offline reference)

---

## 0. Document control

### 0.1 Authority order

When two sources disagree, the higher row wins.

| # | Source | Scope |
|---|---|---|
| 1 | Human comments on the Kanban cards | Flet for the GUI; IBKR **REST** Web API for market data; the real project folder is `home/xavier/projects/option-dboard-2` |
| 2 | This document | Module boundaries, data contracts, grouping rules, P/L rules, UI contracts, implementation plan |
| 3 | Existing code + `docs/spec.md` (Flet OTP port) | Model/persistence/UI conventions that must not regress |
| 4 | `docs/ib-web-api-brief.md` | IBKR endpoints, auth, field IDs, limits |

### 0.2 Corrections to upstream assumptions (read before coding)

1. **Workspace path is stale.** The card workspace says `/home/xavier/projects/options-dboard`, which is the superseded Node v1 app. The live project is `/home/xavier/projects/option-dboard-2` (git remote `tgohblio/option-dboard-2`, 412 passing tests). **All code lands in `option-dboard-2`.** A copy of this spec sits in the workspace `docs/` only so parallel workers can find it.
2. **“REST API for the web API calls” means:** the Python app calls Interactive Brokers’ documented **HTTPS/JSON Web API** (`/v1/api/...`). Do not add `ibapi`, TWS socket, or `ib_insync`. The adapter is a REST client over `urllib.request` (stdlib, no new runtime dependency).
3. **No separate browser proxy is needed.** The parent brief assumed a browser front end that cannot reach IBKR (self-signed TLS, no CORS). In Flet, event handlers and all Python code run **in the Python process** (desktop) or in the **Flet session server** (web mode); the Flutter client only exchanges control-tree messages over the Flet WebSocket. Therefore the adapter may talk to the Client Portal Gateway directly and credentials never reach the UI process. The IBKR same-machine and TLS constraints still apply *inside the Python process* (§9).
4. **Do not invent a parallel P/L/position model.** Extend the existing `Leg` / `VisibleQuote` / `Portfolio` / `Block` model and `calculations.py`. The new normalized `OptionLeg` is a **read-only projection** (§4.1), not a second persisted entity.
5. **Existing behaviour is frozen.** The 26-column Open Trades grid, workbook import/export, roll ledgers, 412 tests and the Excel-parity numbers must keep working. The new feature is additive: one new view, one new component family, one market package, store v2, and a handful of additive `AppState` methods.

### 0.3 Open question resolution (no follow-ups required)

| Question | Decision |
|---|---|
| Separate local REST service for the UI? | **No.** Flet handlers are server-side. The `MarketDataPort` boundary (§3.2) is the seam; a local REST façade can be added later without touching UI/domain. |
| Persist checkbox selection? | **No** — ephemeral UI state; groups are persisted. |
| Where do option rows come from? | Existing store (workbook import, manual legs) **and** optional “Sync from IB positions” (Phase 4). |
| One leg in several groups? | **No** — at most one group; grouped rows get a disabled checkbox and a group badge. |
| Live vs workbook P/L convention | Group P/L is **contract dollars**; it is provably identical to the workbook’s per-share × signed-shares columns because `qty` is signed shares (100 per contract). See §5.2. |
| Covered call without stock data | Allowed, flagged `UNCOVERED_CALL`; stock leg fields live on the group, with mark from the underlying quote when available. |
| Flet route for settings | No new rail entry; IB status/config dialog opened from the Strategies toolbar and the connection banner. |
| Store version | Bump to **2** (adds `strategy_groups` and per-leg `market`), with in-memory v1 upgrade and no boot-time rewrite. |

---

## 1. Scope, goals, non-goals

### 1.1 Goal

Add a **Strategy Builder** screen to the existing Flet app that:

1. lists option contracts (one row per existing `Leg`) in a table;
2. lets the user tick legs with a checkbox;
3. groups ticked legs into **cash-secured put**, **covered call**, **diagonal**, or **custom** strategies;
4. shows every group with its member legs and a **summed profit/loss**;
5. keeps marks/P-L fresh from the **IBKR Web API** on a configurable cadence, degrading visibly when data is delayed, frozen, unsubscribed, missing or unreachable.

### 1.2 Acceptance-criteria mapping (task body → this spec)

| Requirement | Where satisfied | Verification |
|---|---|---|
| Concrete module/file responsibilities | §3, §13 | File-ownership table; each card lists touched files |
| Data contracts | §4 | Frozen dataclasses + JSON schema + wire mapping |
| Grouping rules | §6 | Template validators with error/warning codes |
| Calculation rules | §5 | Formulas, worked examples, workbook parity table |
| P/L formula for long and short legs | §5.2–5.3 | Exact formula + 6 golden rows |
| UI / grouping&P-L / API implementation plan | §13 | 3 workstreams, ordered steps, gates, card mapping |
| Data fields, state ownership | §4, §3.3 | Field tables + ownership matrix |
| Loading/error/empty states | §10.6, §11 | State matrix |
| Configuration & credential handling | §9 | Env table, precedence, TLS, secrets, login |
| Test seams | §3.2, §12 | Ports/adapters, fixture adapter, no-network rule |

### 1.3 Non-goals (v1)

- Order entry, trading, account management, or any `/iserver/orders` call.
- WebSocket streaming (`wss://.../ws`, topic `smd`) — Phase 2; snapshot polling only.
- OAuth 2.0 implementation — the `TokenProvider` seam is specified (§9.7) but CPGW is the supported path.
- Greeks-based risk analytics beyond displaying delta/theta totals.
- Rolling/assignment modelling beyond the existing `RollLedger`.
- Multi-account or multi-user operation; the broker session is single-user.

---

## 2. Architecture

### 2.1 Process and layer diagram

```
┌──────────────────────────── Flutter client (desktop window / browser tab) ───────────────────────────┐
│  Renders the control tree only. Holds no credentials, no IB data, no business logic.                 │
└───────────────────────────────────────▲──────────────────────────────────────────────────────────────┘
                                        │  Flet protocol (WebSocket / embedded)
┌───────────────────────────────────────┴──────────────────────────── Python process ──────────────────┐
│  views/          positions, strategies (NEW), summary, ledger      ── Flet widgets only            │
│  components/     contract_table (NEW), group_panel (NEW), dialogs     │                             │
│  app_state.py    Portfolio · selection · groups · market status · autosave                          │
│  legs.py (NEW)   Leg → OptionLeg projection (pure)                                                  │
│  strategies.py   templates + group validation (pure)                                                │
│  pnl.py (NEW)    valuation resolution + group P/L (pure)                                            │
│  calculations.py existing Excel-parity formulas (pure, untouched semantics)                         │
│  market/ (NEW)   ── config · errors · transport · decode · contracts · ib_adapter · fixtures        │
│                    service.py: async refresh loop, rate limiting, staleness, callbacks              │
│  store.py        JSON v2 (legs + market cache + strategy_groups), atomic writes                     │
└───────────────────────────────────────┬──────────────────────────────────────────────────────────────┘
                                        │ HTTPS/JSON (server-side only)
                                        ▼
                        IBKR Client Portal Gateway  https://localhost:5000/v1/api
                        (self-signed TLS → trusted via IB_CA_CERT_PATH, §9.4)
```

### 2.2 Layer rules (enforced by review)

| Rule | Rationale |
|---|---|
| `models.py`, `legs.py`, `strategies.py`, `pnl.py`, `calculations.py` **must not import `flet`**. | Domain is unit-testable headless and reusable by a future REST façade. |
| `market/**` **must not import `flet`** or `app_state`. It talks to a small sink protocol (§3.2). | The refresh service must run in tests without a UI. |
| Only `views/**`, `components/**`, `app.py`, `main.py` import `flet`. | Keeps the framework at the edge. |
| `views` read state through `AppState`; they never own domain data or mutate `Leg`/`Group` fields directly. | Single source of truth, no duplicate selection copies. |
| `market.transport` is the only module that opens sockets. | One rate limiter, one TLS policy, one place to mock. |
| Nothing outside `market.decode` parses raw IBKR strings/field IDs. | Wire format changes stay contained. |
| No `page.update()` inside the refresh task; it calls the sink, the sink updates and flushes once. | Flet auto-updates after handlers; background loops must batch. |

### 2.3 Threading and update model

- Flet 1.0.5 runs one asyncio loop; a synchronous blocking handler freezes the UI (`docs/flet_brief.md` §3, verified).
- The refresh service is an **asyncio task** started from `main.py` with `page.run_task(service.run)`.
- Blocking HTTP runs in **worker threads**: `await asyncio.to_thread(self._adapter.snapshots, conids, fields)`. The stdlib `urllib.request` client is thread-safe when one adapter instance is used with a lock around the token bucket.
- Market updates are applied in the **event loop thread** (the sink callback), then a single `page.update()`.
- UI collections are only **rebound on structural change** (add/delete/import/group membership). Per-tick value changes mutate the bound `ft.Text` controls in place (§10.5). This avoids scroll-position jumps and the documented Flet list-mutation pitfall.
- Shutdown: `page.on_disconnect` and the existing `window.prevent_close` handler call `service.stop()` (cancel task, close nothing else) before `state.save_now()`.

---

## 3. Components, files and boundaries

### 3.1 New/modified files (complete inventory)

| Path | Status | Responsibility | Owner card |
|---|---|---|---|
| `src/otp_tracker/legs.py` | **new** | `OptionLeg` frozen projection, `leg_id_for`, `project_leg`, `project_portfolio`, id index; quote-state constants | `t_db6d3ee4` |
| `src/otp_tracker/models.py` | modified | add `MarketState`, `StockLeg`, `StrategyGroup` data classes + `Leg.market` (default factory). Pure data addition; no behaviour changes to existing classes | `t_db6d3ee4` |
| `src/otp_tracker/strategies.py` | **new** | Template registry (csp, covered_call, diagonal, custom), `validate`, `default_name`, issue codes | `t_d4dbbb51` |
| `src/otp_tracker/groups_state.py` | **new** | `GroupsMixin` for `AppState`: create/update/delete/rename group, duplicate+ownership checks, prune-on-leg-removal. Imports `models`/`strategies` only | `t_d4dbbb51` |
| `src/otp_tracker/pnl.py` | **new** | Valuation resolution (live→cached→intrinsic→entry), `LegPnl`, `GroupPnl`, `PortfolioPnl`, group risk metrics | `t_d4dbbb51` |
| `src/otp_tracker/store.py` | modified | `STORE_VERSION=2`, serialize/deserialize `market` + `strategy_groups`, v1→v2 in-memory upgrade, atomic v2 writes | `t_d4dbbb51` |
| `src/otp_tracker/app_state.py` | modified | `selection: set[str]`, `groups`, selection methods, `apply_market_update`, `refresh_groups`, prune-on-mutation | `t_db6d3ee4` |
| `src/otp_tracker/components/contract_table.py` | **new** | `ContractTableView` (DataTable2 + per-leg checkbox + bound cells + in-place market updates) | `t_db6d3ee4` |
| `src/otp_tracker/components/group_panel.py` | **new** | Group builder, template/stock form, group cards with totals, edit/delete | `t_d4dbbb51` |
| `src/otp_tracker/components/group_dialog.py` | **new** | Create/edit group dialog (name, realised P/L, stock coverage) | `t_d4dbbb51` |
| `src/otp_tracker/views/strategy_view.py` | **new** | `/strategies` screen: selection strip + table + group panel + toolbar | `t_db6d3ee4` |
| `src/otp_tracker/components/ib_status_dialog.py` | **new** | Read-only IB status/config dialog, login link, test/refresh actions | `t_7c1db41c` |
| `src/otp_tracker/market/__init__.py` | **new** | exports `LiveDataService`, `IbConfig`, `load_config`, adapters | `t_7c1db41c` |
| `src/otp_tracker/market/port.py` | **new** | `MarketDataPort`, `QuoteTarget`, `RawQuote`, `ContractRef`, `AuthStatus`, `MarketSink`, `ConnectionState` | `t_7c1db41c` |
| `src/otp_tracker/market/config.py` | **new** | `IbConfig`, `load_config`, `.env` parser, validation | `t_7c1db41c` |
| `src/otp_tracker/market/errors.py` | **new** | `IbError` taxonomy + mapping from transport failures | `t_7c1db41c` |
| `src/otp_tracker/market/transport.py` | **new** | `HttpTransport`: urllib request, TLS context, bearer header, token bucket (9 req/s), 429 cooldown, retries, JSON decode | `t_7c1db41c` |
| `src/otp_tracker/market/decode.py` | **new** | field-ID → typed values, mark fallback, `6509` quality class, `_updated` → datetime, visible-quote derivation | `t_7c1db41c` |
| `src/otp_tracker/market/contracts.py` | **new** | `ContractResolver` (OSI→conid chain), persistent JSON cache, underlying ticker→conid | `t_7c1db41c` |
| `src/otp_tracker/market/ib_adapter.py` | **new** | `IbRestAdapter(MarketDataPort)` over `HttpTransport` + resolver | `t_7c1db41c` |
| `src/otp_tracker/market/fixtures.py` | **new** | `FixtureAdapter(MarketDataPort)` reading `tests/fixtures/ib/*.json`; deterministic, no network | `t_7c1db41c` |
| `src/otp_tracker/market/service.py` | **new** | `LiveDataService`: loop, cadence/jitter, auth/tickle, snapshot batching/pre-flight, resolution budget, staleness, callbacks | `t_7c1db41c` |
| `src/otp_tracker/app.py` | modified | add `/strategies` route + rail destination; `_ROUTE_TO_INDEX` map | `t_db6d3ee4` |
| `src/main.py` | modified | load config, build adapter/service, `page.run_task(service.run)`, stop on disconnect/close | `t_7c1db41c` |
| `.gitignore` | modified | add `.env`, `data/ib_config.json`, `data/ib_contract_cache.json`, `tests/.cache/` | `t_7c1db41c` |
| `tests/test_legs.py` | **new** | projection + id/invariant tests | `t_db6d3ee4` |
| `tests/test_contract_table.py` | **new** | rows, checkbox keys, disabled grouped rows, empty/loading | `t_db6d3ee4` |
| `tests/test_strategies.py` | **new** | template validators, issue codes, default names | `t_d4dbbb51` |
| `tests/test_pnl.py` | **new** | formulas, parity, fallbacks, completeness, risk | `t_d4dbbb51` |
| `tests/test_store_v2.py` | **new** | v2 round-trip, v1 migration, dangling-group pruning | `t_d4dbbb51` |
| `tests/test_group_panel.py` | **new** | create/move/delete flows, totals update, duplicate name | `t_d4dbbb51` |
| `tests/test_market_config.py` | **new** | env precedence, validation, TLS guard | `t_7c1db41c` |
| `tests/test_transport.py` | **new** | token bucket, 429/401/5xx mapping, CA/TLS options, JSON errors | `t_7c1db41c` |
| `tests/test_decode.py` | **new** | field parsing (C prefix, commas, K/M, missing), quality, mark fallback | `t_7c1db41c` |
| `tests/test_ib_adapter.py` | **new** | fake transport: auth, accounts, resolve chain, snapshot pre-flight, chunking | `t_7c1db41c` |
| `tests/test_live_service.py` | **new** | cadence with fake clock, no-overlap, stale flags, auth gate, sink payload | `t_7c1db41c` |
| `tests/fixtures/ib/*.json` | **new** | recorded-shape fixtures (status, accounts, search/strikes/info, snapshot pre-flight/data, 429/401 bodies, positions) | `t_7c1db41c` |

> **Collision protocol (parallel cards):** touch only the files owned by your card. Shared files are owned by exactly one card as shown. Integration is by the signatures in §3.4, not by editing another owner’s file. If a signature must change, comment on the owning card first.

### 3.2 Ports and adapters (the test seams)

```python
# market/port.py  — no flet, no app_state imports
class MarketSink(Protocol):
    def quote_targets(self) -> Sequence[QuoteTarget]: ...          # called from the loop thread
    def on_market_update(self, updates: Mapping[str, MarketState]) -> None: ...  # leg_id -> state
    def on_market_status(self, status: ConnectionStatus) -> None: ...

class MarketDataPort(Protocol):
    def auth_status(self) -> AuthStatus: ...
    def init_brokerage_session(self) -> AuthStatus: ...
    def keepalive(self) -> None: ...
    def accounts(self) -> list[str]: ...
    def resolve_option(self, osi: str) -> ContractRef: ...
    def resolve_underlying(self, ticker: str) -> ContractRef: ...
    def snapshots(self, conids: Sequence[int], fields: Sequence[str]) -> Mapping[int, RawQuote]: ...
    def positions(self, account_id: str) -> list[RawPosition]: ...
```

- `QuoteTarget(leg_id: str, osi: str, conid: int | None, kind: Literal["option", "stock"])`.
- `MarketDataPort` methods are **synchronous and blocking**; `LiveDataService` wraps them in `asyncio.to_thread`.
- Implementations: `IbRestAdapter` (real), `FixtureAdapter` (tests/demo), `NullAdapter` (mode `off`, returns empty snapshots, status `DISABLED`).
- Tests construct `LiveDataService` with `FixtureAdapter` or a `FakeAdapter` whose `snapshots()` returns canned `RawQuote`s; the service never imports the network.

### 3.3 State ownership matrix

| State | Owner | Lifetime | Persisted? | Readers |
|---|---|---|---|---|
| `Portfolio` (blocks, legs, visible quotes) | `AppState.portfolio` | app | yes (store v2) | all views, `legs.py`, `pnl.py` |
| `MonthlyLedger` | `AppState.ledger` | app | yes | ledger view |
| `StrategyGroup[]` | `AppState.groups` | app | yes (`strategy_groups`) | group panel, `pnl.py` |
| `selection: set[leg_id]` | `AppState.selection` | app | **no** | strategy view, group panel |
| `group_edit_id` | `AppState.group_edit_id` | dialog | no | group dialog |
| `leg.market` (`MarketState`) | `AppState` via the sink | per leg | yes (cache; labelled `CACHED` on boot) | table, `legs.py` |
| Snapshot dict `conid -> RawQuote` (in-flight) | `LiveDataService` | one tick | no | service only |
| Conid cache | `ContractResolver` | app + disk | yes (`data/ib_contract_cache.json`) | resolver |
| `ConnectionStatus` | `LiveDataService` (mirrored into `AppState.market_status` by the sink) | app | no | banner, dialog, toolbar |
| Refresh interval / quote mode | `IbConfig` (immutable) + `LiveDataService` (runtime override) | app | no | dialog |
| `IbConfig` (URLs, account, TLS, token) | `main.py` (loaded once) | app | **no** (env/`.env`/config file) | adapter, service, dialog (redacted) |
| Flet control refs (`grid`, `bindings`, `status_text`, totals) | `AppState` / view | view | no | view |

Rule: a view may cache **control references**, never domain values. Every displayed number is recomputed from `AppState` on render.

### 3.4 Integration signatures (frozen; implement exactly)

```python
# legs.py
QUOTE_STATES = ("LIVE", "DELAYED", "FROZEN", "CACHED", "INTRINSIC", "ENTRY", "UNRESOLVED")

@dataclass(frozen=True)
class Greeks:
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None

@dataclass(frozen=True)
class OptionLeg:
    leg_id: str
    sheet_row: int
    osi: str
    display_symbol: str
    root: str
    expiry: date
    right: Literal["CALL", "PUT"]
    strike: float
    side: Literal["LONG", "SHORT"]
    quantity: float                 # CONTRACTS (may be fractional) = abs(qty)/multiplier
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
    valuation: str                  # one of QUOTE_STATES
    as_of: datetime | None
    flags: tuple[str, ...]
    @property
    def signed_contracts(self) -> float: ...   # quantity * (+1 LONG / -1 SHORT)
    @property
    def signed_shares(self) -> float: ...      # signed_contracts * multiplier; equals leg.qty

def leg_id_for(leg: Leg) -> str: ...                        # f"row:{leg.sheet_row}"
def project_leg(leg: Leg, default_multiplier: int = 100) -> OptionLeg: ...
def project_portfolio(portfolio: Portfolio, default_multiplier: int = 100) -> list[OptionLeg]: ...
def index_by_id(legs: Iterable[OptionLeg]) -> dict[str, OptionLeg]: ...

# strategies.py
@dataclass(frozen=True)
class StrategyTemplate:
    id: str; name: str; description: str
    min_legs: int; max_legs: int | None; requires_stock: bool

@dataclass(frozen=True)
class ValidationIssue:
    code: str; message: str; leg_ids: tuple[str, ...] = ()

@dataclass(frozen=True)
class ValidationResult:
    ok: bool
    errors: tuple[ValidationIssue, ...]
    warnings: tuple[ValidationIssue, ...]

def list_templates() -> tuple[StrategyTemplate, ...]: ...
def get_template(template_id: str) -> StrategyTemplate: ...   # KeyError if unknown
def validate(template_id: str, legs: Sequence[OptionLeg],
             stock: StockLeg | None = None) -> ValidationResult: ...
def default_name(template_id: str, legs: Sequence[OptionLeg]) -> str: ...

# pnl.py
@dataclass(frozen=True)
class LegPnl:
    leg_id: str; osi: str; side: str
    quantity: float; multiplier: int
    entry_price: float | None; current_value: float | None
    valuation: str
    pnl_per_share: float | None; pnl_dollars: float | None
    entry_value: float | None; mark_value: float | None
    complete: bool; as_of: datetime | None; flags: tuple[str, ...]

@dataclass(frozen=True)
class GroupRisk:
    collateral: float | None = None
    max_profit: float | None = None
    max_loss: float | None = None
    break_even: float | None = None

@dataclass(frozen=True)
class GroupPnl:
    group_id: str; name: str; template_id: str
    leg_count: int; complete_leg_count: int
    entry_value: float | None; mark_value: float | None
    open_pl: float | None; stock_pl: float | None; realized_pl: float
    total_pl: float | None
    by_side: dict[str, float]       # {"LONG": x, "SHORT": y}
    basis: str                      # "LIVE" | "MIXED" | "INDICATIVE"
    risk: GroupRisk
    warnings: tuple[str, ...]
    as_of: datetime | None

def resolve_value(leg: OptionLeg, allow_intrinsic: bool = True) -> tuple[float | None, str]: ...
def leg_pnl(leg: OptionLeg, allow_intrinsic: bool = True) -> LegPnl: ...
def group_pnl(group: StrategyGroup, legs: Mapping[str, OptionLeg]) -> GroupPnl: ...
def portfolio_pnl(groups: Sequence[StrategyGroup],
                  legs: Mapping[str, OptionLeg]) -> tuple[GroupPnl, ...]: ...

# market/service.py
class LiveDataService:
    def __init__(self, sink: MarketSink, adapter: MarketDataPort, config: IbConfig,
                 *, clock: Callable[[], float] = time.monotonic,
                 sleep: Callable[[float], Awaitable[None]] = asyncio.sleep) -> None: ...
    def start(self, page: Any) -> None: ...          # schedules page.run_task(self.run)
    async def run(self) -> None: ...
    async def stop(self) -> None: ...
    async def refresh_once(self) -> "RefreshResult": ...
    @property
    def status(self) -> "ConnectionStatus": ...
    def set_refresh_seconds(self, seconds: float) -> None: ...
```

`StockLeg` (persisted on a group):

```python
@dataclass
class StockLeg:
    symbol: str            # underlying ticker, e.g. "AMD"
    shares: float          # signed; >0 long stock, <0 short stock
    entry_price: float     # cost basis per share
    mark: float | None = None
    conid: int | None = None
```

`MarketState` and `StrategyGroup` (both live in `models.py`; field names are the store contract):

```python
@dataclass
class MarketState:
    conid: int | None = None
    multiplier: int = 100
    mark: float | None = None
    bid: float | None = None
    ask: float | None = None
    last: float | None = None
    bid_size: float | None = None
    ask_size: float | None = None
    underlying_price: float | None = None
    underlying_conid: int | None = None
    iv: float | None = None
    delta: float | None = None
    gamma: float | None = None
    theta: float | None = None
    vega: float | None = None
    open_interest: float | None = None
    quality: str | None = None          # raw field 6509
    state: str = "ENTRY"                # QUOTE_STATES from legs.py
    as_of: str | None = None            # ISO-8601 UTC
    received_at: str | None = None      # ISO-8601 UTC
    source: str = "cache"               # ib | fixture | cache | manual
    error: str | None = None

@dataclass
class StrategyGroup:
    id: str
    name: str
    template_id: str
    leg_ids: list[str] = field(default_factory=list)
    stock_leg: StockLeg | None = None
    realized_pl: float = 0.0
    notes: str = ""
    created_at: str | None = None
    updated_at: str | None = None
```

`AppState` group CRUD lives in `GroupsMixin` (B-owned; A adds `class AppState(GroupsMixin)`):

```python
# groups_state.py — mixin, no flet import
class GroupsMixin:
    groups: list[StrategyGroup]              # provided by AppState
    selection: set[str]                      # provided by AppState
    def group_for_leg(self, leg_id: str) -> StrategyGroup | None: ...
    def create_group(self, template_id: str, name: str, leg_ids: Sequence[str],
                     stock: StockLeg | None = None,
                     realized_pl: float = 0.0) -> StrategyGroup: ...   # raises GroupError(code, message)
    def update_group(self, group_id: str, *, name: str | None = None,
                     leg_ids: Sequence[str] | None = None,
                     stock: StockLeg | None = None,
                     realized_pl: float | None = None) -> StrategyGroup: ...
    def delete_group(self, group_id: str) -> None: ...
    def rename_group(self, group_id: str, name: str) -> StrategyGroup: ...
    def prune_groups(self, valid_leg_ids: Iterable[str]) -> list[str]: ...   # returns pruned group ids
```

---

## 4. Data contracts

### 4.1 Normalized `OptionLeg` (projection, never persisted)

Derived from one persisted `Leg` plus its `market` cache. It is the **only** shape the table, selection, grouping and P/L code consume.

| Field | Type | Derivation | Notes |
|---|---|---|---|
| `leg_id` | `str` | `f"row:{leg.sheet_row}"` | Stable identity for selection/groups. `sheet_row` is never renumbered within a portfolio; a workbook import replaces the portfolio and clears groups. |
| `sheet_row` | `int` | `Leg.sheet_row` | Workbook row, used for dialog navigation and tooltips. |
| `osi` | `str` | `symbology.parse(leg.symbol).osi` | Compact OCC (`AMD220715C00085000`). Blank/invalid symbol → `""`, `valuation="UNRESOLVED"`, flag `INVALID_SYMBOL`. |
| `display_symbol` | `str` | `leg.symbol` verbatim (OPRA, e.g. `.AMD220715C85`) | Excel parity. |
| `root` | `str` | parsed root | Ticker. |
| `expiry` | `date` | parsed expiry | Date-only, UTC. |
| `right` | `CALL`/`PUT` | parsed right | |
| `strike` | `float` | parsed strike (dollars) | |
| `side` | `LONG`/`SHORT` | `leg.qty >= 0` → LONG else SHORT | Zero qty → `LONG`, flag `ZERO_QTY`. |
| `quantity` | `float` | `abs(leg.qty) / multiplier` | **Contracts**, not shares. Fractional allowed; flag `NON_STANDARD_SIZE` when not integral. |
| `multiplier` | `int` | `leg.market.multiplier or 100` | From IB contract info; never hard-coded in P/L. |
| `entry_price` | `float \| None` | `leg.entry_price` | `None` = blank premium (block-1 edge case) → **incomplete**, excluded from dollar totals. |
| `mark` | `float \| None` | `leg.market.mark` when not `None`, else `leg.visible.mark_price` when `> 0`, else `None` | Per share. Freshness is carried by `valuation`, not by nulling the value. |
| `bid`/`ask`/`last` | `float \| None` | `leg.market.*` | Display-only. |
| `underlying` | `str \| None` | `root` | |
| `underlying_price` | `float \| None` | `leg.market.underlying_price or leg.visible.underlying_price or None` | `0.0` means unknown → `None` (existing model uses 0 for missing). |
| `conid` | `int \| None` | `leg.market.conid` | `None` until resolved. |
| `underlying_conid` | `int \| None` | `leg.market.underlying_conid` | |
| `greeks` | `Greeks \| None` | market fields 7308–7311 | `None` when all four are missing. |
| `iv` | `float \| None` | field 7633 / 100 as needed | Displayed as percent. |
| `open_interest` | `float \| None` | field 7638 | |
| `valuation` | `str` | precedence §5.4 | Drives the row badge and group basis. |
| `as_of` | `datetime \| None` | `market.as_of` or quote snapshot time | UTC. |
| `flags` | `tuple[str, ...]` | derived | `STALE`, `NO_SUBSCRIPTION`, `UNRESOLVED`, `INVALID_SYMBOL`, `ENTRY_MISSING`, `ZERO_QTY`, `NON_STANDARD_SIZE`, `DELAYED`, `FROZEN`. |

**Invariants** (asserted in `tests/test_legs.py`):

1. `quantity * multiplier == abs(leg.qty)` (±1e-9).
2. `signed_shares == leg.qty`.
3. `leg_id` unique across the portfolio.
4. `entry_price is None` ⇒ `complete == False` in every `LegPnl`.
5. Projection is pure: calling it twice yields equal values and never mutates `Leg`.

### 4.2 `MarketState` (persisted per leg, cache + provenance)

```json
{
  "conid": 730679583,
  "multiplier": 100,
  "mark": 0.51, "bid": 0.48, "ask": 0.54, "last": 0.50,
  "bid_size": 320.0, "ask_size": 410.0,
  "underlying_price": 84.12, "underlying_conid": 4391,
  "iv": 41.7, "delta": 0.22, "gamma": 0.01, "theta": -0.03, "vega": 0.04,
  "open_interest": 1234.0,
  "quality": "RpB",
  "state": "LIVE",
  "as_of": "2026-11-28T05:12:31.412000+00:00",
  "received_at": "2026-11-28T05:12:31.980000+00:00",
  "source": "ib",
  "error": null
}
```

- `state` ∈ §4.1 `QUOTE_STATES`; on boot any persisted `LIVE`/`DELAYED` value is relabelled `CACHED` and flagged `STALE` until the first successful refresh.
- `source` ∈ `ib`, `fixture`, `cache`, `manual`.
- `error` is a sanitized code/message, never a token or URL with credentials.

### 4.3 `PnlBreakdown` (per leg) and `GroupPnl`

```json
// LegPnl
{"leg_id":"row:7","osi":"AMD220715C00085000","side":"SHORT","quantity":1.0,"multiplier":100,
 "entry_price":1.02,"current_value":0.51,"valuation":"LIVE",
 "pnl_per_share":0.51,"pnl_dollars":51.0,"entry_value":102.0,"mark_value":51.0,
 "complete":true,"as_of":"2026-11-28T05:12:31Z","flags":[]}

// GroupPnl
{"group_id":"g-1","name":"AMD Diagonal","template_id":"diagonal","leg_count":2,"complete_leg_count":2,
 "entry_value":3049.0,"mark_value":297.0,"open_pl":-2650.0,"stock_pl":0.0,"realized_pl":511.0,
 "total_pl":-2139.0,"by_side":{"LONG":-2701.0,"SHORT":51.0},"basis":"LIVE",
 "risk":{"collateral":null,"max_profit":null,"max_loss":null,"break_even":null},
 "warnings":[],"as_of":"2026-11-28T05:12:31Z"}
```

- `open_pl` = Σ leg P/L (contract dollars).
- `stock_pl` = `(mark - entry_price) * shares` or `0.0` when no stock leg.
- `total_pl` = `open_pl + stock_pl + realized_pl`.
- `entry_value`/`mark_value` = Σ per-leg absolute notionals (`E × M × q`, `V × M × q`); not signed.
- `by_side` splits `open_pl` by leg side; values are contract dollars.
- `complete_leg_count` counts legs with a usable entry premium **and** a usable current value.
- If any contributing value is `None`, the corresponding total field is `None` (never silently 0) and the group carries `INCOMPLETE_LEGS`.

### 4.4 `StrategyGroup` (persisted) and store v2

```json
{
  "id": "6f0c2f0a-7b1e-4dc9-9b8e-1a2b3c4d5e6f",
  "name": "AMD Diagonal",
  "template_id": "diagonal",
  "leg_ids": ["row:7", "row:8"],
  "stock_leg": null,
  "realized_pl": 511.0,
  "notes": "",
  "created_at": "2026-11-28T05:10:00Z",
  "updated_at": "2026-11-28T05:10:00Z"
}
```

Store v2 payload (additions marked `+`):

```json
{
  "version": 2,
  "source": { "...unchanged..." : true },
  "as_of_date": "2021-12-18",
  "blocks": [
    { "row_start": 7, "row_end": 8, "strategy": "Diagonal", "capital": 2550.0,
      "net_divisor": null, "roll": {"pairs": [], "credits": [], "literal_zero": false},
      "legs": [
        { "...leg fields unchanged...": true,
          "+market": { "...MarketState or null..." } }
      ] }
  ],
  "ledger": { "months": [] },
  "+strategy_groups": [ { "...StrategyGroup..." } ]
}
```

**Migration rules**

1. `validate_payload` accepts `version` ∈ {1, 2}; version 2 requires `blocks` list and (if present) `strategy_groups` list.
2. Loading v1: `strategy_groups=[]`, every `leg.market = MarketState()`; **do not rewrite the file at boot**. The next user-triggered save writes v2.
3. Groups referencing unknown `leg_id`s are dropped at load with a warning appended to `BootResult.warnings` (`GROUP_PRUNED`).
4. A leg deleted in the UI is removed from every group; a group that becomes empty is deleted, both with a status message.
5. Workbook import replaces the portfolio → after the existing “Replace current data?” confirmation, **groups are cleared** (row identity changes). The confirmation text must say so.
6. Unknown future version → `StoreCorruptError` (existing behaviour), which the boot flow already backs up and reports.

### 4.5 IBKR wire contracts used (adapter-internal)

Detail and citations are in `docs/ib-web-api-brief.md`; this is the implementable subset.

| Method | Path | Query/body | Returns (fields used) |
|---|---|---|---|
| `POST` | `/iserver/auth/status` | — | `{authenticated, connected, competing, message}` |
| `POST` | `/iserver/auth/ssodh/init` | `{"publish": true, "compete": <cfg>}` | `{authenticated, established, connected, competing}` |
| `POST` | `/tickle` | — | `{session, ssoExpires}` (keepalive only) |
| `GET` | `/iserver/accounts` | — | `{accounts: [...], selectedAccount}` |
| `GET` | `/iserver/secdef/search` | `symbol`, `secType=STK` | `[{conid, companyHeader, sections:[{secType, months}]}]` |
| `GET` | `/iserver/secdef/strikes` | `conid`, `secType=OPT`, `month=MMMYY`, `exchange=SMART` | `{call:[...], put:[...]}` |
| `GET` | `/iserver/secdef/info` | `conid`, `secType=OPT`, `month`, `strike`, `right`, `exchange` | `[{conid, maturityDate, multiplier, strike, right, tradingClass}]` |
| `GET` | `/iserver/contract/{conid}/info` | — | `{local_symbol, right, strike, multiplier, underlying_con_id, maturity_date, currency}` |
| `GET` | `/iserver/marketdata/snapshot` | `conids`, `fields` | pre-flight: `[{conid}]`; data: `[{conid, _updated, "31": "...", ...}]` |
| `GET` | `/portfolio/{accountId}/positions/{page}` | — | `[{conid, contractDesc, position, avgPrice, mktPrice, ...}]` |

Hard constraints the adapter must encode:

- ≤ **100 conids** and ≤ **50 fields** per snapshot call; chunk larger sets with ≥100 ms spacing.
- **10 req/s** global per username; the client enforces **9 req/s** (safety margin) process-wide.
- First snapshot call per conid/field-set is a **pre-flight** returning only `conid`s; discard it, then poll.
- `/iserver/accounts` must be called before the first snapshot; `/iserver/secdef/search` before derivative snapshots.
- **429** ⇒ back off (`Retry-After` if present, else 60 s); repeated 429 ⇒ 10-minute cooldown; never retry a 401/403.
- Values are strings; `31` may be prefixed `C` (previous close) or `H` (halted); sizes may contain thousands separators; missing keys are normal (`None`).
- No direct OCC→conid endpoint: resolve via the three-call chain and cache permanently.

---

## 5. P/L calculation rules (authoritative)

### 5.1 Notation

| Symbol | Meaning |
|---|---|
| `q` | contracts (positive magnitude; fractional allowed) |
| `s` | `+1` for LONG, `-1` for SHORT |
| `M` | multiplier, shares per contract (default 100, from IB contract info) |
| `E` | entry premium per share (`entry_price`); `None` allowed |
| `V` | current option value per share (resolved mark, §5.4) |
| `S` | stock/underlying price per share |
| `B` | stock cost basis per share |

Money is `float` dollars, matching the existing model. Rounding happens **only at display** (`format_cell`); never round intermediate values. Tests compare with `abs=1e-9`.

### 5.2 Per-leg formula (long and short)

```
pnl_per_share   = (V - E) * s
pnl_dollars     = (V - E) * s * M * q
entry_value     = E * M * q                 # absolute premium notional
mark_value      = V * M * q                 # absolute current notional
```

Equivalently, because the stored quantity is **signed shares** (`leg.qty = s * q * M`):

```
pnl_dollars = (V - E) * leg.qty             # exactly calculations.leg_pl_open(leg) after the mark is applied
```

**Anti-pattern (will be rejected in review):** passing `leg.qty` as `quantity` into `(V-E)*M*q*s`. That double-counts the multiplier by 100×. `quantity` is always **contracts = |qty| / M**.

Long vs short, written out:

| Side | Formula | Behaviour |
|---|---|---|
| LONG | `(V − E) × M × q` | Loss capped at premium paid (`E × M × q`); unlimited upside for calls. |
| SHORT | `(E − V) × M × q` | Profit capped at premium received; loss can exceed it (short call unbounded). |

`entry_value` and `mark_value` are always reported as positive magnitudes; cash flow sign is `-` for LONG (debit) and `+` for SHORT (credit). The UI shows P/L signed and uses parentheses for negatives via `format_cell(..., "money")`.

### 5.3 Worked examples — verified against the workbook’s cached cells

`M = 100`. These six rows are the acceptance fixtures for `tests/test_pnl.py`; `workbook` is the existing `Leg`/column-M value from `data/seed_fixture.json`.

| Row | Contract | `leg.qty` | contracts `q` | Side | `E` | `V` | Formula result | Workbook M |
|---|---|---|---|---|---|---|---|---|
| 5 | `.DIS220318C145` | −100 | 1 | SHORT | 0.00 | 1.08 | **−108.00** | −108 |
| 7 | `.AMD220715C85` | −100 | 1 | SHORT | 1.02 | 0.51 | **+51.00** | +51 |
| 8 | `.AMD221021C100` | +100 | 1 | LONG | 29.47 | 2.46 | **−2,701.00** | −2701 |
| 11 | `.QQQ220330P326` | +500 | 5 | LONG | 3.28 | 1.17 | **−1,055.00** | −1055 |
| 12 | `.QQQ220330P318` | −1000 | 10 | SHORT | 1.98 | 1.17 | **+810.00** | +810 |
| 13 | `.QQQ220330P314` | +500 | 5 | LONG | 1.53 | 1.17 | **−180.00** | −180 |

Group parity (proves the new layer reconciles with existing block totals):

| Group | Members | `open_pl` | `realized_pl` (block roll) | `total_pl` | Workbook |
|---|---|---|---|---|---|
| AMD Diagonal | rows 7, 8 | −2,650.00 | +511.00 | **−2,139.00** | `Y8 = −2139` |
| QQQ BWB | rows 11, 12, 13 | −425.00 | 0.00 | **−425.00** | `Y13 = −425` |

Single-leg group examples (synthetic, used for risk-metric tests):

| Template | Legs / stock | `open_pl` | Risk |
|---|---|---|---|
| CSP | short 1 put K=100, E=3.00, V=1.20 | +180.00 | collateral 10,000; max profit 300; max loss 9,700; break-even 97 |
| Covered call | short 1 call K=110, E=2.00, V=0.80; stock 100 sh, B=100, S=108 | +920.00 (call +120, stock +800) | coverage 1.0; max profit 1,200; max loss 9,800; break-even 98 |

### 5.4 Current-value resolution (valuation precedence)

`resolve_value(leg)` returns `(V, valuation_state)`:

| Order | Condition | Result state |
|---|---|---|
| 1 | `leg.market.state == LIVE` and mark present | `LIVE` |
| 2 | `leg.market.state == DELAYED` and mark present | `DELAYED` |
| 3 | `leg.market.state == FROZEN` and mark present | `FROZEN` |
| 4 | persisted market cache (`leg.market.mark`) present | `CACHED` |
| 5 | `leg.visible.mark_price > 0` (workbook / pasted quote-blob mark) | `CACHED` |
| 6 | `allow_intrinsic` and a positive `underlying_price` is known | `INTRINSIC` |
| 7 | none of the above | `ENTRY` (V = E) → P/L 0, flag `NO_MARK` |

- Steps 1–3 use the configured **value mode**: `mark` (field 7635, default) → `midpoint` (`(84+86)/2`) → `last` (field 31). The mode is a display/valuation choice only; the raw fields are always stored.
- `INTRINSIC` = `max(0, S − K)` for calls, `max(0, K − S)` for puts; requires `underlying_price`. This preserves the workbook’s documented v1 approximation when live data is unavailable.
- **Never fabricate a value.** A missing premium (`E is None`) is not replaceable: `complete=False`, `pnl_dollars=None`, leg excluded from group dollar totals and reported as incomplete.
- Frozen/delayed data may be displayed but the group basis is downgraded (§5.5) and P/L carries the state so the UI can label it.

### 5.5 Group totals and basis

```
open_pl     = Σ leg.pnl_dollars            (over complete legs; None if any selected leg is incomplete → see below)
stock_pl    = (S − B) × shares             (0.0 if no stock leg; None if stock mark missing)
total_pl    = open_pl + stock_pl + realized_pl
```

Rules:

1. `open_pl` is computed over **complete** legs (a leg is complete when `entry_price` and a resolved `V` are both usable). If at least one leg is complete, `open_pl` is a number and an incomplete member adds `INCOMPLETE_LEGS` + a warning; the UI prefixes the total with `≈`. If **no** leg is complete, `open_pl = None` and the group shows `—`. `total_pl` follows the same rule (`None` only when `open_pl is None` and no stock/realized contribution).
2. `by_side` uses the same completeness rule per side; a side with no complete legs is omitted.
3. `basis`:
   - `LIVE` — every complete leg is `LIVE` (when a stock leg exists, it must have a `mark`, otherwise the basis drops to `MIXED`);
   - `INDICATIVE` — no leg is `LIVE` (all cached/intrinsic/entry) **or** a stock leg is missing its mark;
   - `MIXED` — anything else.
4. `realized_pl` is the group’s own field (default `0.0`), pre-filled from the existing block’s `RollLedger.value()` when the group is created from a block. It is never derived from legs (roll credits belong to the block, not to one leg).
5. `as_of` = min of contributing `as_of` values (oldest data wins) or `None`.

### 5.6 Risk metrics (per template)

`GroupRisk` fields may be `None` when a shape has no static bound; the UI renders `—` with a tooltip (“not statically bounded for this shape”). All values are dollars.

| Template | collateral | max_profit | max_loss | break_even |
|---|---|---|---|---|
| `csp` (1 short put) | `K × M × q` | `E × M × q` | `collateral − max_profit` (≥0) | `K − E` |
| `csp` (short put + long put, `K_l < K`) | `(K − K_l) × M × q` | `(E − E_l) × M × q` | `collateral − max_profit` (≥0) | `K − (E − E_l)` |
| `covered_call` (fully covered) | n/a (`None`) | `(K − B) × shares + E × M × q` | `B × shares − E × M × q` | `B − E` |
| `covered_call` (partial/uncovered) | `None` | `None` | `None` | `None` |
| `diagonal` | `None` | `None` | `None` | `None` |
| `custom` | `None` | `None` | `None` | `None` |

For a short call **without** stock, `max_loss` is conceptually unbounded; `None` + `UNCOVERED_CALL` warning is the contract (never `float('inf')`, which breaks JSON).

### 5.7 Edge cases (required behaviour)

| Case | Behaviour |
|---|---|
| `entry_price is None` | Incomplete leg; no dollar P/L; group warning `INCOMPLETE_LEGS`; table shows `—`. |
| `qty == 0` | `quantity=0`, P/L 0, flag `ZERO_QTY`, leg still groupable but contributes 0. |
| `qty` not a multiple of `M` | `quantity` fractional; P/L exact via signed shares; flag `NON_STANDARD_SIZE`; warning on the group. |
| Strike ≤ 0 / invalid symbol | Leg cannot be grouped; `UNRESOLVED_SYMBOL` error on group creation. |
| No mark and no underlying | `ENTRY` valuation, P/L 0, `NO_MARK` flag; group basis `INDICATIVE`. |
| Mark but no underlying (intrinsic impossible) | Use mark (`LIVE`/`CACHED`); no intrinsic fallback. |
| Expired contract | Still valued from mark/cache; flag `EXPIRED` when `expiry < today`; DTE 0. |
| Duplicate contract rows | Allowed (distinct `leg_id`s); each is a separate leg; no dedup. |
| Same leg selected twice | Impossible — selection is a `set`; checkbox is idempotent. |
| Group with 0 legs | Cannot be created; edit removing the last leg deletes the group. |
| Two groups with the same name | Rejected (`GROUP_DUPLICATE_NAME`, case-insensitive). |
| Missing stock mark | `stock_pl=None`, group total still shows option P/L, warning `STOCK_MARK_MISSING`. |

---

## 6. Strategy grouping model and rules

### 6.1 Templates

Registry is ordered; the dropdown shows `name` and a one-line description. `custom` is always last.

| id | Name | Legs | Requires stock | Purpose |
|---|---|---|---|---|
| `csp` | Cash-Secured Put | 1 short put **or** 1 short put + 1 lower-strike long put | no | Premium selling with cash collateral; optional protective put reduces collateral to the spread width. |
| `covered_call` | Covered Call | exactly 1 short call | yes (warn if absent) | Short call against long stock; stock leg carries shares + basis. |
| `diagonal` | Diagonal Spread | exactly 2 legs: same right, opposite sides, different expiries | no | Short near-dated + long far-dated (typical), strikes may differ. |
| `custom` | Custom Strategy | 1..n legs, no shape constraints | no | Anything else; name required (auto-generated if blank). |

Extension point: add a `StrategyTemplate` + a branch in `validate`/risk; no other module changes.

### 6.2 Validation rules

`validate(template_id, legs, stock)` returns all errors and warnings (never raises for user data; only `KeyError` for an unknown template id). Error codes are stable API for the UI and tests.

**Global (all templates)**

| Code | Severity | Condition |
|---|---|---|
| `NO_LEGS` | error | `len(legs) == 0` |
| `UNRESOLVED_SYMBOL` | error | any leg has `valuation == "UNRESOLVED"` or invalid strike/expiry |
| `DUPLICATE_LEG` | error | duplicate `leg_id` in the input sequence (defensive; the UI uses a set) |
| `LEG_ALREADY_GROUPED` | error | any `leg_id` already belongs to another group (checked by `AppState`, not by the pure validator — the validator only sees the candidate set) |
| `GROUP_DUPLICATE_NAME` | error | name collides case-insensitively (checked by `AppState`) |
| `INCOMPLETE_LEGS` | warning | any leg has `entry_price is None` |
| `NO_MARK` | warning | any leg resolves to `ENTRY` valuation |
| `MIXED_UNDERLYINGS` | warning | more than one distinct `root` (allowed for custom, suspicious elsewhere) |

**`csp`**

| Code | Severity | Condition |
|---|---|---|
| `CSP_REQUIRES_PUT` | error | any leg is a CALL |
| `CSP_SHORT_COUNT` | error | number of short legs ≠ 1 |
| `CSP_LONG_STRIKE` | error | long put strike ≥ short put strike |
| `CSP_TOO_MANY_LEGS` | error | >2 legs |
| `CSP_QUANTITY_MISMATCH` | warning | long qty ≠ short qty (collateral assumes matching size) |
| `CSP_EXPIRY_MISMATCH` | warning | different expiries (not a pure cash-secured put) |

**`covered_call`**

| Code | Severity | Condition |
|---|---|---|
| `CC_REQUIRES_CALL` | error | any leg is a PUT |
| `CC_ONE_SHORT_CALL` | error | not exactly 1 leg or that leg is not SHORT |
| `CC_NO_STOCK` | warning | `stock is None` → uncovered; risk fields `None` |
| `CC_STOCK_MISMATCH` | error | stock symbol ≠ option root |
| `CC_PARTIAL_COVERAGE` | warning | `stock.shares < q × M` → coverage_ratio < 1 |
| `CC_SHORT_STOCK` | error | `stock.shares <= 0` |

**`diagonal`**

| Code | Severity | Condition |
|---|---|---|
| `DIAG_TWO_LEGS` | error | exactly 2 legs required |
| `DIAG_RIGHT_MISMATCH` | error | rights differ |
| `DIAG_SIDE_MISMATCH` | error | both legs same side (that is a vertical/calendar, not a diagonal) |
| `DIAG_SAME_EXPIRY` | warning | expiries equal → calendar-shaped; allowed, warning |
| `DIAG_SAME_STRIKE` | warning | strikes equal → pure calendar; allowed, warning |
| `DIAG_REVERSED` | warning | long leg expires before short leg (unusual; allowed) |
| `DIAG_QTY_MISMATCH` | warning | quantities differ (ratio spread territory) |

**`custom`**

| Code | Severity | Condition |
|---|---|---|
| `CUSTOM_EMPTY_NAME` | warning | blank name → `default_name` applied by the UI |
| (global warnings only otherwise) | | |

Validation is **advisory but enforced**: the Create button is disabled only when `errors` is non-empty. Warnings are shown inline and stored on the group card as badges; they never block creation.

### 6.3 Membership rules

1. A leg belongs to **at most one** group (`AppState.groups` scan). Creating a group with an already-grouped leg fails with `LEG_ALREADY_GROUPED` listing the conflicting group names.
2. In the table, a grouped leg’s checkbox is **disabled** and its Group cell shows the group name (tooltip: “Already in ‹group› — edit that group to change membership”).
3. “Edit group” opens a mode where the group’s legs are pre-checked; saving applies the diff atomically: legs removed from the old set return to unassigned, new legs are added, and the “belongs to another group” check excludes the group being edited.
4. Deleting a leg (existing Delete action) prunes it from groups; empty groups are removed; a status message names the affected group.
5. Deleting a group does not touch legs or positions.
6. `realized_pl` is editable per group; when a group is created from an existing block, it is initialised with `block.roll.value()` (e.g. 511 for block 7–8).
7. Ordering: groups are shown in creation order; members are shown in `leg_ids` order (selection order at creation).
8. Group names: trimmed, 1–60 chars, unique case-insensitively; `default_name` examples: `AMD Cash-Secured Put`, `AMD Covered Call`, `AMD Diagonal (Jul/Oct)`, `AMD Custom (2 legs)`.

### 6.4 Group creation flow (deterministic)

```
user ticks legs ──► AppState.selection (set of leg_id)
                 ──► group panel recomputes: project selected legs, run validate(template)
                 ──► Create disabled if errors; warnings listed
Create ──► AppState.create_group(template_id, name, legs, stock, realized_pl)
        ──► validate (again, server-side of the UI)
        ──► duplicate-name + already-grouped checks
        ──► append StrategyGroup, clear selection, touch() (autosave), refresh table + panel
```

`AppState.create_group` is the **only** writer of `groups`; the panel calls it and renders the result. This keeps the pure validators free of UI/store knowledge.

---

## 7. Selection state contract

- **Owner:** `AppState.selection: set[str]` (leg ids). Never duplicated in a view or component.
- **Mutators (only these):**
  ```python
  def toggle_selection(self, leg_id: str) -> bool: ...   # returns new membership; ignores unknown/grouped ids
  def set_selection(self, leg_ids: Iterable[str]) -> None: ...
  def clear_selection(self) -> None: ...
  def selected_legs(self) -> list[OptionLeg]: ...        # projected, in table order
  ```
  Each mutator bumps `self.selection_revision += 1` and returns; the caller flushes once.
- **Pruning:** after `remove_leg`, `append_leg`, import, or group creation, selection is intersected with the current leg ids (`_prune_selection()`), preserving order-independent set semantics.
- **Persistence:** none. A restart starts with no selection; groups persist.
- **Checkbox contract:** `ft.Checkbox(key=f"leg-check-{leg_id}", value=leg_id in selection, disabled=<grouped or ungroupable>, on_change=...)`. A leg is **ungroupable** when `valuation == "UNRESOLVED"` (invalid symbol) or a group already owns it; the disabled tooltip states which. The handler calls `state.toggle_selection(leg_id)`, sets the checkbox `value` from the return value, updates the row highlight and the selection strip, then `page.update()`. No auto-selection on row click (prevents accidental grouping).
- **Keyboard/accessibility:** the native checkbox handles Space/Enter when focused; set `semantics_label=f"Select {display_symbol} row {sheet_row}"`. The table is reachable by Tab; the group panel follows in tab order.
- **Highlight:** selected rows get `DataRow.selected=True` **and** a background tint (`#E8F0FE`); grouped-but-unselected rows get the group badge only. `selected` is visual; membership truth is `state.selection`.

---

## 8. Live-data refresh service

### 8.1 Lifecycle

```
main.py
  cfg = load_config()                     # §9; never raises for a missing gateway (mode stays cpgw, status DEGRADED)
  adapter = build_adapter(cfg)            # IbRestAdapter | FixtureAdapter | NullAdapter
  service = LiveDataService(state_sink, adapter, cfg)
  page.add(build_app(page))
  service.start(page)                     # page.run_task(service.run)
  page.on_disconnect = stop_and_save
  window close guard  -> service.stop(); state.save_now()
```

`run()` is a single task; `stop()` sets an `asyncio.Event`, cancels the task, and awaits it. Starting twice is a no-op.

### 8.2 Tick algorithm

```
while not stop:
    if config.mode == "off":            status = DISABLED; sleep 60; continue
    if not authenticated:               status = AUTH_REQUIRED
                                        re-check /iserver/auth/status every 60 s; continue
    if not established:                 POST ssodh/init (compete=cfg.competite) once
    if now - last_tickle >= 60 s:       POST /tickle
    targets  = sink.quote_targets()                      # only legs on screen? see §8.6
    resolve up to N missing conids (budget, §8.4)
    conids   = unique(target.conid for resolvable targets)
    for chunk in chunks(conids, 100):
        if chunk not pre-flighted:      snapshots(chunk, fields) -> discard (pre-flight)
                                        mark pre-flighted
        raw = snapshots(chunk, fields)
        decode -> MarketState per conid
    updates = map leg_id -> MarketState (unresolved legs get state UNRESOLVED + error)
    sink.on_market_update(updates)
    sink.on_market_status(LIVE or DEGRADED)
    await sleep_with_jitter(refresh_seconds)              # 0.9x..1.1x, min 5 s
```

- A tick never overlaps itself (single loop). `refresh_once()` exposes one iteration for tests and the “Refresh now” button (guarded by a lock; returns `RefreshResult(fetched, resolved, failed, duration_ms)`).
- Errors inside a tick are caught, mapped to `ConnectionState`, surfaced through `on_market_status`, and the loop continues. Only `asyncio.CancelledError` stops it.
- `AUTH_REQUIRED` performs **no** quote calls (avoids 401 storms). The UI offers “Open gateway login”.
- Retry policy per call: one retry for timeout/5xx at 0.5 s; **no** retry for 400/401/403/429. 429 sets `retry_at = now + max(retry_after, 60)`; a second 429 within 10 minutes sets a 10-minute cooldown (`RATE_LIMITED_COOLDOWN`).
- Batch spacing: chunked snapshot calls sleep `0.12 s` between chunks (keeps <10 req/s even with other calls).

### 8.3 Field set (19 of the 50-field budget)

`31,84,85,86,88,7635,7633,7308,7309,7310,7311,7638,82,83,70,71,87,6509,6119`

plus `55` (symbol) and `6070` (secType) only for the **underlying** conids, in a separate call if the 50-field cap would be exceeded. Default set is a module constant `DEFAULT_FIELDS`; tests assert its length ≤ 50.

### 8.4 Contract resolution

- Resolution is **sequential** (three calls: search → strikes → info) and shares the global token bucket.
- Budget: at most **5 new contracts per tick** and at most **20 per minute**; unresolved legs are retried on later ticks and marked `UNRESOLVED` meanwhile.
- Cache `data/ib_contract_cache.json` (gitignored):
  ```json
  {"version": 1,
   "contracts": {"AMD220715C00085000": {"conid": 730679583, "multiplier": 100,
                 "underlying_conid": 4391, "exchange": "SMART",
                 "resolved_at": "2026-11-28T04:00:00Z"}},
   "underlyings": {"AMD": {"conid": 4391, "resolved_at": "...Z"}}}
  ```
  TTL 30 days; a “Resolve contracts” action in the IB dialog forces refresh. Corrupt cache → warn, start empty (never crash).
- `secdef/search` for `AMD` returns stock + option sections; choose the `STK` section whose `description`/`companyHeader` matches and whose conid is the primary US listing (first entry is normally correct; log the alternatives).
- `month` is `MMMYY`; filter `/info` results by exact `maturityDate == YYYYMMDD` derived from the OCC expiry.
- On success, persist `multiplier` and `underlying_conid` into `MarketState` (via the sink) so P/L uses the real multiplier even before the first quote tick.

### 8.5 Decoding rules (`market/decode.py`)

| Field | Rule |
|---|---|
| `31` last | strip a leading `C` or `H`; parse float; `None` if empty |
| `84`/`86` bid/ask | parse float |
| `88`/`85` sizes | strip `,` and `K`/`M` suffixes (`K`=1e3, `M`=1e6) |
| `7635` mark | parse float; missing → configured fallback chain |
| `7633` IV | float; IB sometimes returns `"41.7%"` → strip `%` |
| `7308–7311` | float; missing → `None` |
| `7638` OI | float, strip `,` |
| `6509` | keep raw; `quality_class` from char 1: `R`→live, `D`→delayed, `Z`/`Y`→frozen, `N`→none, `I`→incomplete, `v`→vdr |
| `_updated` | epoch-ms int → aware UTC datetime |
| unknown keys | ignored |

Derived per leg (written to `MarketState` and mirrored into `VisibleQuote` for the existing grid): `mark`, `bid/ask/last`, `underlying_price`, `price_change` (field 82), `delta/theta`, `iv`, `open_interest`, `dte = (expiry - today).days`, `itm = intrinsic > 0`, `ev = max(0, mark - intrinsic)` when underlying known. **Never overwrite `leg.quote.raw`** — that is the human-pasted blob and its provenance.

### 8.6 Which legs to refresh

`AppState.quote_targets()` returns every leg with a valid symbol (not only visible ones), because group P/L must be correct for groups created on another route. Cap: if the portfolio exceeds 100 legs, refresh the first 100 by table order and set `TRUNCATED_BATCH` in the status; the next tick starts after the last refreshed conid (round-robin) so every leg ages at most `ceil(n/100) × refresh` seconds. Log the cap; never silently drop.

### 8.7 Staleness

| Condition | State/flag |
|---|---|
| `received_at - as_of > 2 × refresh_seconds` | `STALE` flag; UI mark goes grey italic |
| `6509` first char `D` | `DELAYED` |
| `6509` first char `Z`/`Y` | `FROZEN` |
| `6509` first char `N` | `NO_SUBSCRIPTION`; valuation falls through to cache/intrinsic; group basis downgraded |
| `_updated` older than 15 min | `VERY_STALE`; banner “market data stale since HH:MM” |
| No quote ever received | `ENTRY`/`CACHED`; basis `INDICATIVE` |

`as_of` is the exchange timestamp; `received_at` is local receipt. Both are persisted.

### 8.8 Fixture mode (offline demo + tests)

`IB_MODE=fixture`, `IB_FIXTURE_PATH=tests/fixtures/ib/demo.json`:

```json
{
  "auth": {"authenticated": true, "connected": true, "competing": false},
  "contracts": {"AMD220715C00085000": {"conid": 730679583, "multiplier": 100, "underlying_conid": 4391}},
  "snapshots": {
    "730679583": {"6509": "RpB", "_updated": 1795842000000, "31": "0.50", "84": "0.48", "86": "0.54", "7635": "0.51"},
    "4391": {"6509": "RpB", "_updated": 1795842000000, "31": "84.12"}
  },
  "advance": {"730679583": {"7635": ["0.51", "0.62", "0.47"]}}
}
```

`advance` is an optional per-conid value sequence consumed one step per tick (deterministic “live” motion for demos and UI tests). Fixture mode performs no network I/O and is the default in tests.

---

## 9. Configuration and credentials

### 9.1 Precedence

1. Process environment variables (`IB_*`).
2. `.env` at the project root (simple `KEY=VALUE` parser; `#` comments; no interpolation; optional single/double quotes).
3. `data/ib_config.json` (same keys lowercase, `0600` recommended).
4. Built-in defaults.

`load_config(env: Mapping[str,str] | None = None) -> IbConfig` never prints secret values. Validation failures raise `IbConfigError(code, message)`; `main.py` catches it, logs the code, and runs with `mode="off"` while showing the reason in the IB dialog (the app must still start).

### 9.2 Variables

| Variable | Default | Validation / meaning |
|---|---|---|
| `IB_MODE` | `cpgw` | `cpgw` \| `fixture` \| `off` \| `oauth2` (reserved; raises “not implemented” → falls back to `off`) |
| `IB_BASE_URL` | `https://localhost:5000/v1/api` | must be `https://`; trailing slash stripped |
| `IB_ACCOUNT_ID` | *(empty)* | optional; when empty, the adapter uses the first `/iserver/accounts` entry and warns if several |
| `IB_CA_CERT_PATH` | *(empty)* | PEM path; when set, `ssl.create_default_context(cafile=...)` |
| `IB_ALLOW_INSECURE_LOCALHOST` | `false` | `true` only allowed when the host is `localhost`/`127.0.0.1`; otherwise `IbConfigError` |
| `IB_BEARER_TOKEN` | *(empty)* | optional for CPGW; sent as `Authorization: Bearer …` when present. Never logged, never shown in the UI |
| `IB_COMPETE` | `false` | passed to `ssodh/init`; `true` can log TWS out elsewhere |
| `IB_REFRESH_SECONDS` | `10` | clamp 5–300; runtime-settable from the dialog (in memory) |
| `IB_TICKLE_SECONDS` | `60` | clamp 30–120 (IB allows 1/s; 60 s is the documented safe cadence) |
| `IB_TIMEOUT_SECONDS` | `8` | 2–30 |
| `IB_MAX_CONIDS_PER_REQUEST` | `100` | 1–100 (hard cap) |
| `IB_MAX_REQUESTS_PER_SEC` | `9` | 1–10 (10 is IB’s hard limit) |
| `IB_QUOTE_MODE` | `mark` | `mark` \| `midpoint` \| `last` |
| `IB_ALLOW_INTRINSIC_FALLBACK` | `true` | when false, missing marks value at entry (P/L 0) instead of intrinsic |
| `IB_STALE_AFTER_SECONDS` | `0` | `0` = derive as `2 × refresh`; otherwise fixed |
| `IB_FIXTURE_PATH` | `tests/fixtures/ib/demo.json` | used only in fixture mode |
| `IB_ENABLED` | `true` | `false` ≡ `IB_MODE=off` (convenience for tests) |

### 9.3 TLS

- Default: verify certificates. CPGW ships a self-signed cert; the supported fix is to trust it: generate/replace the gateway cert per IBKR docs and set `IB_CA_CERT_PATH` (or `SSL_CERT_FILE`).
- `IB_ALLOW_INSECURE_LOCALHOST=true` is a last resort: an unverified SSL context **only** when the parsed host is loopback, with a warning logged once and a permanent amber badge in the IB dialog (“TLS verification disabled for localhost”).
- Remote hosts never get an unverified context, regardless of configuration.

### 9.4 Auth flows

**CPGW (supported):**
1. Operator downloads/runs Client Portal Gateway on the same machine and logs in in a browser (`https://localhost:5000`), completing 2FA. This is manual and **daily**; IBKR does not support automating it.
2. App startup: `POST /iserver/auth/status`. If `authenticated=false` or HTTP 401 → state `AUTH_REQUIRED`; the banner shows “IB session not authenticated — log in to the gateway”, with an **Open gateway login** button (`await ft.UrlLauncher().launch_url("https://localhost:5000")`, verified API on Flet 1.0.5).
3. When authenticated but `established=false`/`connected=false` → `POST /iserver/auth/ssodh/init` with `{"publish": true, "compete": cfg.compete}`.
4. `POST /tickle` every 60 s; the session idles out after ~5 minutes and expires daily.
5. Optional `IB_BEARER_TOKEN` is attached when present; with a browser-authenticated CPGW the gateway also holds its own session. The adapter does not assume which mechanism worked — it trusts `/iserver/auth/status`.

**OAuth 2.0 (reserved seam):** `mode=oauth2` is documented in the upstream brief (private_key_jwt → `/sso-sessions` → bearer). The adapter exposes a `TokenProvider` protocol so it can be added without touching the service; `load_config` refuses the mode with `OAUTH_NOT_IMPLEMENTED` and the app runs `off` until implemented.

### 9.5 Credential-handling rules (review-blocking)

- Secrets only in env/`.env`/`data/ib_config.json`; **never** in `seed_otp.json`, the store, logs, error messages, UI text, or git.
- `.gitignore` gains `.env`, `data/ib_config.json`, `data/ib_contract_cache.json`.
- `IbConfig.__repr__` redacts `bearer_token` (and any future secret field) as `***`.
- Error surfaces carry `code` + short sanitized `message`; the raw IBKR body goes to `debug` logs only, with the token stripped.
- The IB status dialog shows `base_url` host, mode, account id (masked to last 4), TLS mode, refresh interval, and last error code — never the token.
- Use a **paper** account while developing; live login enables real order endpoints even though this app never calls them.

---

## 10. UI specification (Flet 1.0.5)

### 10.1 Routes and shell

`app.py` gains one route and one rail destination:

```python
ROUTES = ("/", "/strategies", "/summary", "/ledger")
_TITLES = ("Positions", "Strategies", "Summary", "Ledger")
_ROUTE_TO_INDEX = {route: i for i, route in enumerate(ROUTES)}
```

- Rail destination 2: `Icons.ACCOUNT_TREE_OUTLINED` / `Icons.ACCOUNT_TREE`, label “Strategies”.
- `navigate(route)` uses `_ROUTE_TO_INDEX.get(route, 0)` (replaces `ROUTES.index`), sets `rail.selected_index`, rebuilds the content pane.
- No new route for IB settings; `open_ib_status_dialog(page, service)` is a dialog.

### 10.2 Strategies view layout

```
┌ Strategies ─────────────────────────────────────────────────────────────────────────────┐
│ [Refresh now] [Resolve contracts] [IB: LIVE ●] [Settings…]           updated 05:12:31   │
│ 3 selected · open P/L +$1,234.00 · 1 unresolved · 2 groups                              │
├───────────────────────────────────────────────┬──────────────────────────────────────────┤
│ Contract table (DataTable2, sticky header)    │ Strategy groups (scrollable Column)      │
│ ☐ Symbol  Und  Expiry  C/P  Strike  Qty …     │ ┌ Create group ────────────────────────┐ │
│ ☑ .AMD220715C85 AMD Jul 15 '22 C 85 -1 …      │ │ Template [Diagonal ▾]  Name [AMD …]  │ │
│ ☐ .AMD221021C100 AMD Oct 21 '22 C 100 +1 …    │ │ Coverage: n/a                        │ │
│                                               │ │ [Create group]  errors/warnings       │ │
│                                               │ └──────────────────────────────────────┘ │
│                                               │ ┌ AMD Diagonal  [diagonal]   −$2,139.00┐ │
│                                               │ │ open −2,650 · roll +511 · basis LIVE  │ │
│                                               │ │ ▸ 2 legs (row 7, row 8)  [Edit][Del]  │ │
│                                               │ └──────────────────────────────────────┘ │
└───────────────────────────────────────────────┴──────────────────────────────────────────┘
```

- `ft.Row` with table (`expand=3`) and panel (`expand=2`, min width 360). Below ~1100 px (resize handler or `page.on_resize`) stack with `ft.Column` (panel below) to preserve usability; simplest acceptable implementation: `ft.ResponsiveRow` with `col={"sm": 12, "lg": 7}` / `{"sm": 12, "lg": 5}`.
- Table: `fdt.DataTable2(fixed_top_rows=1, fixed_left_columns=3, min_width=1360, data_row_height=34, horizontal_margin=6, column_spacing=6, empty=...)`.
- Explicit checkbox cell (not `show_checkbox_column`) — required for stable per-row keys, disabled state for grouped legs, and deterministic tests.

### 10.3 Contract table columns

| # | Header | Key/render | Width | Notes |
|---|---|---|---|---|
| 0 | ☐ | `ft.Checkbox(key=f"leg-check-{leg_id}")` | 44 | disabled when grouped; tinted row when selected |
| 1 | Symbol | `display_symbol` + tooltip OSI | 148 | monospace-ish, ellipsis |
| 2 | Group | group name badge (or blank) | 96 | `key=f"leg-group-{leg_id}"`; tooltip “Already in ‹group›” |
| 3 | Und | `root` | 64 | |
| 4 | Expiry | `YYYY-MM-DD` + tooltip “N DTE” | 96 | |
| 5 | C/P | `C`/`P` | 44 | |
| 6 | Strike | `:g` | 74 | numeric |
| 7 | Qty | signed contracts (`+1`, `-10`, `-0.5`) | 64 | numeric; tooltip shows signed shares |
| 8 | Entry | `money_simple`; `—` when `None` | 82 | numeric |
| 9 | Mark | `money`; `—` when unknown | 82 | grey italic when stale |
| 10 | Bid | `money_simple` | 74 | |
| 11 | Ask | `money_simple` | 74 | |
| 12 | Last | `money_simple` | 74 | |
| 13 | P/L $ | `money` (signed, parentheses) | 96 | from `pnl.leg_pnl`; `key=f"leg-pl-{leg_id}"` |
| 14 | Src | badge: LIVE/DLY/FRZ/CACHE/INT/ENTRY/UNRES | 92 | color-coded; tooltip `quality` + `as_of` |
| 15 | As of | `HH:MM:SS` | 74 | tooltip full ISO |

Total fixed budget ≈ 1,346 px → `min_width=1360` (horizontal scroll below that).

### 10.4 Group panel

**Create card**
- Template `ft.Dropdown` (`key="group-template"`), options from `list_templates()`.
- Name `ft.TextField(key="group-name")`, auto-filled by `default_name` when the template/selection changes and the field has not been manually edited.
- Selection summary: `ft.Text(key="selection-count")` — “3 legs selected” / “Select legs to begin”.
- Template-specific fields:
  - `csp`: read-only collateral preview (“Collateral $10,000 · max loss $9,700”) recomputed from selection.
  - `covered_call`: `Stock shares`, `Stock cost basis`, `Stock mark` (`TextField`s, numeric), coverage indicator (“Covered 1.00×” / “Partial 0.50×” / “Uncovered”), all keys prefixed `cc-`.
- Validation area: `ft.Column(key="group-issues")` listing errors (red) and warnings (amber); Create button (`key="group-create"`) disabled iff errors exist.
- Create action calls `AppState.create_group(...)`, then shows a `SnackBar` and clears the form.

**Group cards** (one per group, `key=f"group-card-{group.id}"`)
- Header row: name (bold), template chip, total P/L (`key=f"group-total-{id}"`, large, colored), basis badge.
- Sub-row: `open`, `stock`, `roll` (realized), `legs N/M complete`, `as_of`.
- Risk row: collateral / max profit / max loss / break-even, `—` when `None`.
- Warnings row: chips for each group warning.
- Member list (`ft.ExpansionTile` or a collapsed Column): per-leg row — symbol, side, qty, entry, mark, P/L, source badge, and “Remove” (edit mode only).
- Actions: `Edit`, `Rename`, `Delete…` (confirm dialog). Delete keeps legs.
- `key` on every actionable control for stub-page tests.

**Totals strip** (bottom of panel): `Groups: N · Total P/L $X · Live legs N/M`.

### 10.5 Update discipline (Flet pitfalls)

| Situation | Required pattern |
|---|---|
| Add/remove leg, import, create/delete group, membership change | Rebuild rows/panel and **rebind** collections (`table.rows = [...]`, `panel.controls = [...]`). |
| Market tick, checkbox toggle, selection change | Mutate bound `ft.Text`/`ft.Checkbox`/`DataRow.color` values **in place**, then one `page.update()`. No row rebind. |
| Dialog close after a mutation | `dialog.open = False` (declarative), **never** `page.pop_dialog()` in a handler that also changes page content (verified Flet bug). |
| Background refresh | Never call `page.update()` from the service; the sink updates and flushes once. |
| Control not yet mounted | Set values via constructor args; never call `control.update()` before `page.add`. |

`ContractTableView` therefore exposes:

```python
class ContractTableView:
    control: ft.Control           # the DataTable2
    bindings: dict[str, dict[str, ft.Text]]   # leg_id -> column -> control
    def rebuild(self, legs: Sequence[OptionLeg], state: AppState) -> None: ...
    def update_market(self, legs: Sequence[OptionLeg]) -> None: ...   # in place
    def update_selection(self, selection: set[str]) -> None: ...      # in place
```

### 10.6 Loading / empty / error / degraded states (matrix)

| Condition | Table | Group panel | Banner / status | Actions |
|---|---|---|---|---|
| Boot, no legs | `empty=ft.Text("No option legs — import a workbook or add a leg on Positions.")` | “No legs to group.” | normal status strip | Import/Add on Positions |
| Legs present, no quote yet | rows from cache; Src `CACHE`/`ENTRY` | totals with `INDICATIVE` | “Waiting for market data…” + `ProgressRing` (small) | Refresh now |
| IB `off` | rows value from cache/intrinsic | basis `INDICATIVE` | “Live data disabled (IB_MODE=off)” | Settings… |
| Connecting (first tick) | normal | normal | “Connecting to IB…” + spinner | — |
| Auth required (401 / `authenticated:false`) | last values, grey marks | basis `INDICATIVE` | amber banner “IB session not authenticated — log in to the gateway” | **Open gateway login**, Retry |
| Live, all fresh | live marks; Src `LIVE` | basis `LIVE` | green dot “IB LIVE · updated HH:MM:SS” | Refresh now |
| Delayed (`6509 D`) | Src `DLY` | basis `MIXED` | blue-grey “delayed data” | — |
| Frozen (`6509 Z/Y`) | Src `FRZ`, grey italic | basis `MIXED`/`INDICATIVE` | amber “frozen data — values may be stale” | — |
| No subscription (`6509 N`) | Src badge `NO SUB`; value from cache/intrinsic | warning chip | amber “no market-data subscription for N legs” | — |
| Stale timestamp | grey italic mark | `STALE` warning | “last update HH:MM (stale)” | Refresh now |
| Unresolved contract(s) | Src `UNRES`; checkbox still usable? **No** — cannot group | error `UNRESOLVED_SYMBOL` | amber “N contracts unresolved” | Resolve contracts |
| Rate limited (429) | last values | unchanged | red-amber “IB rate limit — retrying in Ns” | disabled refresh |
| Gateway unreachable / TLS error | last values | `INDICATIVE` | red “IB gateway unreachable: ‹code›” + hint | Retry, Settings… |
| Partial batch failure | failing rows flagged, others live | basis `MIXED` | “N of M quotes failed” | Refresh now |
| No selection | normal | Create disabled, hint | “Select legs to begin” | — |
| Selection with errors | normal | red issues listed | — | fix selection |
| No groups | normal | “No strategy groups yet — select legs above to build one.” | — | — |
| Group incomplete | rows show `—` | total prefixed `≈`, warning `INCOMPLETE_LEGS` | — | Edit group |
| Fixture mode | Src `FIX` | normal | “fixture data (no live IB)” | — |

All banners live in a single `ft.Container` above the table; one banner at a time, severity-ordered: error > auth > rate-limit > degraded > info. The IB dialog shows the full detail.

### 10.7 Formatting and reuse

- All money through `formatting.format_cell(value, "money")` (parentheses for negatives, red/green) and `"money_simple"` for per-share/premium values; quantities with `:g`; percentages with `"percent"`.
- P/L colors: `format_cell` already implements Excel’s color codes; do not introduce a second palette.
- `—` (em dash) for `None`; `≈` prefix for incomplete group totals; `+` prefix for positive signed quantities in the Qty column.
- Tooltips carry the long explanations (mark definition, qty/share equivalence, risk “not statically bounded”).

---

## 11. Error taxonomy and degradation

| Code | Trigger | User surface | Retry |
|---|---|---|---|
| `IB_CONFIG_INVALID` | bad env value / insecure non-localhost | IB dialog + status strip | after fix + restart |
| `IB_GATEWAY_UNREACHABLE` | refused/DNS/timeout | red banner | next tick (backoff 30 s) |
| `IB_TLS_ERROR` | cert verify failure | red banner + TLS hint | no automatic |
| `IB_SESSION_REQUIRED` | 401 / `authenticated:false` | amber banner + login button | status poll 60 s |
| `IB_FORBIDDEN` | 403 (account/entitlement) | red banner, detail code | no |
| `IB_RATE_LIMITED` | 429 | amber banner + countdown | cooldown 60 s / 10 min |
| `IB_SERVER_ERROR` | 5xx after one retry | amber banner | next tick |
| `IB_PROTOCOL_ERROR` | non-JSON / unexpected shape | amber “unexpected IB response” | next tick |
| `IB_CONTRACT_UNRESOLVED` | resolution chain failure | row badge + count in banner | budget per tick |
| `IB_NO_SUBSCRIPTION` | `6509` starts `N` | row `NO SUB` badge | n/a (entitlement) |
| `IB_PARTIAL_BATCH` | some conids missing from response | banner “N of M failed” | next tick |
| `IB_STALE_DATA` | timestamp older than threshold | stale badge/banner | next tick |
| `LEG_ENTRY_MISSING` | `entry_price is None` | `—` + group warning | user edits leg |
| `GROUP_EMPTY_SELECTION` | create with none selected | inline hint | — |
| `GROUP_TEMPLATE_MISMATCH` | validator errors | inline error list | — |
| `GROUP_LEG_ALREADY_GROUPED` | leg in another group | inline error + group name | — |
| `GROUP_DUPLICATE_NAME` | name collision | inline error | — |
| `GROUP_PRUNED` | stored group referenced missing leg | boot warning | — |
| `STORE_MIGRATION_FAILED` | v2 write/read error | status strip (existing store error path) | existing behaviour |

Rules: UI text is short and actionable; `code` is stable for tests; raw IBKR bodies never reach the UI; every error path leaves the app interactive (no modal lock, no infinite retry loop).

---

## 12. Test seams and test plan

### 12.1 Seams (already in the design)

| Seam | How tests use it |
|---|---|
| `MarketDataPort` | `FakeAdapter` / `FixtureAdapter` with canned `RawQuote`s; no sockets |
| `HttpTransport` accepts an injectable `opener` (`urllib.request.OpenerDirector`-like callable) | transport tests assert headers, TLS context, token-bucket timing, 429 mapping |
| `LiveDataService(clock=..., sleep=...)` | deterministic cadence: fake clock list, `sleep` records durations and returns immediately |
| `ContractResolver(cache=..., port=...)` | resolution chain and cache TTL without disk |
| Pure `legs.py`, `strategies.py`, `pnl.py` | plain unit tests, golden numbers |
| `StubPage` (existing `tests/conftest.py`) | widget tests build real controls, record `update()` calls, no Flutter client |
| `AppState` fixtures | each test gets a deep-copied seed portfolio and a `tmp_path` store |

### 12.2 Required cases (acceptance)

**`test_legs.py`** — projection of all 9 seed legs; `quantity × multiplier == |qty|`; `signed_shares == qty`; id uniqueness; blank `entry_price` → incomplete; invalid symbol → `UNRESOLVED`; stale market → `CACHED` + `STALE`.

**`test_pnl.py`** — the six golden rows in §5.3 (±1e-9); long/short put/call sign table; group parity rows in §5.3; `realized_pl` addition; `INCOMPLETE_LEGS`; `NO_MARK` → P/L 0 but flagged; intrinsic fallback (underlying 84.12, K 85 put/call cases); fractional quantity; risk metrics for CSP/covered call; `None` risk for diagonal/custom; `basis` trichotomy.

**`test_strategies.py`** — every error/warning code in §6.2 (table-driven); `default_name` samples; unknown template → `KeyError`; custom with 1 and 3 legs; CSP with protective long put; CC partial coverage; diagonal reversed/same-expiry warnings.

**`test_store_v2.py`** — v2 round-trip preserves groups, `market`, and all legacy fields byte-for-byte where unchanged; v1 payload loads with empty groups and `MarketState()`; v1 file is **not rewritten on load**; dangling group pruned with warning; empty group after leg deletion removed; atomic write still leaves no `.tmp` file.

**`test_group_panel.py`** (StubPage) — create group from 2 selected legs; totals card matches `group_pnl`; create disabled on template error; duplicate name error; edit membership moves legs; delete leg prunes group; delete group keeps legs; no selection → hint; grouped leg checkbox disabled; totals update after a market tick (in-place text change, `page.update` count == 1).

**`test_market_config.py`** — defaults; env overrides `.env` over config file; refresh clamp; `IB_ALLOW_INSECURE_LOCALHOST` refused for a non-localhost URL; `repr` redacts the token; `IB_ENABLED=false` → mode `off`; oauth2 → `OAUTH_NOT_IMPLEMENTED` + off.

**`test_transport.py`** — URL building (query encoding, comma lists); headers (`Host`, `User-Agent`, `Authorization` only when token); POST `Content-Length`; token bucket enforces 9/s with a fake clock; 401/403/429/500 mapping; 429 `Retry-After`; one retry on 503; non-JSON body → `IB_PROTOCOL_ERROR`; TLS context chooses CA file / loopback-only unverified / refuses remote unverified.

**`test_decode.py`** — `"C193.18"`, `"H"` prefix, `"1,300"`, `"1.2K"`, `"41.7%"`, missing fields, `_updated` ms, `6509` classes, mark fallback chain (`7635` → midpoint → last), `ev`/`itm`/`dte` derivation, `VisibleQuote` mirroring, `quote.raw` untouched.

**`test_ib_adapter.py`** — auth status; `ssodh/init` only when needed; accounts pre-flight; full OCC→conid chain (search → strikes → info) incl. monthly/weekly disambiguation; cache hit avoids calls; reverse `/contract/{conid}/info` multiplier; snapshot pre-flight discarded then data returned; 150 conids → 2 chunks; 101 fields → config error; positions mapping (signed shares).

**`test_live_service.py`** — first tick: pre-flight + data + sink update; second tick skips pre-flight; auth required → no snapshot calls; 429 → cooldown and status; stale marks → `STALE`; resolution budget ≤5/tick; `refresh_once` no-overlap; `stop()` cancels cleanly; fixture mode end-to-end.

**`test_contract_table.py`** — one row per leg; checkbox keys; disabled when grouped or unresolved; toggle is idempotent; selected tint; empty state text; `update_market` changes mark/P&L text without rebinding rows (`id(row)` stable); `min_width=1360`, `fixed_left_columns=3`; 16 columns.

**Regression gate:** the existing 412 tests must pass except these precise store-version updates:

| Location | Change |
|---|---|
| `tests/test_store.py:103` | `payload["version"] == 2` |
| `tests/test_store.py:152` | saved file `["version"] == 2` |
| `tests/test_store.py` corrupt-list `{"version": 2, "blocks": []}` | change to `{"version": 3, "blocks": []}` — v2 is now **valid**; keep the v1 corruption cases |
| `tests/test_app_state.py:161` | `payload["version"] == 2` |
| new test | a v1 payload (with blocks) loads successfully and is **not** rewritten on load |

No other legacy assertion may change. If a legacy behaviour must change, stop and comment on the owning card.

### 12.3 No-network rule

`pytest` must pass with networking disabled. Any accidental socket call fails the suite; fixture mode is the default in `conftest`/`main` tests. Manual verification uses `IB_MODE=fixture` or a real gateway, never recorded secrets.

---

## 13. Implementation plan

### 13.1 Workstream A — normalized legs + contract table UI (`t_db6d3ee4`)

**Order (each step ends with a green subset of tests):**

1. `models.py`: add `MarketState`, `StockLeg`, `StrategyGroup` (verbatim from §3.4) + `Leg.market` default field. Pure data addition, no behaviour change. **Land this first** — B and C import these names.
2. `legs.py`: projection + `leg_id_for` + `index_by_id`. Unit tests `test_legs.py`.
3. `app_state.py`: `selection`, `selected_legs`, `toggle_selection`, `set_selection`, `clear_selection`, `_prune_selection`, `selection_revision`, `apply_market_update` (store + recompute; the table binding is wired in step 5), and `class AppState(GroupsMixin)` with `groups: list[StrategyGroup] = field(default_factory=list)`.
4. `components/contract_table.py`: `ContractTableView` with rebuild/update_market/update_selection.
5. `views/strategy_view.py`: toolbar + selection strip + table + placeholder panel (`ft.Text("Strategy groups — coming in the grouping workstream")` until B lands).
6. `app.py`: route + rail entry + `_ROUTE_TO_INDEX`.
7. Tests: `test_contract_table.py`, `test_legs.py`, plus selection cases (new `test_selection.py` if cleaner than extending `test_app_state.py`).

**Gate A:** app runs; `/strategies` shows all legs; checkboxes toggle; selected rows tint; empty/loading banners render; no regression.

### 13.2 Workstream B — grouping + P/L + persistence (`t_d4dbbb51`)

1. `strategies.py`: registry + `validate` + `default_name`. `test_strategies.py`.
2. `groups_state.py`: `GroupsMixin` (create/update/delete/rename, duplicate+ownership checks, pruning). Unit-test with a tiny fake state; no flet.
3. `pnl.py`: `resolve_value`, `leg_pnl`, `group_pnl`, `portfolio_pnl`, risk metrics. `test_pnl.py` with the §5.3 golden tables **first**.
4. `store.py`: v2 serialization + migration + group pruning. `test_store_v2.py`; update the version assertions listed in §12.2.
5. `components/group_panel.py`, `components/group_dialog.py`; replace the placeholder in `strategy_view.py` (one pre-declared hook: `build_group_panel(state)`; coordinated with A).
6. `test_group_panel.py`.

**Gate B:** select 2 legs → create Diagonal → total equals −2,650 (or −2,139 with roll 511); CSP collateral correct; covered call with stock; group persists across restart; warnings render; delete/prune safe.

### 13.3 Workstream C — IB Web API integration (`t_7c1db41c`)

1. `market/port.py`, `market/errors.py`, `market/config.py` (+ `test_market_config.py`).
2. `market/transport.py` (token bucket, TLS, retries) + `test_transport.py`.
3. `market/decode.py` + `test_decode.py`.
4. `market/contracts.py` (resolver + cache) + fixtures for the chain.
5. `market/ib_adapter.py` + `market/fixtures.py` + `test_ib_adapter.py`.
6. `market/service.py` + `test_live_service.py`.
7. `app_state.py`: `apply_market_update` must already exist from A; C only calls it through the sink adapter in `main.py` (an `AppStateSink` wrapper implementing `MarketSink`, owned by C).
8. `components/ib_status_dialog.py`; toolbar/banner hookup (one line in `strategy_view.py`, coordinated with A).
9. `main.py` wiring + `.gitignore`; `tests/fixtures/ib/demo.json`.
10. Manual: `IB_MODE=fixture .venv/bin/flet run --web -p 8550 src/main.py` → marks move per `advance`; then real gateway smoke test (documented, not automated).

**Gate C:** fixture mode populates rows and moves P/L; real CPGW (if available) reaches `LIVE`; 401 shows the login banner; 429 cools down; kill the gateway → offline banner + cached values; no secret in logs/UI; pytest offline green.

### 13.4 Parallel-work collision protocol

Three coder cards may run concurrently in the same directory. To avoid overwriting each other:

| File | Single owner | Integration contract |
|---|---|---|
| `models.py` | **A** | A lands `MarketState`/`StockLeg`/`StrategyGroup` + `Leg.market` first (step 1) and comments the commit hash on B/C cards; B/C import them |
| `app_state.py` | **A** | A lands selection + `apply_market_update` + `class AppState(GroupsMixin)`; B’s group methods arrive via `groups_state.py`, so no B edit to this file |
| `groups_state.py`, `strategies.py`, `pnl.py`, `store.py` | **B** | A/C import only |
| `strategy_view.py` | **A** | B/C change only pre-declared hook points: `build_group_panel(state)` and `open_ib_status_dialog(page, service)` |
| `app.py` | **A** | others do not touch |
| `main.py`, `.gitignore` | **C** | others do not touch |
| `conftest.py` | **A** | additive fixtures only; announce in the card comment |

If a contract in §3.4 must change, comment on the owning card and update this spec before coding. Do not “fix” another owner’s file silently.

### 13.5 Definition of done (all cards)

- `cd /home/xavier/projects/option-dboard-2 && .venv/bin/python -m pytest -q` → all tests pass (≥412 + new ones), no network.
- `IB_MODE=fixture .venv/bin/python scripts/verify_ui_smoke.py` (or the new equivalent) passes.
- Manual run of the affected view on `flet run` (desktop) or `--web` with fixture mode; no exceptions in the terminal.
- Only the card’s owned files are modified (verified with `git diff --stat`).
- Commit with a scoped message (`feat(strategies): …`), as instructed on the root card.

### 13.6 Suggested commit sequence

1. `docs: add options strategy dashboard architecture and IB brief`
2. `feat(legs): normalized OptionLeg projection`
3. `feat(store): v2 with strategy groups and market cache`
4. `feat(pnl): live valuation + group P/L`
5. `feat(strategies): templates, validation, group panel`
6. `feat(ui): contract table with checkbox selection`
7. `feat(ib): REST adapter, refresh service, fixture mode`
8. `test: acceptance matrix for grouping/P&L/live data`

---

## 14. Risks and mitigations

| # | Risk | Impact | Mitigation |
|---|---|---|---|
| 1 | CPGW login is manual and daily | live data stops | `AUTH_REQUIRED` state + login button; never auto-retry 401; clear banner; documented in README |
| 2 | No market-data subscription for some contracts | marks missing | `6509` → `NO_SUB` badge; intrinsic/cached fallback; group basis downgraded; never present as live |
| 3 | 10 req/s + 429 penalty box | throttling/blocking | single token bucket (9/s), batching, resolution budget, 429 cooldown, no parallel callers |
| 4 | Pre-flight snapshot returns no data | first tick looks empty | explicit pre-flight tracking per conid/field set; UI shows “waiting for first quote” rather than zeros |
| 5 | OCC→conid needs 3 sequential calls | slow start with many legs | persistent cache, budget 5/tick, row badges, progressive fill |
| 6 | `qty` is shares, not contracts | 100× P/L error | stated formula + anti-pattern note + golden row tests (row 7 = +51.00) |
| 7 | Multiplier ≠ 100 (adjusted/index) | wrong P/L | multiplier from contract info, stored in `MarketState`, never hard-coded |
| 8 | Flet row rebind on every tick | scroll jumps | in-place text updates for ticks; rebind only on structural change |
| 9 | Rebuilding the group panel on tick loses focus/expansion | UX annoyance | update totals in place; keep expansion state in `AppState` (`expanded_group_ids`) |
| 10 | Workbook import invalidates groups | dangling references | confirm replaces groups; store prunes dangling ids with warning |
| 11 | Parallel cards editing shared files | lost work | §13.4 ownership map + integration signatures |
| 12 | Float money drift | cent-level display noise | no intermediate rounding; display round-half-up via `format_cell`; tests use 1e-9 |
| 13 | Self-signed TLS | all calls fail | CA trust path first; loopback-only insecure escape hatch with permanent warning |
| 14 | Packaged app has no env vars | live mode unexpectedly off | `.env`/`data/ib_config.json` support; IB dialog shows why; app still starts |
| 15 | Fixture data mistaken for live | wrong decisions | `Src=FIX` badge + “fixture data (no live IB)” banner whenever mode=fixture |

---

## 15. Appendices

### 15.1 IBKR field map used by the adapter

| Field | Meaning | Used as |
|---|---|---|
| `31` | last | fallback V; price-change base |
| `82`/`83` | change / change % | table “Chg” (existing grid column O) |
| `84`/`86` | bid / ask | mid fallback; table columns |
| `85`/`88` | ask size / bid size | table (optional) |
| `87` | volume (formatted) | optional |
| `7635` | mark (IB rule: ask if ask<last; bid if bid>last; else last) | **default V** |
| `7633` | implied vol % | IV column |
| `7308`/`7309`/`7310`/`7311` | delta/gamma/theta/vega | greeks + existing Δ/Θ columns |
| `7638` | open interest | optional |
| `6509` | market-data availability code | quality/basis/flags |
| `6119` | server id | diagnostics only |
| `_updated` | epoch ms | `as_of` |
| `6457` | underlying conid | underlying quote target |
| `55` | symbol | diagnostics |
| `6070` | secType | underlying vs option guard |

### 15.2 OCC ↔ conid chain (adapter checklist)

1. `parse(osi)` → root / expiry / right / strike (`symbology.py`).
2. `GET /iserver/secdef/search?symbol=<root>&secType=STK` → stock conid + verify an `OPT` section contains month `MMMYY`.
3. `GET /iserver/secdef/strikes?conid=<stock>&secType=OPT&month=<MMMYY>&exchange=SMART` → verify the strike exists for the right.
4. `GET /iserver/secdef/info?...&strike=<K>&right=<C|P>` → filter `maturityDate == YYYYMMDD`; take `conid`, `multiplier`.
5. Cache `{osi: {conid, multiplier, underlying_conid}}`; on any mismatch (strike/right/maturity) raise `IB_CONTRACT_UNRESOLVED` rather than guessing.
6. Reverse validation when needed: `GET /iserver/contract/{conid}/info` → trim `local_symbol` to 21 chars and feed `symbology.parse`.

### 15.3 Fixture file inventory (`tests/fixtures/ib/`)

| File | Contents |
|---|---|
| `status_ok.json` | `{authenticated:true, connected:true, established:true, competing:false}` |
| `status_anon.json` | `{authenticated:false, connected:false}` |
| `accounts.json` | `{accounts:["DU1234567"], selectedAccount:"DU1234567"}` |
| `search_amd.json` | stock + OPT months (JUL22, OCT22) |
| `strikes_amd_jul22.json` | calls/puts incl. 85 |
| `info_amd_jul22_85c.json` | `[{conid:730679583, maturityDate:"20220715", multiplier:"100", strike:85, right:"C"}]` |
| `snapshot_preflight.json` | `[{conid:730679583},{conid:733773440}]` |
| `snapshot_data.json` | `_updated`, `31/84/85/86/88/7635/6509` incl. `C` prefix and comma sizes |
| `snapshot_no_sub.json` | `6509: "N"`, no prices |
| `error_429.json` / `error_401.json` | error bodies |
| `positions_du1234567.json` | `{conid, contractDesc, position:-100, avgPrice:1.02, mktPrice:0.51}` |
| `demo.json` | fixture-mode file for the app (§8.8) |

### 15.4 Glossary

- **Leg** — one persisted Excel row (`models.Leg`): symbol, signed share quantity, entry price, quote blobs.
- **OptionLeg** — normalized read-only projection (contracts + side + multiplier + valuation) consumed by UI/grouping/P&L.
- **Block (`PositionBlock`)** — the workbook’s existing strategy grouping (row range + capital + roll ledger). Unchanged.
- **StrategyGroup** — user-created, selection-based grouping of legs (new). Independent of blocks; may mirror one.
- **Basis** — how trustworthy a group’s P/L is: `LIVE`, `MIXED`, `INDICATIVE`.
- **Valuation** — per-leg source of the current option value: `LIVE`/`DELAYED`/`FROZEN`/`CACHED`/`INTRINSIC`/`ENTRY`/`UNRESOLVED`.
- **conid** — IBKR’s numeric contract identifier; required for every quote.
- **CPGW** — Client Portal Gateway, the local HTTPS gateway (`https://localhost:5000/v1/api`).

### 15.5 Acceptance checklist (paste into each implementation card)

- [ ] `OptionLeg` invariants hold; row 7 → +51.00, row 8 → −2,701.00, rows 11–13 → −425.00.
- [ ] `/strategies` renders one row per leg with a working checkbox; grouped legs are disabled and badged.
- [ ] Creating a Diagonal from rows 7+8 with realised P/L 511 shows −2,139.00.
- [ ] CSP shows collateral/max loss/break-even; covered call shows coverage and uses the stock P/L.
- [ ] Groups persist in store v2 and survive restart; v1 stores still load without rewrite.
- [ ] Fixture mode moves marks and updates P/L in place without rebinding rows.
- [ ] 401 → login banner; 429 → cooldown; gateway down → cached values + offline banner.
- [ ] No secret appears in UI, logs, store, or git; pytest passes offline; `git diff --stat` only touches owned files.
