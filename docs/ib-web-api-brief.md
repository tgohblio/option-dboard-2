# Interactive Brokers Web API — Live Option Data Access Brief

**Audience:** Software Architect (feeds `t_07c378a9` spec, `t_7c1db41c` adapter implementation)
**Task:** `t_0a0d1a53`  **Date:** 2026-11-28  **API version:** Web API v1 (`/v1/api`)
**Source of truth:** https://www.interactivebrokers.com/docs/web-api/api-reference/ — clean Markdown for any page by appending `.md`; full index at https://interactivebrokers.com/docs/llms.txt
**Status:** Final — implementable without re-research

---

## 1. Executive recommendation

Use a **server-side adapter in the existing Node backend** (`server.js` + a new `src/ib/*` module) that talks to the IBKR **Client Portal Gateway (CPGW)** at `https://localhost:5000/v1/api` for a single-user local dashboard, with a clean seam to swap in **OAuth 2.0** (`https://api.ibkr.com/v1/api`) later for hosted/multi-user use. The browser must **never** call IBKR directly — the gateway uses a self-signed cert, binds to the local machine, and requires session cookies/tokens that must not reach the client.

Data flow (one-way, pull + optional push):

```
Browser (Flet/vanilla UI)
   │  GET /api/v1/quotes?symbols=TSLA261026C00250000,...
   ▼
Node adapter  ── resolves OCC → conid (cached) ──▶ IBKR /iserver/secdef/*
   │                                              │
   │  GET /iserver/marketdata/snapshot?conids=..&fields=..
   ◀──────────────────────────────────────────────┘
   │  normalize → OptionLeg[] → JSON  (no secrets, no tokens)
   ▼
UI table + P/L service (live mark replaces the current intrinsic-value approximation)
```

**Recommended endpoints (minimum set):**

| Purpose | Endpoint | Notes |
|---|---|---|
| Session check | `POST /iserver/auth/status` | `authenticated`, `connected`, `competing` |
| Keepalive | `POST /tickle` | ~every 60 s; returns `session` cookie value |
| Brokerage init | `POST /iserver/auth/ssodh/init` | body `{"publish":true,"compete":true}` |
| Accounts pre-flight | `GET /iserver/accounts` | **must** precede snapshot |
| OCC → conid | `GET /iserver/secdef/search`, `/strikes`, `/info` | sequential; cache result |
| conid → OCC | `GET /iserver/contract/{conid}/info` | returns `local_symbol` (OCC), `right`, `strike`, `multiplier` |
| Quotes | `GET /iserver/marketdata/snapshot` | pre-flight first call returns conids only |
| Position qty/avgPrice | `GET /portfolio/{accountId}/positions/{pageId}` | 100/page |
| Streaming (optional) | `wss://localhost:5000/v1/api/ws` | topic `smd`; resubscribe ≤10 min |

---

## 2. Authentication and session handling

