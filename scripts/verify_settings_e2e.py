"""End-to-end check: Settings picker -> provider switch -> persistence -> real chain.

Proves, with the app's real widgets and the real provider registry:

1. the Positions toolbar's ``Settings…`` button opens the dialog and shows the
   active provider (default IB) and both labelled options;
2. choosing Yahoo Finance switches the live ``ChainService`` and persists
   ``data/options_provider.json`` (``active_provider: "yahoo"``);
3. a fresh ``ChainService`` (no explicit id, i.e. an app restart) restores Yahoo;
4. the real ``/chain`` screen then loads a genuine chain from Yahoo Finance
   (real yfinance — network required), not from IB;
5. switching back to IB persists as well.

Run from the project root::

    .venv/bin/python scripts/verify_settings_e2e.py
    # or: uv run python scripts/verify_settings_e2e.py

Exit 0 only if every check passes.  Uses a throwaway config root and store, so
the repository's ``data/`` is never written.  The Yahoo fetch needs network;
without it the run fails with a clear message (the switch/persistence checks
still run first).
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SRC = ROOT / "src"
for _p in (str(SRC), str(ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from otp_tracker import app_state as app_state_mod
from otp_tracker.app import build_app
from otp_tracker.components.settings_dialog import (
    build_settings_dialog,
)
from otp_tracker.providers import (
    ChainService,
    ProviderConfig,
    build_default_registry,
)
from otp_tracker.providers.config import provider_config_path
from otp_tracker.store import (
    BootResult,
    Store,
    ledger_from_payload,
    portfolio_from_payload,
)
from tests.conftest import StubPage, by_key, click, joined_text

SEED = SRC / "otp_tracker" / "seed_otp.json"


def drain(page: StubPage) -> None:
    """Run every coroutine StubPage parked, in order."""
    import asyncio

    while page.pending:
        asyncio.run(page.pending.pop(0))


def main() -> int:
    failures: list[str] = []

    def check(label: str, ok: bool, detail: str = "") -> None:
        print(f"{'PASS' if ok else 'FAIL'}  {label}" + (f"  [{detail}]" if detail else ""))
        if not ok:
            failures.append(label)

    import tempfile

    tmp_root = Path(tempfile.mkdtemp(prefix="otp_settings_e2e_"))
    try:
        page = StubPage()
        page.title = "OTP Tracker — settings e2e"

        seed = json.loads(SEED.read_text(encoding="utf-8"))
        boot = BootResult(
            portfolio=portfolio_from_payload(seed),
            ledger=ledger_from_payload(seed.get("ledger")),
            store=Store(tmp_root / "store.json"),
            source=seed.get("source"),
            origin="seed",
        )
        state = app_state_mod.init_state(boot, page)

        # Real stack: genuine providers (incl. real yfinance), real ChainService,
        # persistence into the throwaway root.
        provider_config = ProviderConfig(yahoo_min_interval_seconds=1.0)
        registry = build_default_registry(provider_config=provider_config)
        service = ChainService(
            registry,
            active_id="ib",
            config=provider_config,
            persist=True,
            config_root=tmp_root,
        )
        state.chain_service = service  # exactly what main() attaches

        # --- 1. Real shell: default Positions route exposes Settings…
        root = build_app(page)
        click(root, "settings")
        dialog = page.dialogs[-1]
        check("Settings opens from the app shell", dialog.open is True)
        check(
            "dialog lists both providers with labels",
            "Interactive Brokers" in joined_text(dialog)
            and "Yahoo Finance" in joined_text(dialog),
        )
        group = by_key(dialog, "settings-provider-group")
        check("dialog shows the active provider on load", group.value == "ib", group.value)
        check(
            "status names the active provider",
            "Active: Interactive Brokers" in by_key(dialog, "settings-provider-status").value,
        )

        # --- 2. Switch to Yahoo through the UI.
        group.value = "yahoo"
        group.on_change(type("E", (), {"control": group})())
        check("switch to Yahoo updates the service", service.active_id == "yahoo", service.active_id)
        cfg = provider_config_path(tmp_root)
        saved = json.loads(cfg.read_text(encoding="utf-8"))["active_provider"] if cfg.exists() else None
        check("choice persisted to options_provider.json", saved == "yahoo", f"saved={saved}")
        check(
            "status confirms the new active provider",
            "Active: Yahoo Finance" in by_key(dialog, "settings-provider-status").value,
        )

        # --- 3. Reload: a fresh ChainService restores the choice.
        reloaded = ChainService(registry, active_id=None, persist=True, config_root=tmp_root)
        check("fresh session restores Yahoo", reloaded.active_id == "yahoo", reloaded.active_id)

        # --- 4. The real /chain screen loads a real chain from Yahoo.
        state.chain_service = reloaded
        from otp_tracker.views.chain_view import build_chain_view

        chain_root = build_chain_view(page)
        deadline = time.monotonic() + 90
        while time.monotonic() < deadline and page.pending:
            drain(page)
            time.sleep(0.25)

        source = by_key(chain_root, "chain-source-line")
        error = by_key(chain_root, "chain-error")
        calls = by_key(chain_root, "calls-table")
        puts = by_key(chain_root, "puts-table")
        print(f"  source line: {source.value!r}")
        check("chain loaded with no error", not error.value, error.value[:120])
        check(
            "chain served by Yahoo Finance",
            "yahoo" in (source.value or "").lower(),
            source.value or "",
        )
        check(
            "calls table rendered",
            calls is not None and len(calls.rows) > 0,
            f"rows={len(calls.rows) if calls is not None else 0}",
        )
        check(
            "puts table rendered",
            puts is not None and len(puts.rows) > 0,
        )

        # --- 5. Switch back to IB and persist.
        dialog2 = build_settings_dialog(page, reloaded)
        group2 = by_key(dialog2, "settings-provider-group")
        group2.value = "ib"
        group2.on_change(type("E", (), {"control": group2})())
        check(
            "switch back to IB persisted",
            json.loads(cfg.read_text(encoding="utf-8"))["active_provider"] == "ib",
        )
    finally:
        import shutil

        shutil.rmtree(tmp_root, ignore_errors=True)

    print()
    if failures:
        print(f"E2E FAILED: {len(failures)} check(s): {failures}")
        return 1
    print("E2E SETTINGS CHECK: PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())