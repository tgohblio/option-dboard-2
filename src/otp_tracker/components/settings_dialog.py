"""Settings dialog: choose the options-data provider (Interactive Brokers / Yahoo Finance).

Open it from the Positions toolbar (``Settings…``).  The dialog is a thin client
of :class:`otp_tracker.providers.service.ChainService`: it enumerates the
providers from the registry (never a hard-coded list), shows the active value on
open, and persists the choice by calling ``set_active_provider`` — which writes
``data/options_provider.json`` (``active_provider``: ``"ib"`` | ``"yahoo"``).
There is no second persistence mechanism here.

Failure handling (acceptance criterion 5)
---------------------------------------
A provider that is not configured (IB without a logged-in Client Portal Gateway,
or Yahoo with the dependency disabled) stays listed but **disabled**, and the
status line says why in words.  The active provider is never silently replaced:
if it is unavailable the selection stays put and the status line warns that
option-chain requests will fail until the user switches or fixes the connection.
A refused switch reverts the control and surfaces ``exc.user_message``; nothing
raises into the UI.

Launch view (Settings → Launch)
------------------------------
The dialog also holds a **Run in browser view** switch.  It persists to
``data/settings.json`` (``browser_view``: ``true`` | ``false``) and is read by
the launcher (``run.py`` / ``python src/main.py``): true starts Flet's
``WEB_BROWSER`` view (HTTP server + default browser), false starts the
desktop window.  The switch shows the persisted preference and, when it differs
from the current session (``page.web``), offers **Restart app to apply** so the
change takes effect without touching the command line.
"""

from __future__ import annotations

import logging
from collections.abc import Callable
from contextlib import suppress
from dataclasses import replace
from pathlib import Path
from typing import Any

import flet as ft

from ..providers.errors import OptionsProviderError
from ..providers.models import ProviderInfo
from ..settings import AppSettings, load_settings, save_settings

__all__ = [
    "PROVIDER_LABELS",
    "SETTINGS_TITLE",
    "build_settings_dialog",
    "open_settings_dialog",
]

log = logging.getLogger(__name__)

SETTINGS_TITLE = "Settings"

#: Human-readable label per stable provider id (UI copy only; the ids come from
#: the registry).  Display names themselves are owned by the registry.
PROVIDER_LABELS = {
    "ib": "Interactive Brokers",
    "yahoo": "Yahoo Finance",
}

_PROVIDER_INTRO = (
    "Option chains and expirations are requested from this provider. The choice "
    "is saved automatically and restored when the app restarts."
)


def _provider_label(info: ProviderInfo) -> str:
    return PROVIDER_LABELS.get(info.id, info.display_name)


def _close(page: Any, dialog: ft.AlertDialog) -> None:
    dialog.open = False
    page.update()


