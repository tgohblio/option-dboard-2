"""Live end-to-end check: real yfinance -> real ChainService -> real UI widgets.

Coverage gap this closes
-----------------------
* ``scripts/verify_options_provider.py`` exercises the provider stack only.
* ``tests/test_chain_ui_live_service.py`` exercises the UI with a **fake**
  ``YahooClient``.
Neither proves the real wire path.  This one builds the app's own stack
(real ``YahooFinanceProvider`` over the real ``yfinance`` 1.9.0 client, real
``ChainService``) mounts the app's own ``/chain`` screen, loads a real
ticker, and asserts the cells the user actually sees came from that chain.

Run from the project root::

    uv run --with pytest --with pytest-asyncio \
        python scripts/verify_ui_live_yahoo.py AAPL

Exit 0 only if the screen loaded a real chain and rendered its rows.
Requires network (yfinance).  The selection is never persisted: the chain
service runs with ``persist=False`` under a throwaway config root.
"""

from __future__ import annotations

import asyncio
import json
import sys
import tempfile
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for _p in (str(SRC), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from otp_tracker import app_state as app_state_mod  # noqa: E402
from otp_tracker.store import (  # noqa: E402
    BootResult,
    Store,
    ledger_from_payload,
    portfolio_from_payload,
)
from otp_tracker.providers import (  # noqa: E402
    ChainService,
    ProviderConfig,
    build_default_registry,
)
from tests.conftest import StubPage, by_key, click, joined_text  # noqa: E402

SEED = SRC / "otp_tracker" / "seed_otp.json"


def drain(page) -> None:
    """Run every coroutine StubPage parked, in order."""
    while page.pending:
        asyncio.run(page.pending.pop(0))


def main(ticker: str = "AAPL") -> int:
    page = StubPage()
    page.title = "OTP Tracker — live yahoo UI check"

    tmp = Path(tempfile.mkdtemp(prefix="otp_live_"))
    seed = json.loads(SEED.read_text(encoding="utf-8"))
    boot = BootResult(
        portfolio=portfolio_from_payload(seed),
        ledger=ledger_from_payload(seed.get("ledger")),
        store=Store(tmp / "store.json"),
        source=seed.get("source"),
        origin="seed",
        warnings=[],
    )
    state = app_state_mod.init_state(boot, page)

    # The real stack: genuine provider, genuine yfinance, real ChainService.
    config_root = Path(tempfile.mkdtemp(prefix="otp_live_cfg_"))
    provider_config = ProviderConfig(yahoo_min_interval_seconds=1.0)
    registry = build_default_registry(ib_config=None, provider_config=provider_config)
    service = ChainService(
        registry,
        active_id="yahoo",
        config=provider_config,
        persist=False,  # never write into the repo's data/
        config_root=config_root,
    )
    state.chain_service = service  # exactly what main() now attaches

    from otp_tracker.views.chain_view import build_chain_view

    root = build_chain_view(page)  # auto-loads on mount
    drain(page)

    # Retarget to the requested ticker and force one explicit load.
    if state.chain_screen is not None:
        state.chain_screen.ticker_field.value = ticker
        click(root, "chain-load-button")
        drain(page)

    print("=== LIVE UI RENDER CHECK (real yfinance) ===")
    print(f"provider options: {[o.text for o in by_key(root, 'chain-provider-select').options]}")
    print(f"active provider : {service.active_id}")

    deadline = time.monotonic() + 90
    while time.monotonic() < deadline and page.pending:
        drain(page)
        time.sleep(0.25)

    source = by_key(root, "chain-source-line")
    error = by_key(root, "chain-error")
    notice = by_key(root, "chain-notice")
    loading = by_key(root, "chain-loading")
    calls = by_key(root, "calls-table")
    puts = by_key(root, "puts-table")

    print(f"source line : {source.value!r}")
    print(f"notice      : {notice.value!r} (visible={notice.visible})")
    print(f"error       : {error.value!r}")
    print(f"loading     : {loading.visible}")
    print(f"calls rows  : {len(calls.rows)}")
    print(f"puts rows   : {len(puts.rows)}")

    rendered = joined_text(by_key(root, "chain-panels-holder").content)
    print(f"rendered text length: {len(rendered)}")
    print("--- first 600 chars of the rendered panel ---")
    print(rendered[:600])

    ok = (
        source.visible is True
        and str(source.value).startswith("Yahoo Finance ·")
        and len(calls.rows) > 0
        and len(puts.rows) > 0
        and len(rendered) > 500
        and error.value == ""
    )
    print("=== LIVE UI CHECK:", "PASSED" if ok else "FAILED", "===")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1] if len(sys.argv) > 1 else "AAPL"))