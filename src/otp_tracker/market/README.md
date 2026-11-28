# Live IB data (market package)

Implements architecture spec §8/§9: IBKR Client Portal Gateway REST polling that
feeds `AppState.apply_market_update` through `main.AppStateSink`. Framework-free
by design — no `flet`, no `app_state` imports — so every path is testable offline.

## Modules

| Module | Responsibility |
|---|---|
| `config.py` | `IbConfig`, `load_config`: env > `.env` > `data/ib_config.json` > defaults, clamping, TLS guard, token redaction |
| `errors.py` | `IbError` taxonomy (`IB_*` codes), HTTP mapping, secret redaction |
| `transport.py` | the only socket opener: query building, headers, 9 req/s token bucket, 429 cooldown, one retry on timeout/5xx, JSON decode, TLS policy |
| `decode.py` | field IDs -> typed values, mark/midpoint/last fallback, `6509` quality, `_updated`, intrinsic/DTE/EV |
| `contracts.py` | OCC -> conid chain (`secdef/search` -> `strikes` -> `info`) + 30-day JSON cache |
| `ib_adapter.py` | `IbRestAdapter`: auth, `ssodh/init`, `/tickle`, accounts pre-flight, chunked snapshots with pre-flight, positions |
| `fixtures.py` | `FixtureAdapter` (offline, animated marks) and `NullAdapter` (`off`) |
| `service.py` | `LiveDataService`: async loop, cadence + jitter, auth gate, resolution budget, staleness, status |

## Modes

| `IB_MODE` | Behaviour |
|---|---|
| `cpgw` | Real gateway at `IB_BASE_URL` (default `https://localhost:5000/v1/api`) |
| `fixture` | Recorded feed from `IB_FIXTURE_PATH`, no network; optional `advance` moves marks per tick |
| `off` | No calls; the UI keeps showing cached/intrinsic values |
| `oauth2` | Reserved; `load_config` raises `OAUTH_NOT_IMPLEMENTED` and the app runs `off` |

## Fixture run (offline)

```bash
cd /home/xavier/projects/option-dboard-2
IB_MODE=fixture .venv/bin/flet run --web -p 8550 src/main.py
```

`tests/fixtures/ib/demo.json` covers all seven seeded contracts; row 7's mark
animates `0.51 -> 0.62 -> 0.47` (P/L `51 -> 40 -> 55`) and QQQ's puts move the
same way, so `/strategies` shows live-looking updates without a gateway.

## Real gateway smoke (manual, not automated)

1. Install and start the Client Portal Gateway on this machine, then log in at
   `https://localhost:5000` (2FA). The login is daily and cannot be automated.
2. Trust the gateway certificate: point `IB_CA_CERT_PATH` at its PEM, or — only
   for `localhost` — set `IB_ALLOW_INSECURE_LOCALHOST=true` (amber TLS warning
   stays visible in the IB dialog).
3. `IB_MODE=cpgw IB_ACCOUNT_ID=DU1234567 .venv/bin/flet run --web -p 8550 src/main.py`
4. Expect: banner `IB LIVE`, `Src` column `LIVE`, marks updating every
   `IB_REFRESH_SECONDS`; `…4567` in the IB dialog; no token anywhere.
5. Failure drills and the expected banners:
   * sign out of the gateway -> `IB session not authenticated` + login button;
   * stop the gateway -> `IB gateway unreachable` with cached values retained;
   * a contract without a market-data subscription -> `NO SUB` badge, intrinsic
     fallback, `INDICATIVE` group basis.

## Configuration quick reference

| Variable | Default | Notes |
|---|---|---|
| `IB_MODE` | `cpgw` | `cpgw` / `fixture` / `off` |
| `IB_BASE_URL` | `https://localhost:5000/v1/api` | must be https |
| `IB_ACCOUNT_ID` | empty | first gateway account when empty |
| `IB_CA_CERT_PATH` | empty | PEM for the gateway's self-signed cert |
| `IB_BEARER_TOKEN` | empty | optional; never logged or displayed |
| `IB_REFRESH_SECONDS` | 10 | clamped 5–300 |
| `IB_QUOTE_MODE` | `mark` | `mark` / `midpoint` / `last` |
| `IB_MAX_REQUESTS_PER_SEC` | 9 | clamped 1–10 (IB hard limit 10) |
| `IB_FIXTURE_PATH` | `tests/fixtures/ib/demo.json` | fixture mode only |

Secrets belong in the process environment, `.env`, or `data/ib_config.json`
(all gitignored). They never enter the store, logs, UI text or error messages.

## Status surface

`LiveDataService.status` is a `ConnectionStatus` mirrored into
`AppState.market_status`: `state` (`LIVE`/`DEGRADED`/`AUTH_REQUIRED`/
`RATE_LIMITED`/`OFFLINE`/`DISABLED`), `code`, short `message`, `retry_in`,
`fetched`/`failed`/`unresolved`/`stale` counters and `updated_at`. Raw IB
response bodies stay in debug-level `IbError.detail`, already redacted.
