"""Strategies screen (architecture §10.1–§10.6).

Toolbar + one-line status banner + selection strip + contract table + strategy
group panel.  The table and the selection live in :class:`ContractTableView` and
``AppState.selection``; this view only wires events, renders derived counters and
owns the banner.

Two pre-declared integration hooks are called here (never edited by other cards,
§13.4): ``build_group_panel(state)`` from the grouping workstream and
``open_ib_status_dialog(page, service)`` from the IB workstream.  Both imports are
guarded so the screen works before those modules land — the banner and the
toolbar degrade to honest status messages instead of crashing.
"""

from __future__ import annotations

from typing import Any, Sequence

import flet as ft

from ..app_state import get_state
from ..components.contract_table import ContractTableView, resolve_leg_pnl
from ..formatting import EMPTY, format_cell
from ..legs import OptionLeg

__all__ = ["TITLE", "banner_spec", "build_status_banner", "build_strategy_view"]

TITLE = "Strategy Builder"

#: Banner palette per severity (severity order: error > auth > rate-limit > degraded > info).
_SEVERITY = {
    "error": ("#FDECEA", "#B71C1C", ft.Icons.ERROR_OUTLINE),
    "auth": ("#FFF4E5", "#8A5300", ft.Icons.LOCK_OUTLINE),
    "rate_limit": ("#FFF8E1", "#8A6D00", ft.Icons.HOURGLASS_TOP_OUTLINED),
    "degraded": ("#FFF8E1", "#8A6D00", ft.Icons.WARNING_AMBER_OUTLINED),
    "info": ("#EEF3FB", "#1A3E6F", ft.Icons.INFO_OUTLINE),
    "ok": ("#E7F5EA", "#1B5E20", ft.Icons.CHECK_CIRCLE_OUTLINE),
}

_ERROR_STATES = frozenset(
    {
        "UNREACHABLE",
        "GATEWAY_UNREACHABLE",
        "IB_GATEWAY_UNREACHABLE",
        "TLS_ERROR",
        "IB_TLS_ERROR",
        "FORBIDDEN",
        "IB_FORBIDDEN",
        "SERVER_ERROR",
        "IB_SERVER_ERROR",
        "PROTOCOL_ERROR",
        "IB_PROTOCOL_ERROR",
        "ERROR",
    }
)
_AUTH_STATES = frozenset({"AUTH_REQUIRED", "IB_SESSION_REQUIRED", "SESSION_REQUIRED", "UNAUTHENTICATED"})
_RATE_STATES = frozenset({"RATE_LIMITED", "IB_RATE_LIMITED", "COOLDOWN", "RATE_LIMITED_COOLDOWN"})
_OFF_STATES = frozenset({"DISABLED", "OFF"})
_CONNECTING_STATES = frozenset({"CONNECTING", "INITIALISING", "INITIALIZING", "STARTING"})


def _status_name(status: Any) -> str:
    """Normalized upper-case name of a duck-typed ``ConnectionStatus``."""
    if status is None:
        return ""
    raw = getattr(status, "state", None)
    if raw is None:
        raw = getattr(status, "connection", None)
    raw = getattr(raw, "value", raw)
    raw = getattr(raw, "name", raw)
    return str(raw or "").upper().replace("-", "_").replace(" ", "_")


def _status_detail(status: Any) -> str:
    for attr in ("message", "detail", "reason", "error"):
        value = getattr(status, attr, None)
        if value:
            return str(value)
    return ""


def banner_spec(state: Any) -> tuple[str, str, bool]:
    """``(severity, text, spinner)`` for the single Strategies banner (§10.6)."""
    status = getattr(state, "market_status", None)
    name = _status_name(status)
    detail = _status_detail(status)
    mode = str(getattr(state, "market_mode", "") or "").lower()
    legs: Sequence[OptionLeg] = getattr(state, "projected_legs", lambda: [])()

    # severity order: error > auth > rate-limit > degraded > info
    if name in _ERROR_STATES or "UNREACHABLE" in name or "TLS_ERROR" in name:
        suffix = f": {detail}" if detail else ""
        return "error", f"IB gateway unreachable{suffix} — showing last known values.", False
    if name in _AUTH_STATES:
        return (
            "auth",
            "IB session not authenticated — log in to the Client Portal Gateway, then retry.",
            False,
        )
    if name in _RATE_STATES or "RATE_LIMIT" in name:
        suffix = f" — {detail}" if detail else ""
        return "rate_limit", f"IB rate limit reached{suffix}; retrying shortly.", False
    if mode == "off" or name in _OFF_STATES:
        return "info", "Live data disabled (IB_MODE=off) — values come from the store cache.", False
    if mode == "fixture":
        return "info", "fixture data (no live IB) — marks move deterministically.", False
    if not legs:
        return "info", "No option legs — import a workbook or add a leg on Positions.", False
    if getattr(state, "market_loading", False) or name in _CONNECTING_STATES:
        return "info", "Waiting for market data…", True

    unresolved = sum(1 for leg in legs if leg.valuation == "UNRESOLVED")
    stale = sum(1 for leg in legs if "STALE" in leg.flags)
    if name in {"LIVE", "CONNECTED"}:
        moments = [leg.as_of for leg in legs if leg.as_of is not None]
        stamp = max(moments).strftime("%H:%M:%S") if moments else EMPTY
        return "ok", f"IB LIVE · updated {stamp}", False
    if name in {"STALE", "VERY_STALE"} or stale:
        return "degraded", f"Market data is stale ({stale} leg(s) from cache) — press Refresh now.", False
    if unresolved:
        return "degraded", f"{unresolved} contract(s) unresolved — resolve them to group those legs.", False
    return "info", "Waiting for market data…", True


