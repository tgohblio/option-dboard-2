"""Read-only IB status/config dialog.

Shows mode, gateway host, masked account, TLS mode, refresh interval, session
state and the last error **code** — never the bearer token or a credentialed
URL.  Actions: open the gateway login page, refresh now, apply a new refresh
interval and re-resolve contracts.
"""

from __future__ import annotations

import logging
from typing import Any

import flet as ft

from ..market.config import IbConfig
from ..market.port import ConnectionState, ConnectionStatus
from ..market.service import LiveDataService

__all__ = ["open_ib_status_dialog", "build_ib_status_dialog"]

log = logging.getLogger(__name__)

_STATE_COLORS = {
    ConnectionState.LIVE: ft.Colors.GREEN_700,
    ConnectionState.AUTH_REQUIRED: ft.Colors.AMBER_800,
    ConnectionState.RATE_LIMITED: ft.Colors.ORANGE_800,
    ConnectionState.DEGRADED: ft.Colors.AMBER_800,
    ConnectionState.OFFLINE: ft.Colors.RED_700,
    ConnectionState.DISABLED: ft.Colors.GREY_600,
    ConnectionState.CONNECTING: ft.Colors.BLUE_GREY_600,
}


def _row(label: str, value: str, *, key: str | None = None, color: str | None = None) -> ft.Row:
    return ft.Row(
        alignment=ft.MainAxisAlignment.SPACE_BETWEEN,
        spacing=16,
        controls=[
            ft.Text(label, size=12, color=ft.Colors.GREY_700),
            ft.Text(
                value or "—",
                size=12,
                weight=ft.FontWeight.W_500,
                key=key,
                color=color,
                text_align=ft.TextAlign.RIGHT,
            ),
        ],
    )


def _status_value(status: ConnectionStatus) -> str:
    label = status.state.value
    if status.state is ConnectionState.RATE_LIMITED and status.retry_in:
        label += f" · {status.retry_in:.0f}s"
    return label


def _describe(config: IbConfig | None, status: ConnectionStatus) -> dict[str, str]:
    if config is None:
        return {"Mode": "unknown", "Session": _status_value(status)}
    return {
        "Mode": config.mode,
        "Gateway": config.host or "—",
        "Account": config.masked_account or "first available",
        "TLS": config.tls_mode,
        "Refresh": f"{config.refresh_seconds:g}s",
        "Session": _status_value(status),
        "Last update": (status.updated_at or "—")[:19].replace("T", " "),
        "Quotes": f"{status.fetched} ok · {status.failed} failed",
        "Unresolved": str(status.unresolved),
        "Stale": str(status.stale),
        "Last error": status.code or "—",
    }


def build_ib_status_dialog(
    page: Any,
    service: LiveDataService,
    *,
    on_close: Any = None,
) -> ft.AlertDialog:
    """Build (but do not show) the dialog; useful for widget tests."""
    config = getattr(service, "config", None)
    status = getattr(service, "status", None) or ConnectionStatus()
    details = _describe(config, status)

    if service is None:
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text("Interactive Brokers"),
            content=ft.Text(
                "Live data is not available in this session (the refresh service "
                "was not started). Check the startup log for the IB configuration error.",
                size=12,
            ),
            actions=[ft.TextButton("Close", key="ib-dialog-close", on_click=lambda e: _close(page, dialog, on_close))],
        )
        return dialog

    refresh_field = ft.TextField(
        key="ib-refresh-field",
        label="Refresh (seconds)",
        value=f"{int(getattr(service, 'refresh_seconds', 10))}",
        width=150,
        dense=True,
        keyboard_type=ft.KeyboardType.NUMBER,
    )
    feedback = ft.Text(
        key="ib-dialog-feedback",
        value=status.message or "",
        size=11,
        color=_STATE_COLORS.get(status.state, ft.Colors.GREY_700),
    )

    dialog = ft.AlertDialog(
        modal=True,
        title=ft.Row(
            spacing=8,
            controls=[
                ft.Icon(ft.Icons.CLOUD_SYNC_OUTLINED, size=20),
                ft.Text("Interactive Brokers", size=16, weight=ft.FontWeight.BOLD),
            ],
        ),
        content=ft.Container(
            width=420,
            content=ft.Column(
                spacing=6,
                tight=True,
                controls=[
                    *[
                        _row(label, value, key=f"ib-status-{label.lower().replace(' ', '-')}")
                        for label, value in details.items()
                    ],
                    ft.Divider(height=12),
                    ft.Row(
                        spacing=8,
                        controls=[
                            refresh_field,
                            ft.FilledButton(
                                "Apply",
                                key="ib-refresh-apply",
                                on_click=lambda e: _apply_refresh(page, service, refresh_field, feedback),
                            ),
                        ],
                    ),
                    feedback,
                    ft.Text(
                        "CPGW login is manual and daily; the refresh loop only polls "
                        "when the gateway reports an authenticated session.",
                        size=10,
                        color=ft.Colors.GREY_600,
                    ),
                ],
            ),
        ),
        actions=[
            ft.TextButton(
                "Open gateway login",
                key="ib-dialog-login",
                on_click=lambda e: _open_login(page, config, feedback),
            ),
            ft.TextButton(
                "Resolve contracts",
                key="ib-dialog-resolve",
                on_click=lambda e: _resolve_contracts(page, service, feedback),
            ),
            ft.FilledTonalButton(
                "Refresh now",
                key="ib-dialog-refresh",
                on_click=lambda e: _refresh_now(page, service, feedback),
            ),
            ft.TextButton("Close", key="ib-dialog-close", on_click=lambda e: _close(page, dialog, on_close)),
        ],
        actions_alignment=ft.MainAxisAlignment.END,
    )
    return dialog


