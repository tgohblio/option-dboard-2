"""Entry point: bootstrap the store, wire the live-data loop, render the app.

Launch with ``flet run`` (desktop window) or ``flet run --web -p 8550`` from the
project root, or ``python src/main.py``.  ``IB_MODE=fixture`` runs the dashboard
against the recorded fixture feed with no network access.
"""

from __future__ import annotations

import logging
import sys
from collections.abc import Mapping, Sequence
from contextlib import suppress
from dataclasses import replace
from typing import Any

import flet as ft

from otp_tracker import symbology
from otp_tracker.app import build_app
from otp_tracker.app_state import init_state
from otp_tracker.market import (
    ConnectionStatus,
    IbConfig,
    IbConfigError,
    LiveDataService,
    QuoteTarget,
    build_adapter,
    load_config,
)
from otp_tracker.market.errors import IbError
from otp_tracker.market.fixtures import NullAdapter
from otp_tracker.providers import (
    ChainService,
    build_default_registry,
    load_provider_config,
)
from otp_tracker.store import DataSourceError, bootstrap

log = logging.getLogger(__name__)

__all__ = ["AppStateSink", "main"]


class AppStateSink:
    """Bridge between the framework-free refresh service and ``AppState``.

    Lives here (not in ``market/``) because it is the only place allowed to know
    about the UI state, per the layer rules in the architecture spec §2.2.
    """

    def __init__(self, state: Any) -> None:
        self._state = state
        self._warned_update = False

    def quote_targets(self) -> Sequence[QuoteTarget]:
        portfolio = getattr(self._state, "portfolio", None)
        legs = portfolio.all_legs() if hasattr(portfolio, "all_legs") else []
        targets: list[QuoteTarget] = []
        for leg in legs:
            symbol = getattr(leg, "symbol", None)
            if not symbol:
                continue
            try:
                parsed = symbology.parse(symbol)
            except symbology.SymbolParseError:
                continue
            if parsed is None:
                continue
            market = getattr(leg, "market", None)
            targets.append(
                QuoteTarget(
                    leg_id=f"row:{leg.sheet_row}",
                    osi=parsed.osi,
                    conid=getattr(market, "conid", None),
                    multiplier=int(getattr(market, "multiplier", 100) or 100),
                    underlying_conid=getattr(market, "underlying_conid", None),
                    has_mark=getattr(market, "mark", None) is not None,
                    cached_state=getattr(market, "state", None),
                )
            )
        return targets

    def on_market_update(self, updates: Mapping[str, Any]) -> None:
        apply_update = getattr(self._state, "apply_market_update", None)
        if apply_update is None:
            if not self._warned_update:
                log.warning(
                    "AppState.apply_market_update is unavailable; dropping %d update(s)",
                    len(updates),
                )
                self._warned_update = True
            return
        apply_update(dict(updates))

    def on_market_status(self, status: ConnectionStatus) -> None:
        handler = getattr(self._state, "on_market_status", None)
        if callable(handler):
            handler(status)
            return
        with suppress(Exception):
            self._state.market_status = status


def _load_market_config() -> tuple[IbConfig, str | None]:
    """Load config without ever preventing the app from starting."""
    try:
        return load_config(), None
    except IbConfigError as exc:
        log.error("IB configuration disabled: %s", exc.code)
        return IbConfig(mode="off", enabled=False), f"{exc.code}: {exc.message}"


def _build_service(state: Any) -> LiveDataService:
    config, error = _load_market_config()
    try:
        adapter = build_adapter(config)
    except (IbError, OSError) as exc:
        log.exception("Could not build the IB adapter; live data disabled")
        config = replace(config, mode="off")
        adapter = NullAdapter(config)
        error = f"{type(exc).__name__}"

    service = LiveDataService(AppStateSink(state), adapter, config)
    with suppress(Exception):
        # ``live_service`` is the hook the Strategies view looks for (§13.4);
        # ``market_service`` is kept as an alias for other call sites.
        state.live_service = service
        state.market_service = service
        state.market_mode = config.mode
        status_handler = getattr(state, "on_market_status", None)
        if callable(status_handler):
            status_handler(service.status)
        else:
            state.market_status = service.status
    try:
        # Pluggable options-chain data sources (design §11.2).  Additive wiring:
        # a provider-config problem must never prevent startup, so any failure
        # is logged and ``state.chain_service`` stays unset — the chain screen
        # then renders its "service not available" notice.  ``chain_service`` is
        # deliberately *not* declared on AppState (same pattern as
        # ``live_service``); readers use ``getattr(state, "chain_service", None)`.
        provider_config = load_provider_config()
        registry = build_default_registry(
            ib_config=config,
            ib_adapter=adapter,
            provider_config=provider_config,
        )
        state.chain_service = ChainService(
            registry,
            active_id=provider_config.active_provider,
            config=provider_config,
        )
    except Exception:
        log.exception("options chain service could not be built; chain data disabled")
    if error:
        with suppress(Exception):
            state.warnings.append(f"IB: {error}")
    return service