def build_status_banner(
    state: Any, on_stop: Any | None = None
) -> ft.Control:
    """The single banner container above the table (§10.6).

    When a confirmed strategy is being watched, the banner gains a subtle
    "Live 1s" pill and an explicit Stop control so the user can end the fast
    cadence without navigating away.
    """
    severity, text, spinner = banner_spec(state)
    bgcolor, fgcolor, icon = _SEVERITY.get(severity, _SEVERITY["info"])
    controls: list[ft.Control] = [
        ft.Icon(icon, size=15, color=fgcolor),
        ft.Text(text, key="strategy-banner-text", size=12, color=fgcolor, expand=True),
        ft.ProgressRing(
            key="strategy-banner-spinner",
            width=14,
            height=14,
            stroke_width=2,
            color=fgcolor,
            visible=spinner,
        ),
    ]
    if getattr(state, "live_focus_ids", None):
        controls.append(
            ft.Container(
                content=ft.Row(
                    spacing=4,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    controls=[
                        ft.Container(width=8, height=8, border_radius=4, bgcolor=fgcolor),
                        ft.Text(
                            "Live 1s",
                            size=11,
                            color=fgcolor,
                            weight=ft.FontWeight.BOLD,
                        ),
                    ],
                ),
                bgcolor=ft.Colors.WHITE_60,
                border_radius=10,
                padding=ft.Padding.symmetric(horizontal=6, vertical=2),
            )
        )
        if on_stop is not None:
            controls.append(
                ft.TextButton(
                    "Stop live",
                    key="strategy-live-stop",
                    on_click=on_stop,
                )
            )
    return ft.Container(
        key="strategy-banner",
        bgcolor=bgcolor,
        border_radius=4,
        padding=ft.Padding.symmetric(horizontal=8, vertical=5),
        content=ft.Row(
            spacing=8,
            controls=controls,
        ),
    )


def _build_group_panel(state: Any) -> ft.Control:
    """Pre-declared hook for the grouping workstream (§13.4)."""
    try:
        from ..components.group_panel import build_group_panel
    except ModuleNotFoundError as exc:
        if (exc.name or "").rsplit(".", 1)[-1] != "group_panel":
            raise
    else:
        return build_group_panel(state)

    return ft.Container(
        key="group-panel",
        padding=12,
        border_radius=4,
        bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
        content=ft.Column(
            spacing=6,
            controls=[
                ft.Text("Strategy groups", size=14, weight=ft.FontWeight.BOLD),
                ft.Text(
                    "Select legs on the left, then create a group here. The grouping "
                    "panel is delivered by the grouping workstream (t_d4dbbb51).",
                    key="group-panel-placeholder",
                    size=12,
                    color=ft.Colors.GREY_700,
                ),
            ],
        ),
    )


def _open_ib_status(page: ft.Page, state: Any) -> None:
    """Pre-declared hook for the IB workstream (§13.4)."""
    service = getattr(state, "live_service", None)
    try:
        from ..components.ib_status_dialog import open_ib_status_dialog
    except ModuleNotFoundError as exc:
        if (exc.name or "").rsplit(".", 1)[-1] != "ib_status_dialog":
            raise
        state.set_status("IB status dialog is delivered by the IB workstream (t_7c1db41c).")
        page.update()
        return

    if service is None:
        # ``main()`` always builds the service; without it there is no live status
        # to report (fixture-less tests and the pre-main boot path).
        state.set_status("IB status unavailable — the live-data service is not running.")
        page.update()
        return
    open_ib_status_dialog(page, service)