def _close(page: Any, dialog: ft.AlertDialog, on_close: Any) -> None:
    dialog.open = False
    try:
        page.update()
    except Exception:  # noqa: BLE001 - closed page during shutdown
        pass
    if callable(on_close):
        on_close()


def _open_login(page: Any, config: IbConfig | None, feedback: ft.Text) -> None:
    url = config.gateway_login_url if config else "https://localhost:5000"
    feedback.value = f"Opening {url} …"
    page.update()

    async def _launch() -> None:
        try:
            launched = await ft.UrlLauncher().launch_url(url)
            feedback.value = "Login page opened in the browser." if launched else f"Open {url} manually."
        except Exception:  # noqa: BLE001 - no browser in headless runs
            feedback.value = f"Open {url} manually."
        page.update()

    page.run_task(_launch)


def _apply_refresh(page: Any, service: LiveDataService, field: ft.TextField, feedback: ft.Text) -> None:
    try:
        seconds = float(field.value or "")
    except ValueError:
        feedback.value = "Refresh must be a number of seconds (5–300)."
        page.update()
        return
    applied = service.set_refresh_seconds(seconds)
    field.value = f"{int(applied)}"
    feedback.value = f"Refresh interval set to {applied:g}s."
    page.update()


def _refresh_now(page: Any, service: LiveDataService, feedback: ft.Text) -> None:
    feedback.value = "Refreshing…"
    page.update()

    async def _run() -> None:
        result = await service.refresh_once()
        status = service.status
        if result.skipped:
            feedback.value = "A refresh is already running."
        else:
            feedback.value = (
                f"Fetched {result.fetched} quote(s) in {result.duration_ms} ms · "
                f"{status.state.value}"
            )
        page.update()

    page.run_task(_run)


def _resolve_contracts(page: Any, service: LiveDataService, feedback: ft.Text) -> None:
    adapter = getattr(service, "adapter", None)
    invalidate = getattr(adapter, "invalidate_contracts", None)
    if not callable(invalidate):
        feedback.value = "Contract cache is not available in this mode."
        page.update()
        return
    try:
        invalidate()
        feedback.value = "Contract cache cleared — contracts resolve on the next refresh."
    except Exception as exc:  # noqa: BLE001 - never surface a raw traceback
        feedback.value = f"Could not clear the contract cache ({type(exc).__name__})."
    page.update()


def open_ib_status_dialog(
    page: Any,
    service: LiveDataService,
    *,
    on_close: Any = None,
) -> ft.AlertDialog:
    """Show the IB status dialog and return it (also used by tests)."""
    dialog = build_ib_status_dialog(page, service, on_close=on_close)
    page.show_dialog(dialog)
    return dialog
