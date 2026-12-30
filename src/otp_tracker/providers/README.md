# otp_tracker.providers — pluggable options-chain data sources

Backend half of the frozen design in `docs/options_provider_design.md` (every §
reference below points there). Framework-free: nothing in this package imports
`flet` or `app_state`, and `yfinance`/`pandas` are imported lazily inside
`YFinanceClient` only — the app starts (and the UI track stays testable) without
the Yahoo dependency installed.

## Module map

| Module | Role |
|---|---|
| `models.py` | Frozen normalized model: `OptionQuoteRecord`, `OptionsChain`, `ProviderInfo`; `normalize_ticker` / `coerce_expiry`; `RECORD_FLAGS` / `CHAIN_FLAGS`. `iv` is in PERCENT POINTS (41.7 == 41.7 %). |
| `errors.py` | `OptionsProviderError` + 13 `PROVIDER_*` codes + `USER_MESSAGES` (the UI renders `exc.user_message`). `detail` is redacted and log-only. |
| `base.py` | `OptionsDataProvider` ABC: `list_expirations(ticker)` / `get_chain(ticker, expiry)` plus `is_available()` / `info()` / `clear_cache()` / `close()`. Synchronous and blocking — worker threads call these. |
| `registry.py` | `ProviderRegistry` (lazy lock-guarded singletons; enumeration never raises), `ProviderSpec`, `build_default_registry` → ids in the frozen order `("ib", "yahoo")`. |
| `config.py` | `ProviderConfig` + selection precedence: env `OPTIONS_PROVIDER` > `data/options_provider.json` > `"ib"`; atomic 0600 saves, corrupt files degrade to defaults. |
| `cache.py` | `TTLCache` — thread-safe monotonic TTL map; expired entries are retained for the stale-fallback path. |
| `service.py` | `ChainService` async façade: active selection, `asyncio.to_thread`, shielded single-flight, `provider_id=` pinning, `CODE_PROTOCOL` wrapping. The UI talks to this via `state.chain_service`. |
| `ib_provider.py` | `IbOptionsProvider` ("ib"): read-only wrapper over `market/**` (secdef search/strikes/info through the adapter's transport, `snapshots()` + `decode`). Available only when `IB_MODE=cpgw`. |
| `yahoo_provider.py` | `YahooFinanceProvider` ("yahoo") over the `YahooClient` seam; `YFinanceClient` is the only lazy yfinance/pandas importer. Sentinel rules, 1 req/s pacing, 429 ladder 30–900 s, stale-chain attachment. |

## Running it

- **App wiring** — `src/main.py::_build_service` builds the default registry and
  attaches `state.chain_service` (additive; any failure is logged and the field
  stays unset, so startup never depends on provider config).
- **Selection** — `ChainService.set_active_provider(id)` persists to
  `data/options_provider.json` (gitignored). Nothing ever auto-substitutes a
  different provider (§10.3).
- **Tests** (offline):
  `uv run --with pytest --with pytest-asyncio pytest tests/test_providers_models.py tests/test_provider_registry.py tests/test_provider_config.py tests/test_chain_service.py tests/test_ib_provider.py tests/test_yahoo_provider.py tests/test_provider_wiring.py -q`
- **Live smoke** (network + installed `yfinance==1.9.0`):
  `.venv/bin/python scripts/verify_options_provider.py` — prints the registry,
  AAPL expirations and nearest-expiry chain, and the bogus-ticker error code;
  exit code 0 means every acceptance check passed.