### 2.1 Two-tier session model
IBKR separates an outer **read-only session** (required for any Web API request; permits non-`/iserver` endpoints) from the **brokerage session** required for all `/iserver/*` calls (market data, trading). One IB username may hold only **one** brokerage session at a time across TWS / Client Portal / Web API. Source: [Session Authentication](https://www.interactivebrokers.com/docs/web-api/authentication/sessions).

### 2.2 Option A — Client Portal Gateway (recommended for this local dashboard)
- Download `clientportal.gw`, run `bin/run.sh root/conf.yaml`, open `https://localhost:5000` in a browser on the **same machine** and log in (2FA as required). API calls must originate from that same machine.
- Gateway ships a **self-signed/invalid cert**. Preferred fix: generate a local cert (IBKR documents replacing `root` cert + `sslCert`/`sslPwd` in `conf.yaml`) and trust it via `NODE_EXTRA_CA_CERTS` / a scoped `ca` option on `https.request`, so TLS verification stays enabled. Only as a last resort, disable verification **for the localhost gateway host only** (never globally) and document why in a code comment. IBKR does not support automated CPGW login, and re-login is required **daily**. Sources: [Installation & Authentication](https://www.interactivebrokers.com/docs/web-api/authentication/cpgw/installation-authentication), [CPGW FAQ](https://www.interactivebrokers.com/docs/web-api/authentication/cpgw/client-portal-gateway-faq), [Introduction](https://www.interactivebrokers.com/docs/web-api/v1/endpoints/introduction).
- Initialize the brokerage session once after login: `POST /iserver/auth/ssodh/init` with `{"publish":true,"compete":true}` (`compete:true` takes over a session held elsewhere; use with care). Response: `{"authenticated":true,"established":true,"connected":true,"competing":false,...}`. Source: [Initialize Brokerage Session](https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-session/initialize-session).
- All requests carry `Authorization: Bearer <SSO bearer token>` per the API reference; the CPGW injects most headers/cookies itself. Required headers: `Host: api.ibkr.com`, `User-Agent`, `Accept: */*`, `Connection: keep-alive`; POST needs `Content-Length` (411 otherwise).

### 2.3 Option B — OAuth 2.0 (production / hosted path)
- `private_key_jwt` client auth only (RFC 7521/7523): register app with IBKR, supply public key(s); client signs an RS256 JWT `client_assertion` with its RSA private key. Source: [Introduction](https://www.interactivebrokers.com/docs/web-api/).
- Flow: `POST /oauth2/api/v1/token` (grant `client_credentials`, required scope includes `sso-sessions.write`) → `POST {gatewayUrl}/api/v1/sso-sessions` with `Content-Type: application/jwt`, `Authorization: Bearer <access_token>`, JWT claims `{ip, credential, iss: clientId, exp: now+86400, iat: now}` and header `{alg:RS256,typ:JWT,kid:clientKeyId}` → response `access_token` (SSO session bearer token) → `POST /iserver/auth/ssodh/init`. Sources: [Bearer Token](https://www.interactivebrokers.com/docs/web-api/authentication/oauth-2/bearer-token), [Authenticated Requests](https://www.interactivebrokers.com/docs/web-api/authentication/oauth-2/authenticated-requests), [Developer Tool Kit](https://www.interactivebrokers.com/docs/web-api/account-management/resources/developer-tool-kit).
- OAuth 1.0a is legacy and uses `oauth_token` query param instead of bearer; new work should use OAuth 2.0.

### 2.4 Keepalive / expiry
- `POST /tickle` ~**every 60 s** (1 req/s limit). Response includes `session` (used as the WebSocket cookie), `ssoExpires` (ms), and `iserver.authStatus`.
- Session times out after ~**5 minutes** idle; authenticated up to **24 h**, reset at midnight New York/Zug/Hong Kong; maintenance may disconnect earlier. If `connected:true, authenticated:false`, re-run `ssodh/init`. Sources: [Ping the server](https://www.interactivebrokers.com/docs/web-api/v1/endpoints/session/ping-the-server.md), [Auth FAQ](https://www.interactivebrokers.com/docs/web-api/authentication/faq).

---

## 3. Contract identification — OCC symbol ↔ conid

The snapshot endpoint accepts **numeric conids only** (comma-separated); it does **not** accept OCC symbols. The project's canonical input (`TSLA261026C00250000`, parsed by `src/parsing/contract-parser.js`) must therefore be resolved to an IB conid and cached. The `conidex` compound form is for **combo orders**, not for quotes.

### 3.1 OCC → conid (required sequential chain)
Source: [Finding Options Chains](https://www.interactivebrokers.com/docs/web-api/trading/instrument-discovery/finding-options-chains), [Search Contract by Symbol](https://www.interactivebrokers.com/docs/web-api/v1/endpoints/contract/search-contract-by-symbol), [ strikes](https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-contracts/get-contract-strikes), [info](https://www.interactivebrokers.com/docs/web-api/v1/endpoints/contract/search-sec-def-information-by-conid).

```
1) GET /iserver/secdef/search?symbol=TSLA&secType=STK
   → [{"conid":"265598", ..., "sections":[{"secType":"STK"},
       {"secType":"OPT","months":"OCT24;...;OCT26;..."}]}]
   Pick the US/USD listing (filter by description/primary exchange).

2) GET /iserver/secdef/strikes?conid=265598&secType=OPT&month=OCT26&exchange=SMART
   → {"call":[... ,250.0,...],"put":[...]}   // validate strike exists

3) GET /iserver/secdef/info?conid=265598&secType=OPT&month=OCT26&strike=250&right=C&exchange=SMART
   → [{"conid":<option conid>,"symbol":"TSLA","right":"C","strike":250,
        "maturityDate":"20261026","multiplier":"100","tradingClass":"TSLA",...}]
```

Note: `month` is `MMMYY` (e.g. `OCT26`), derived from the OCC `YYMMDD`; weeklies may produce several records for one month — filter by exact `maturityDate` (YYYYMMDD). Step 2 can be skipped if you pass `strike` and `right` straight to `/info`, but IBKR documents the full chain as mandatory for derivative discovery. **Cache `OCC → {conid, multiplier, exchange}`** permanently (conids are stable per contract); invalidate only on contract changes/corporate actions.

### 3.2 conid → OCC (validation / reverse mapping)
`GET /iserver/contract/{conid}/info` returns the richest contract record and is the best single-contract validator:
```json
{ "con_id": 685302909, "symbol": "IBM", "instrument_type": "OPT",
  "local_symbol": "IBM   240315C00187500", "maturity_date": "20240315",
  "expiry_full": "20240315", "right": "CALL", "strike": "187.5",
  "multiplier": "100", "underlying_con_id": 8314, "currency": "USD",
  "trading_class": "IBM", "valid_exchanges": "SMART,AMEX,...",
  "text": "MAR 15 '24 187.5 Call" }
```
`local_symbol` is the **OCC fixed-width (21-char) form** — feed it to the existing `parseOCCSymbol` after trimming. Source: [General Instrument Information](https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-contracts/get-instrument-info).

---

## 4. Market data retrieval

### 4.1 Snapshot (recommended primary path)
`GET /iserver/marketdata/snapshot?conids=<comma list>&fields=<comma list>`

**Mandatory pre-conditions:** `/iserver/accounts` must have been called; for derivatives `/iserver/secdef/search` must have been called first. **First request per conid is a pre-flight** and returns only the conid(s) — no prices. Subsequent requests return values, including fields not repeated in later calls. Snapshot data is **not cached**; it is pulled from the live stream opened by pre-flight. Sources: [Live Market Data Snapshot (reference)](https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-market-data/get-md-snapshot), [Top-of-Book Snapshots](https://www.interactivebrokers.com/docs/web-api/trading/market-data/top-of-book-snapshots), [Obtaining Market Data](https://www.interactivebrokers.com/docs/web-api/api/web-api/obtaining-market-data).

**Limits:** ≤**100 conids** and ≤**50 fields** per query (changelog 2025-12-10). Batch all dashboard legs into one request; chunk if >100.

**Recommended `fields` (19 of the 50 budget):**
`31,84,85,86,88,7635,7633,7308,7309,7310,7311,7638,82,83,70,71,87,6509,6119`

| Field | Meaning | Used for |
|---|---|---|
| `31` | Last price (may be prefixed `C`=prev close, `H`=halted) | last / fallback mark |
| `84` | Bid price | bid |
| `85` | Ask size | ask size |
| `86` | Ask price | ask |
| `88` | Bid size | bid size |
| `7635` | **Mark** — ask if ask < last; bid if bid > last; else last | **P/L mark** |
| `7633` | Implied Vol % for the specific strike | optional column |
| `7308/7309/7310/7311` | Delta / Gamma / Theta / Vega | optional Greeks |
| `7638` | Option open interest | optional column |
| `82/83` | Change / Change % | optional column |
| `70/71` | Day high / low | optional column |
| `87` | Volume (formatted `K`/`M`; use `7762` for raw) | optional column |
| `6509` | Market Data Availability (see 6.2) | freshness / quality flag |
| `6119` | server_id marker | diagnostics |

Also available: `55` symbol, `201` right, `6004` exchange, `6008` conid, `6070` secType, `6073` regular expiry, `6457` underlying conid, `7292`/`7921` cost basis, `74` avg price, `73` market value, `75` unrealized PnL, `78/7920` daily PnL, `79` realized PnL. Full table: [Market Data Fields](https://www.interactivebrokers.com/docs/web-api/v1/endpoints/market-data/market-data-fields.md).

**Sample request**
```http
GET /v1/api/iserver/marketdata/snapshot?conids=730679583,733773440&fields=31,84,85,86,88,7635,6509
Authorization: Bearer <sso-bearer-token>
```

**Sample pre-flight response** (no data yet):
```json
[ {"conid": 730679583, "conidEx": "730679583"},
  {"conid": 733773440, "conidEx": "733773440"} ]
```

**Sample data response:**
```json
[ {
  "_updated": 1712596911593,
  "conid": 730679583, "conidEx": "730679583",
  "server_id": "q1", "6119": "q1", "6509": "RpB",
  "31": "193.18", "84": "193.06", "85": "600",
  "86": "193.14", "88": "1,300", "7635": "193.10"
} ]
```
All values are **strings**; sizes may contain thousands separators; `_updated` is a 13-digit epoch-ms timestamp. Missing fields are normal — treat as `null`.

### 4.2 Streaming (optional Phase 2)
Source: [Streaming Market Data](https://www.interactivebrokers.com/docs/web-api/ws/streaming-data), [Streaming Top-of-Book](https://www.interactivebrokers.com/docs/web-api/trading/market-data/streaming-top-of-book-data.md), [Connection Guide](https://www.interactivebrokers.com/docs/web-api/ws/connection-guide).

- URL: `wss://localhost:5000/v1/api/ws` (CPGW) or `wss://api.ibkr.com/v1/api/ws` (OAuth; add `?bearer_token=...` / `?oauth_token=...`).
- Cookie from `/tickle`: `api={"<session value>"}`; header `User-Agent` required. Wait for topic `sts` before subscribing.
- Subscribe: `smd+<conid>+{"fields":["31","84","85","86","88","7635"]}` (field tags as JSON strings). Unsubscribe: `umd+<conid>+{}`.
- Messages carry `topic:"smd+<conid>"` plus the same field map as snapshot.
- **Streams terminate after 10–15 minutes** (docs conflict: 10 min in one page, 15 in another) — resubscribe every ≤10 min. Concurrent streams limited by the account's Market Data Lines. Brokerage session required for `smd`.
- Recommendation: start with snapshot polling every 5–10 s (well under 10 req/s); add WebSocket only if latency demands it.

### 4.3 Quantity / entry price (not part of a quote)
Quote snapshots give **bid/ask size**, not your position size. Get `quantity` and `avgPrice` (premium) from `GET /portfolio/{accountId}/positions/{pageId}` (100/page; call `/portfolio/accounts` first): `{conid, contractDesc (OCC local symbol), position, avgPrice, avgCost, mktPrice, unrealizedPnl, expiry, putOrCall, strike, ...}`. For a manually entered watchlist, quantity/side/premium stay user-supplied in the existing position model. Source: [Positions](https://www.interactivebrokers.com/docs/web-api/v1/endpoints/portfolio/positions.md).

---

## 5. Mapping to the normalized OptionLeg model

The project already has schemas in `SPEC.md` §5.1–5.2 and `docs/options-symbology-and-pl-brief.md`. Extend the existing position/leg shape — do **not** invent a parallel model.

| Normalized field (existing project) | Source | Derivation |
|---|---|---|
| `symbol` | user input / `contractDesc` / `local_symbol` | OCC compact `TSLA261026C00250000` (strip `O:`, trim fixed-width) |
| `parsed.ticker`, `.expiry`, `.right`, `.strike` | `parseOCCSymbol(symbol)` | existing `src/parsing/contract-parser.js`; `right` → `CALL`/`PUT` |
| `conid` (new) | `/iserver/secdef/info` or `/contract/{conid}/info` | cached mapping; required for every quote call |
| `multiplier` (default 100) | `secdef/info.multiplier` / `contract/{conid}/info.multiplier` | override default — index/mini/adjusted contracts differ |
| `side` (`LONG`/`SHORT`) | user entry or position sign | IB does not return side in a quote |
| `quantity` | user entry or `portfolio.positions[].position` | integer contracts |
| `premium` | user entry or `portfolio.positions[].avgPrice` | per share |
| `underlyingPrice` | snapshot of **underlying conid** field `31` | optional; mark-based P/L does not require it |
| `bid` / `ask` | `84` / `86` | parse string → number (strip commas) |
| `bidSize` / `askSize` | `88` / `85` | parse string → number |
| `last` | `31` | strip `C`/`H` prefixes before parse |
| `mark` (new) | `7635`; fallback `(bid+ask)/2` → `last` | preferred current value for P/L |
| `dataQuality` (new) | `6509` + `_updated` | see §6.2; drives stale indicator |
| `asOf` | `_updated` | ISO from epoch-ms |
| `greeks` / `iv` / `openInterest` | `7308..7311`, `7633`, `7638` | optional |

**P/L upgrade:** existing `pl-calculator.js` uses intrinsic value as a documented v1 approximation. With live data, set `currentValuePerShare = mark` (or midpoint/last fallback) and keep the same formulas:
```
pnlPerShare = (currentValuePerShare - premium) * (side === 'LONG' ? 1 : -1)
pnlTotal    = pnlPerShare * multiplier * quantity
entryValue  = premium * multiplier * quantity
markValue   = currentValuePerShare * multiplier * quantity
```
Group sum = Σ `pnlTotal` over selected legs (unchanged from `t_92df82a1` strategy templates). Keep intrinsic-value mode as an explicit fallback when no quote is available.

---

## 6. Rate limits, errors, CORS and credentials

### 6.1 Rate limits (hard limits, not guidance)
- **Global: 10 requests/second per authenticated username** (CPGW also capped at 10/s). Staging docs quote 50/s globally — treat **10/s as production truth**. Source: [Pacing Limitations](https://www.interactivebrokers.com/docs/web-api/trading/usage-and-availability/pacing-limitations.md).
- Specific: snapshot 10/s; `/tickle` 1/s; `/sso/validate` 1/min; `/iserver/orders`, `/trades`, `/portfolio/*` 1/5 s; history 10/s or 50/min.
- Exceeding a limit → **HTTP 429**; violating IP goes to a **10-minute penalty box**; repeat violators may be **permanently blocked**. Implement a single server-side token-bucket limiter and exponential backoff; never let browser tabs each hit IB independently.
- Batch ≤100 conids per snapshot call; chunk larger watchlists with ≥100 ms spacing.

### 6.2 Errors and data-quality flags
- Gateway/transport: `400 BadRequest` (malformed JSON / wrong types), `401 Unauthorized` (missing/invalid token — also the normal "not logged in" symptom), `429`, `500 Internal Server Error`, `503 Service Unavailable` (IBKR aborts requests >10 s). Error bodies commonly `{status, error, message}` or `{error, statusCode}`.
- Application-level errors may arrive with **HTTP 200** — inspect response body, not just status ([Error Handling](https://www.interactivebrokers.com/docs/web-api/account-management/resources/sample-responses/error-handling), [Order Error Details](https://www.interactivebrokers.com/docs/web-api/trading/orders/order-error-details)).
- Field `6509` is a 3-char availability code: char1 `R`=realtime, `D`=delayed (15–20 min), `Z`=frozen, `Y`=frozen-delayed, `N`=**not subscribed**, `i`=incomplete, `v`=VDR exempt; char2 `P`=snapshot / `p`=consolidated; char3 `B`=book. Map `N`/`D`/`Z` to a visible "delayed/stale/no subscription" badge and suppress P/L claims from frozen data.
- Never surface tokens, cookies, or IBKR error internals to the browser; map to the project's existing `{ok:false, error:{code,status,message,details}}` envelope.

### 6.3 CORS / proxy
- IBKR docs require all calls on the machine running CPGW and over HTTPS; the gateway cert is self-signed and browsers flag it. There is no documented browser CORS grant. **Conclusion: a same-origin Node proxy is mandatory** — the existing `server.js` static/API server is the natural place. The UI calls only `/api/v1/*` on the Node server; Node holds the TLS exception and session token.
- Treat `IBKR_*` config as **server-only** (same discipline as `.env` gitignore). Never embed bearer tokens in frontend JS, query strings visible to logs, or error messages.

### 6.4 Credential storage
- Extend `.env.example` with (all server-side, gitignored):
  `IBKR_BASE_URL=https://localhost:5000/v1/api`, `IBKR_MODE=cpgw|oauth2`, `IBKR_BEARER_TOKEN=...` (CPGW session token, rotated on daily login), `IBKR_CLIENT_ID`, `IBKR_KEY_ID`, `IBKR_PRIVATE_KEY_PATH`, `IBKR_ACCOUNT_ID`, `IBKR_CA_CERT_PATH=<path to trusted local gateway cert>`. Keep TLS verification on; do not add a global "disable verification" flag.
- For OAuth 2.0 store the RSA private key in a file/secret manager with `0600` perms, never in source control; cache access/SSO bearer tokens in memory with expiry; refresh via the documented flow rather than persisting long-lived tokens.
- Use a paper account first: live login enables real order endpoints.

---

## 7. Implementation risks

| # | Risk | Mitigation |
|---|---|---|
| 1 | CPGW login is **manual and daily**; IBKR does not support automating it | Treat "session expired" as a first-class UI state with a clear re-login instruction; never silently retry forever |
| 2 | First snapshot returns **no data** (pre-flight) | Adapter must issue the pre-flight once per conid/field-set at startup, ignore that response, then poll |
| 3 | Real-time option data requires **market-data subscriptions/entitlements** | Check `6509`; degrade to last/frozen with explicit stale badge; do not present `N` data as live |
| 4 | 100-conid / 50-field cap; 10 req/s ceiling; 429 penalty box | Batch, chunk, token-bucket, backoff; one IBKR client instance for the whole process |
| 5 | WebSocket streams die in 10–15 min; limited Market Data Lines | Phase 2 only; resubscribe timer ≤10 min; cap subscriptions |
| 6 | **No direct OCC → conid lookup**; requires sequential chain calls | Persistent OCC→conid cache; resolve once at add-position time; use `/contract/{conid}/info` to verify |
| 7 | Values are strings with `K/M`, thousands separators, `C`/`H` prefixes | Strict parser; return `null` on unparseable; never `parseFloat` blindly |
| 8 | Multiplier not always 100 (index/mini/adjusted) | Read `multiplier` from secdef/contract info; never hard-code in P/L |
| 9 | One brokerage session per username; `compete:true` can log TWS out | Make `compete` configurable, default `false`; surface `competing` state |
| 10 | Self-signed TLS on the local gateway | Generate/trust a local gateway CA (`NODE_EXTRA_CA_CERTS` / scoped `ca`) and keep verification on; only scoped localhost bypass if unavoidable |
| 11 | Field `7635` mark follows IBKR's last/bid/ask rule, not midpoint | Document definition in UI tooltip; expose fallback choice in config |
| 12 | Docs inconsistency (global 10/s vs 50/s; stream 10 vs 15 min) | Conservative values used above; re-check changelog on upgrade |

---

## 8. Concrete engineering checklist (for `t_7c1db41c`)

1. `src/ib/ib-client.js` — `request(method, path, params)` with base URL from env, bearer header, `User-Agent`, TLS exception for CPGW, central error mapping, token-bucket (10/s), 429 backoff.
2. `src/ib/session.js` — `status()` → `auth/status`; `ensureSession()` → `ssodh/init`; `keepalive()` → `tickle` every 60 s; reconnect/re-init on `authenticated:false`.
3. `src/ib/contract-resolver.js` — `resolve(conidByOcc)` implementing §3.1 chain + in-memory/disk cache + `reverseLookup(conid)` via `/contract/{conid}/info`.
4. `src/ib/quote-service.js` — pre-flight per conid set, batched snapshot polling, field decoding (§4.1), `6509` quality flag, `asOf` from `_updated`, injectable `fetch` for tests.
5. `src/ib/normalize.js` — map snapshot + contract info + position data → OptionLeg extension (§5); pure function, unit-tested against fixtures from `data/otptracker_fixtures.json`.
6. Wire `GET /api/v1/quotes` into `src/transport/api.js`; UI polls it (or receives SSE) and feeds `pl-calculator.js` with `mark` as `currentValuePerShare`.
7. Tests: mock `ib-client.request` — cover pre-flight-then-data, 100-conid chunking, 429 retry, `6509:N`, missing fields, OCC round-trip, `C`-prefixed last, comma sizes.
8. Config: extend `.env.example`; document CPGW daily login and paper-account setup in README.

---

## 9. References (all authoritative, accessed 2026-11-28)

- API reference & clean Markdown: https://www.interactivebrokers.com/docs/web-api/api-reference/ · https://interactivebrokers.com/docs/llms.txt
- Snapshot: https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-market-data/get-md-snapshot
- Fields: https://www.interactivebrokers.com/docs/web-api/v1/endpoints/market-data/market-data-fields.md
- Chains: https://www.interactivebrokers.com/docs/web-api/trading/instrument-discovery/finding-options-chains
- Contract info: https://www.interactivebrokers.com/docs/web-api/api-reference/trading/trading-contracts/get-instrument-info
- Session/auth: https://www.interactivebrokers.com/docs/web-api/authentication/sessions · .../authentication/faq · .../v1/endpoints/session/ping-the-server.md · .../api-reference/trading/trading-session/initialize-session
- OAuth 2.0: https://www.interactivebrokers.com/docs/web-api/authentication/oauth-2/bearer-token · .../oauth-2/authenticated-requests
- Gateway: https://www.interactivebrokers.com/docs/web-api/authentication/cpgw/client-portal-gateway-faq · .../cpgw/installation-authentication
- Pacing: https://www.interactivebrokers.com/docs/web-api/trading/usage-and-availability/pacing-limitations.md
- Streaming: https://www.interactivebrokers.com/docs/web-api/ws/streaming-data · .../ws/connection-guide · .../trading/market-data/streaming-top-of-book-data.md
- Positions: https://www.interactivebrokers.com/docs/web-api/v1/endpoints/portfolio/positions.md
- Errors: https://www.interactivebrokers.com/docs/web-api/account-management/resources/sample-responses/error-handling
