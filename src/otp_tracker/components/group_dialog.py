"""Dialogs for the strategy-group panel (architecture §10.4).

Three small dialogs, all closing declaratively (``dialog.open = False``) — never
``page.pop_dialog()`` inside a handler that also changes page content, which is a
verified Flet bug (§10.5).

* edit   — name, realised P/L and the optional stock leg of an existing group;
* rename — just the name (a rename must never disturb membership);
* delete — confirmation; deleting a group keeps its legs.

``state`` is an ``AppState`` (which carries :class:`GroupsMixin`).  The dialogs
never mutate ``groups`` directly — they call the mixin and then ``on_saved`` so the
panel can rebind.
"""

from __future__ import annotations

from typing import Any, Callable

import flet as ft

from ..groups_state import GroupError
from ..models import StockLeg, StrategyGroup

__all__ = [
    "open_group_edit_dialog",
    "open_rename_group_dialog",
    "open_delete_group_dialog",
]


def _num(text: str | None) -> float | None:
    cleaned = (text or "").strip().replace(",", "").replace("$", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


def _close(dialog: ft.AlertDialog, page: ft.Page) -> None:
    dialog.open = False
    page.update()


def open_group_edit_dialog(
    page: ft.Page,
    state: Any,
    group: StrategyGroup,
    *,
    on_saved: Callable[[], None] | None = None,
) -> ft.AlertDialog:
    """Edit name / realised P/L / stock coverage of ``group``."""
    name_field = ft.TextField(
        key="group-dialog-name", label="Name", value=group.name, width=280, max_length=60
    )
    realized_field = ft.TextField(
        key="group-dialog-realized",
        label="Realised P/L (roll credits)",
        value=f"{group.realized_pl:g}",
        width=180,
        helper="From the workbook's rolling P/L when mirrored from a block",
    )
    stock = group.stock_leg
    stock_symbol = ft.TextField(
        key="group-dialog-stock-symbol",
        label="Stock symbol",
        value=stock.symbol if stock else "",
        width=110,
        hint_text="AMD",
    )
    stock_shares = ft.TextField(
        key="group-dialog-stock-shares",
        label="Shares",
        value="" if not stock else f"{stock.shares:g}",
        width=110,
        input_filter=ft.InputFilter(allow=True, regex_string=r"^[0-9.,-]*$"),
    )
    stock_basis = ft.TextField(
        key="group-dialog-stock-basis",
        label="Cost basis",
        value="" if not stock else f"{stock.entry_price:g}",
        width=110,
        input_filter=ft.InputFilter(allow=True, regex_string=r"^[0-9.,-]*$"),
    )
    stock_mark = ft.TextField(
        key="group-dialog-stock-mark",
        label="Stock mark",
        value="" if not stock or stock.mark is None else f"{stock.mark:g}",
        width=110,
        input_filter=ft.InputFilter(allow=True, regex_string=r"^[0-9.,-]*$"),
        helper="Blank = unknown (stock P/L shown as —)",
    )
    error_text = ft.Text("", key="group-dialog-error", size=12, color=ft.Colors.RED_700)

    def _save() -> None:
        shares = _num(stock_shares.value)
        symbol = (stock_symbol.value or "").strip().upper()
        basis = _num(stock_basis.value)
        stock_leg: StockLeg | None = None
        clear_stock = not symbol and shares is None
        if symbol or shares is not None:
            if not symbol:
                error_text.value = "A stock leg needs a symbol."
                page.update()
                return
            stock_leg = StockLeg(
                symbol=symbol,
                shares=shares or 0.0,
                entry_price=basis or 0.0,
                mark=_num(stock_mark.value),
                conid=group.stock_leg.conid if group.stock_leg else None,
            )
        try:
            state.update_group(
                group.id,
                name=name_field.value,
                stock=stock_leg,
                clear_stock=clear_stock,
                realized_pl=_num(realized_field.value) or 0.0,
            )
        except GroupError as exc:
            error_text.value = exc.message
            page.update()
            return
        dialog.open = False
        if on_saved is not None:
            on_saved()
        page.update()

    dialog = ft.AlertDialog(
        key="group-dialog",
        modal=True,
        title=ft.Text(f"Edit “{group.name}”"),
        content=ft.Container(
            width=620,
            content=ft.Column(
                [
                    ft.Row([name_field, realized_field], spacing=12),
                    ft.Text("Stock coverage (covered call)", size=12, weight=ft.FontWeight.BOLD),
                    ft.Row([stock_symbol, stock_shares, stock_basis, stock_mark], spacing=8),
                    error_text,
                ],
                tight=True,
                spacing=10,
            ),
        ),
        actions=[
            ft.TextButton(
                "Cancel", key="group-dialog-cancel", on_click=lambda e: _close(dialog, page)
            ),
            ft.FilledButton("Save", key="group-dialog-save", on_click=lambda e: _save()),
        ],
    )
    page.show_dialog(dialog)
    return dialog


def open_rename_group_dialog(
    page: ft.Page,
    state: Any,
    group: StrategyGroup,
    *,
    on_saved: Callable[[], None] | None = None,
) -> ft.AlertDialog:
    """Rename a group without touching membership, stock or realised P/L."""
    name_field = ft.TextField(
        key="group-rename-field", label="Group name", value=group.name, width=320, max_length=60
    )
    error_text = ft.Text("", key="group-rename-error", size=12, color=ft.Colors.RED_700)

    def _save() -> None:
        try:
            state.rename_group(group.id, name_field.value or "")
        except GroupError as exc:
            error_text.value = exc.message
            page.update()
            return
        dialog.open = False
        if on_saved is not None:
            on_saved()
        page.update()

    dialog = ft.AlertDialog(
        key="group-rename-dialog",
        modal=True,
        title=ft.Text("Rename group"),
        content=ft.Column([name_field, error_text], tight=True, spacing=8),
        actions=[
            ft.TextButton(
                "Cancel", key="group-rename-cancel", on_click=lambda e: _close(dialog, page)
            ),
            ft.FilledButton("Save", key="group-rename-save", on_click=lambda e: _save()),
        ],
    )
    page.show_dialog(dialog)
    return dialog


def open_delete_group_dialog(
    page: ft.Page,
    state: Any,
    group: StrategyGroup,
    *,
    on_deleted: Callable[[], None] | None = None,
) -> ft.AlertDialog:
    """Confirm deletion.  Legs and positions are never touched (§6.3 rule 5)."""
    error_text = ft.Text("", key="group-delete-error", size=12, color=ft.Colors.RED_700)

    def _confirm() -> None:
        try:
            state.delete_group(group.id)
        except GroupError as exc:
            error_text.value = exc.message
            page.update()
            return
        dialog.open = False
        if on_deleted is not None:
            on_deleted()
        page.update()

    dialog = ft.AlertDialog(
        key="group-delete-dialog",
        modal=True,
        title=ft.Text(f"Delete “{group.name}”?"),
        content=ft.Column(
            [
                ft.Text(
                    "The legs stay in the portfolio; only the group is removed.", size=12
                ),
                error_text,
            ],
            tight=True,
            spacing=6,
        ),
        actions=[
            ft.TextButton(
                "Cancel", key="group-delete-cancel", on_click=lambda e: _close(dialog, page)
            ),
            ft.FilledButton("Delete", key="group-delete-confirm", on_click=lambda e: _confirm()),
        ],
    )
    page.show_dialog(dialog)
    return dialog