def build_strategy_view(page: ft.Page) -> ft.Control:
    state = get_state()
    table = ContractTableView(state, page)
    state.contract_table = table

    banner_slot = ft.Container(key="strategy-banner-slot")
    # ``selection-count`` is pinned to the group panel's summary (§10.4); the strip
    # uses its own keys so ``page.get_control`` is never ambiguous.
    selection_text = ft.Text("", key="selection-strip", size=12, weight=ft.FontWeight.BOLD)
    detail_text = ft.Text("", key="selection-detail", size=12, color=ft.Colors.GREY_700)
    status_line = ft.Text(state.status, key="strategy-status", size=12, color=ft.Colors.GREY_800)

    def render_banner() -> None:
        banner_slot.content = build_status_banner(state, on_stop_live)

    def refresh_strip(message: str | None = None) -> None:
        """Recompute the selection strip + banner.  Never flushes (§2.3)."""
        selected = state.selected_legs()
        groups = len(getattr(state, "groups", None) or [])
        legs = state.projected_legs()
        unresolved = sum(1 for leg in legs if leg.valuation == "UNRESOLVED")

        if selected:
            results = [resolve_leg_pnl(leg) for leg in selected]
            known = [
                result.pnl_dollars for result in results if result.pnl_dollars is not None
            ]
            if known:
                text, _ = format_cell(sum(known), "money")
                prefix = "" if len(known) == len(selected) else "≈"
                pl_label = f"open P/L {prefix}{text}"
            else:
                pl_label = f"open P/L {EMPTY}"
            selection_text.value = f"{len(selected)} leg(s) selected · {pl_label}"
            detail_text.value = (
                f"{unresolved} unresolved · {groups} group(s) · "
                f"{len(legs)} leg(s) in the book"
            )
            selection_text.color = ft.Colors.BLUE_900
        else:
            selection_text.value = "Select legs to begin"
            selection_text.color = ft.Colors.GREY_700
            detail_text.value = f"{unresolved} unresolved · {groups} group(s)"

        if message is not None:
            state.set_status(message)
        status_line.value = state.status
        render_banner()

    def on_stop_live(_event: Any = None) -> None:
        """Explicit stop: drop the 1 s focus and return to the normal cadence."""
        if state.stop_live_refresh():
            refresh_strip("Live refresh stopped")
        else:
            refresh_strip("Live refresh is not running")
        page.update()

    table.on_selection_change = refresh_strip
    state.strategy_refresh = refresh_strip

    # ------------------------------------------------------------------ actions
    def flush(message: str | None = None) -> None:
        refresh_strip(message)
        page.update()

    def on_clear_selection(_event: Any) -> None:
        state.clear_selection()
        table.update_selection(state.selection)
        flush("Selection cleared")

    def on_refresh(_event: Any) -> None:
        service = getattr(state, "live_service", None)
        refresher = getattr(service, "refresh_once", None)
        if callable(refresher):
            page.run_task(refresher)
            flush("Refreshing quotes…")
            return
        table.update_market(state.projected_legs())
        flush("Re-read cached quotes (no live service attached)")

    def on_resolve(_event: Any) -> None:
        service = getattr(state, "live_service", None)
        resolver = getattr(service, "resolve_contracts", None)
        if callable(resolver):
            page.run_task(resolver)
            flush("Resolving contracts…")
            return
        flush("Contract resolution needs the IB integration (t_7c1db41c)")

    def on_ib_status(_event: Any) -> None:
        _open_ib_status(page, state)

    toolbar = ft.Row(
        wrap=True,
        spacing=8,
        run_spacing=8,
        controls=[
            ft.FilledButton(
                "Refresh now", key="strategy-refresh", icon=ft.Icons.REFRESH, on_click=on_refresh
            ),
            ft.Button(
                "Resolve contracts",
                key="resolve-contracts",
                icon=ft.Icons.TRAVEL_EXPLORE,
                on_click=on_resolve,
            ),
            ft.Button(
                "IB status…", key="ib-status", icon=ft.Icons.CLOUD_QUEUE, on_click=on_ib_status
            ),
            ft.Button("Settings…", key="ib-settings", icon=ft.Icons.SETTINGS, on_click=on_ib_status),
            ft.VerticalDivider(width=1),
            ft.Button(
                "Clear selection",
                key="clear-selection",
                icon=ft.Icons.CLEAR_ALL,
                on_click=on_clear_selection,
            ),
        ],
    )

    strip = ft.Row(
        spacing=14,
        wrap=True,
        controls=[ft.Icon(ft.Icons.CHECKLIST, size=15, color=ft.Colors.BLUE_900), selection_text, detail_text],
    )

    panel = _build_group_panel(state)
    panel_column = ft.Column(
        expand=True,
        scroll=ft.ScrollMode.AUTO,
        spacing=8,
        controls=[panel],
    )

    body = ft.Row(
        expand=True,
        spacing=8,
        controls=[
            ft.Container(content=table.control, expand=3, padding=0),
            ft.Container(content=panel_column, expand=2, padding=0),
        ],
    )

    render_banner()
    refresh_strip()

    return ft.Column(
        expand=True,
        spacing=6,
        controls=[
            ft.Text(TITLE, key="strategy-title", size=18, weight=ft.FontWeight.BOLD),
            toolbar,
            banner_slot,
            strip,
            body,
            status_line,
        ],
    )
