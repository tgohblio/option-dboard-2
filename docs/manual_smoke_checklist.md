# Manual Smoke Checklist — options dashboard (IB data → table → grouping → summed P/L)

Short, human-executed checklist for the end-to-end path:

```
IB gateway / fixture data  →  /strategies table  →  checkbox selection
→  strategy grouping  →  summed P/L strip + group card totals
```

Automated coverage lives in `tests/` (mocked via `FakeTransport` + `IB_MODE=fixture`);
the scripts under `scripts/` are the headless automated smokes:

- `IB_MODE=fixture .venv/bin/python scripts/verify_strategies_smoke.py`
- `IB_MODE=fixture .venv/bin/python scripts/verify_ui_smoke.py`
- `IB_MODE=fixture .venv/bin/python scripts/verify_acceptance.py`

## Prerequisites

- [ ] Gateway reachable (`IB_MODE=cpgw`) **or** fixture mode (`IB_MODE=fixture`).
- [ ] IB session established (or fixture data loaded).
- [ ] App started from project root: `.venv/bin/python src/main.py`.

## Checklist (mocked / fixture mode)

- [ ] `/strategies` renders the contract table with one row per open option leg.
- [ ] Row badges: live / delayed / frozen / cached / unresolved per leg.
- [ ] Toggling a row checkbox selects the leg (strip: `N leg(s) selected · open P/L …`).
- [ ] Toggling a grouped or unresolved row is refused.
- [ ] Selecting multiple legs sums their P/L into the strip (`(…, …)` money format).
- [ ] Clearing the selection resets every checkbox.
- [ ] Creating a strategy group from selected legs clears the selection and writes the group.
- [ ] Group card total equals `pnl.group_pnl(...).total_pl` (+ realized credits).
- [ ] Deleting a leg prunes the group; deleting the last leg removes the group.
- [ ] With no mark / no entry, the strip shows `open P/L —` (never a fabricated number).

## Checklist (live IB gateway)

- [ ] Banner shows the real connection status (`LIVE / DEGRADED / AUTH_REQUIRED / …`).
- [ ] After a refresh tick, marks move and the strip + group totals recompute in place.
- [ ] `IB` status dialog reflects `AUTH_REQUIRED` / `RATE_LIMITED` / `UNREACHABLE` correctly.
- [ ] Rate-limit behaviour: 429 → cooldown, no raw tokens in UI/logs.
- [ ] Stale marks (older than `stale_after`) surface a stale/VERY_STALE indication.

## Sign-off

- [ ] All automated tests pass (`.venv/bin/python -m pytest -q`).
- [ ] Both fixture smokes pass.
- [ ] No credentials appear in UI, logs or test output.