def _show_fatal(page: ft.Page, message: str) -> None:
    page.add(
        ft.SafeArea(
            expand=True,
            content=ft.Column(
                alignment=ft.MainAxisAlignment.CENTER,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
                controls=[
                    ft.Icon(ft.Icons.ERROR_OUTLINE, size=48, color=ft.Colors.RED_700),
                    ft.Text("No data source found", size=20, weight=ft.FontWeight.BOLD),
                    ft.Text(message, size=13, text_align=ft.TextAlign.CENTER),
                    ft.Text(
                        "Set OTP_TRACKER_XLSX to a workbook path, place OTPTracker.xlsx in "
                        "~/Downloads, or set OTP_TRACKER_STORE to an existing store file.",
                        size=12,
                        color=ft.Colors.GREY_700,
                        text_align=ft.TextAlign.CENTER,
                    ),
                ],
            ),
        )
    )
    print(f"OTP Tracker: {message}", file=sys.stderr)


def _wire_shutdown(page: ft.Page, state: Any, service: LiveDataService) -> None:
    """Stop the refresh task and flush state on disconnect and window close."""

    async def _shutdown() -> None:
        try:
            await service.stop()
        finally:
            with suppress(Exception):
                state.save_now()

    def _on_disconnect(_event: Any = None) -> None:
        # Flet calls this while tearing the session down: ``page.run_task`` is
        # unusable here (the session connection is already gone), so schedule on
        # the running loop directly and fall back to a synchronous flush.
        import asyncio

        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            with suppress(Exception):
                state.save_now()
            return
        with suppress(Exception):
            loop.create_task(_shutdown())

    with suppress(Exception):
        page.on_disconnect = _on_disconnect


def main(page: ft.Page) -> None:
    page.title = "OTP Tracker"
    page.theme_mode = ft.ThemeMode.LIGHT
    page.padding = 0
    page.window.min_width = 1100
    page.window.min_height = 700

    try:
        boot = bootstrap()
    except DataSourceError as exc:
        _show_fatal(page, str(exc))
        return

    state = init_state(boot, page)
    service = _build_service(state)

    if not page.web:
        # Built apps terminate without flushing: flush before the window closes.
        try:
            page.window.prevent_close = True

            def on_window_event(event) -> None:
                if "close" in str(getattr(event, "type", "")).lower():
                    with suppress(Exception):
                        state.save_now()
                    page.run_task(service.stop)
                    page.window.destroy()

            page.window.on_event = on_window_event
        except Exception:  # noqa: BLE001, S110 - close guard must never block startup
            pass

    # ``state.status`` already composes the data-source notice plus any bootstrap
    # warnings (see app_state._boot_status); do not overwrite it here or a
    # successful workbook import never reports what it loaded.
    page.add(build_app(page))

    _wire_shutdown(page, state, service)
    service.start(page)


def launch() -> None:
    """Start the app using the view selected in Settings.

    This is the setting-aware entry point: ``python src/main.py``, ``run.py``
    and ``flet run`` all execute it.  The preference comes from
    ``data/settings.json`` (``browser_view``) and selects Flet's
    ``WEB_BROWSER`` view (HTTP server + default browser) or ``FLET_APP``
    (desktop window).  ``flet run --web`` forces the web server through
    ``FLET_FORCE_WEB_SERVER`` regardless of the preference.
    """
    from otp_tracker.settings import run_app

    run_app(main)


if __name__ == "__main__":
    launch()