def build_settings_dialog(
    page: Any,
    service: Any,
    *,
    on_provider_changed: Callable[[str, ProviderInfo], None] | None = None,
    settings: AppSettings | None = None,
    settings_root: str | Path | None = None,
    on_settings_changed: Callable[[AppSettings], None] | None = None,
) -> ft.AlertDialog:
    """Build (but do not show) the Settings dialog; useful for widget tests.

    ``service`` is the app's :class:`~otp_tracker.providers.service.ChainService`
    (``None`` when the session has no chain service — the dialog then explains
    that data options are unavailable instead of failing).

    ``settings`` is an already-loaded :class:`~otp_tracker.settings.AppSettings`
    (defaults are loaded from ``settings_root`` when omitted); the Launch switch
    writes through :func:`~otp_tracker.settings.save_settings` and optionally
    reports the new value with ``on_settings_changed``.
    """
    providers: tuple[ProviderInfo, ...] = (
        tuple(service.list_providers())
        if service is not None and callable(getattr(service, "list_providers", None))
        else ()
    )
    by_id = {info.id: info for info in providers}
    active_id = str(getattr(service, "active_id", "") or "")
    current_settings = (
        settings if settings is not None else load_settings(root=settings_root)
    )

    def _runtime_browser() -> bool:
        return bool(getattr(page, "web", False))

    def _browser_status_text(value: AppSettings) -> str:
        if value.browser_view == _runtime_browser():
            return (
                "Active: browser view."
                if value.browser_view
                else "Active: desktop window."
            )
        return (
            "Saved: browser view. Restart the app to apply it."
            if value.browser_view
            else "Saved: desktop window. Restart the app to apply it."
        )

    status_text = ft.Text("", key="settings-provider-status", size=12)

    def render_status() -> None:
        """Refresh the status line; never raises."""
        if service is None:
            status_text.value = (
                "Options data service is not available in this session, so the "
                "data provider cannot be changed."
            )
            status_text.color = ft.Colors.GREY_700
            return
        info = by_id.get(active_id)
        if info is None:
            status_text.value = "No data provider is selected."
            status_text.color = ft.Colors.GREY_700
            return
        if not info.available:
            reason = info.unavailable_reason or "not configured"
            status_text.value = (
                f"{_provider_label(info)} is not available: {reason}. "
                "Option-chain requests will fail until it is configured or you "
                "switch providers — nothing is returned silently as empty data."
            )
            status_text.color = ft.Colors.AMBER_800
            return
        status_text.value = (
            f"Active: {_provider_label(info)}. Changes are saved immediately."
        )
        status_text.color = ft.Colors.GREEN_700

    def on_change(event: Any) -> None:
        nonlocal active_id
        group = getattr(event, "control", None)
        new_id = getattr(group, "value", None)
        if new_id is None:
            new_id = getattr(event, "value", None)
        if not new_id or new_id == active_id:
            return
        if service is None:
            group.value = active_id
            page.update()
            return
        try:
            info = service.set_active_provider(new_id)
        except OptionsProviderError as exc:
            # Revert to the last good selection and say why (no traceback, no crash).
            active_id = str(getattr(service, "active_id", active_id) or "")
            group.value = active_id
            status_text.value = f"Could not switch data provider: {exc.user_message}"
            status_text.color = ft.Colors.RED_700
            page.update()
            return
        except Exception as exc:
            log.exception("could not switch options provider")
            group.value = active_id
            status_text.value = (
                f"Could not switch data provider ({type(exc).__name__}). "
                "Your previous selection is still in use."
            )
            status_text.color = ft.Colors.RED_700
            page.update()
            return

        active_id = new_id
        info = info or by_id.get(new_id)
        status_text.value = (
            f"Active: {_provider_label(info)}. Changes are saved immediately."
        )
        status_text.color = ft.Colors.GREEN_700
        page.update()
        if callable(on_provider_changed):
            try:
                on_provider_changed(new_id, info)
            except Exception:
                log.exception("on_provider_changed hook failed")

    def on_browser_toggle(event: Any) -> None:
        nonlocal current_settings
        new_value = bool(getattr(event.control, "value", False))
        if new_value == current_settings.browser_view:
            return
        updated = replace(current_settings, browser_view=new_value)
        if not save_settings(updated, root=settings_root):
            # Revert to the last good preference and say why; the launch view
            # of the running session is untouched either way.
            browser_switch.value = current_settings.browser_view
            browser_status.value = (
                "Could not save the browser-view setting. "
                "Your previous choice is still in use."
            )
            browser_status.color = ft.Colors.RED_700
            page.update()
            return
        current_settings = updated
        browser_status.value = _browser_status_text(current_settings)
        browser_status.color = (
            ft.Colors.GREEN_700
            if current_settings.browser_view == _runtime_browser()
            else ft.Colors.AMBER_800
        )
        restart_button.disabled = current_settings.browser_view == _runtime_browser()
        page.update()
        if callable(on_settings_changed):
            try:
                on_settings_changed(current_settings)
            except Exception:
                log.exception("on_settings_changed hook failed")

    def _restart_app() -> None:
        """Relaunch with the saved view, then close this session."""
        import os
        import subprocess
        import sys

        root = Path(__file__).resolve().parents[2]
        launcher = root / "run.py"
        env = os.environ.copy()
        env["OTP_TRACKER_BROWSER_VIEW"] = (
            "1" if current_settings.browser_view else "0"
        )
        try:
            subprocess.Popen(
                [sys.executable, str(launcher)],
                cwd=str(root),
                env=env,
                start_new_session=True,
            )
        except OSError as exc:
            log.warning("could not relaunch OTP Tracker: %s", exc)
            browser_status.value = (
                "Could not restart the app automatically. "
                "Run ``python run.py`` to apply the selected view."
            )
            browser_status.color = ft.Colors.RED_700
            page.update()
            return
        with suppress(Exception):
            page.window.prevent_close = False
            page.window.destroy()
        os._exit(0)

    radio_options = [
        ft.Radio(
            value=info.id,
            label=_provider_label(info),
            disabled=not info.available,
            tooltip=info.unavailable_reason
            if not info.available
            else (info.description or None),
            key=f"settings-provider-{info.id}",
        )
        for info in providers
    ]
    provider_group = ft.RadioGroup(
        key="settings-provider-group",
        value=active_id,
        on_change=on_change,
        disabled=service is None or not providers,
        content=ft.Column(spacing=4, controls=radio_options),
    )

    render_status()

    intro = ft.Text(_PROVIDER_INTRO, size=12, color=ft.Colors.GREY_800)
    heading = ft.Text("Data source", size=14, weight=ft.FontWeight.BOLD)
    note = ft.Text(
        "Interactive Brokers needs a logged-in Client Portal Gateway; without one "
        "it is disabled and choosing it will not produce data. Yahoo Finance needs "
        "no login (delayed data, yfinance).",
        size=11,
        color=ft.Colors.GREY_600,
    )

    browser_status = ft.Text("", key="settings-browser-status", size=12)
    browser_status.value = _browser_status_text(current_settings)
    browser_status.color = (
        ft.Colors.GREEN_700
        if current_settings.browser_view == _runtime_browser()
        else ft.Colors.AMBER_800
    )
    browser_switch = ft.Switch(
        key="settings-browser-view",
        label="Run in browser view",
        value=current_settings.browser_view,
        on_change=on_browser_toggle,
        tooltip=(
            "Serve the app over HTTP and open it in your browser instead of a "
            "desktop window. The setting is read when the app starts."
        ),
    )
    browser_intro = ft.Text(
        "Runs the app as a web server and opens it in your browser. "
        "The choice is saved immediately; restart the app to apply it.",
        size=11,
        color=ft.Colors.GREY_600,
    )
    restart_button = ft.TextButton(
        "Restart app to apply",
        key="settings-restart",
        on_click=lambda _e: _restart_app(),
        disabled=current_settings.browser_view == _runtime_browser(),
    )

    content = ft.Container(
        width=440,
        content=ft.Column(
            spacing=8,
            controls=[
                heading,
                intro,
                provider_group,
                status_text,
                note,
                ft.Divider(height=1),
                ft.Text("Launch", size=14, weight=ft.FontWeight.BOLD),
                browser_switch,
                browser_intro,
                browser_status,
                ft.Row([restart_button], alignment=ft.MainAxisAlignment.START),
            ],
        ),
    )

    dialog = ft.AlertDialog(
        modal=True,
        title=ft.Text(SETTINGS_TITLE, size=16, weight=ft.FontWeight.BOLD),
        content=content,
        actions=[
            ft.TextButton(
                "Cancel", key="settings-cancel", on_click=lambda e: _close(page, dialog)
            ),
            ft.FilledButton(
                "Done", key="settings-close", on_click=lambda e: _close(page, dialog)
            ),
        ],
    )
    return dialog


def open_settings_dialog(
    page: Any,
    service: Any = None,
    *,
    on_provider_changed: Callable[[str, ProviderInfo], None] | None = None,
    settings: AppSettings | None = None,
    settings_root: str | Path | None = None,
    on_settings_changed: Callable[[AppSettings], None] | None = None,
) -> ft.AlertDialog:
    """Show the Settings dialog and return it (also used by tests)."""
    dialog = build_settings_dialog(
        page,
        service,
        on_provider_changed=on_provider_changed,
        settings=settings,
        settings_root=settings_root,
        on_settings_changed=on_settings_changed,
    )
    page.show_dialog(dialog)
    return dialog