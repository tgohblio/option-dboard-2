"""Strategy group panel (architecture §10.4).

The right-hand pane of ``/strategies``: a create/edit card driven by the
checkbox selection, then one card per group with its members and aggregate P/L.

Design rules implemented here:

* **In-place ticks** — ``update_totals`` only mutates the bound ``ft.Text`` values
  and calls ``page.update()`` once; group cards are rebuilt only on structural
  change (create/delete/membership/rename), never on a market tick (§10.5).
* **One writer** — every mutation goes through ``AppState``'s ``GroupsMixin``;
  the panel never appends to ``state.groups`` itself.
* **Every actionable control has a key** (``group-create``, ``group-card-<id>``,
  ``group-total-<id>`` …) so ``StubPage`` tests can drive the real widgets.
"""

from __future__ import annotations

from typing import Any, Callable

import flet as ft

from .. import pnl as pnl_mod
from ..formatting import format_cell
from ..groups_state import GroupError
from ..models import StockLeg, StrategyGroup
from ..strategies import default_name, list_templates

__all__ = ["GroupPanel", "build_group_panel"]

_COLORS = {
    "LIVE": ft.Colors.GREEN_700,
    "MIXED": ft.Colors.ORANGE_800,
    "INDICATIVE": ft.Colors.GREY_700,
}


def build_group_panel(state: Any) -> ft.Control:
    """Entry point used by ``strategy_view`` — returns the panel control.

    Also registers the panel's in-place tick hook: ``AppState.apply_market_update``
    calls ``state.strategy_refresh`` once per tick and flushes once, so wrapping the
    view's strip refresh here keeps the group totals moving without a second
    ``page.update()`` (architecture §10.5).
    """
    panel = GroupPanel(state)
    _install_tick_hook(state, panel)
    setattr(state, "group_panel", panel)
    return panel.build()


def _install_tick_hook(state: Any, panel: "GroupPanel") -> None:
    previous = getattr(state, "strategy_refresh", None)
    if getattr(previous, "_group_panel_hook", False):
        # Re-building the panel must not stack wrappers (visible after navigation).
        previous = getattr(previous, "_wrapped_strategy_refresh", None)

    def refresh_all(*args: Any, **kwargs: Any) -> None:
        if callable(previous):
            previous(*args, **kwargs)
        panel.update_totals()

    refresh_all._group_panel_hook = True  # type: ignore[attr-defined]
    refresh_all._wrapped_strategy_refresh = previous  # type: ignore[attr-defined]
    state.strategy_refresh = refresh_all


def _num(text: str | None) -> float | None:
    cleaned = (text or "").strip().replace(",", "").replace("$", "")
    if not cleaned:
        return None
    try:
        return float(cleaned)
    except ValueError:
        return None


class GroupPanel:
    """The group builder + group cards + totals strip."""

    def __init__(self, state: Any) -> None:
        self.state = state
        self._name_touched = False
        self._auto_name = ""
        self._totals: dict[str, ft.Text] = {}
        self._risk_texts: dict[str, dict[str, ft.Text]] = {}
        self._build_create_card()
        self.cards_column = ft.Column(key="group-cards", spacing=8)
        self.totals_text = ft.Text("", key="group-totals", size=12, color=ft.Colors.GREY_800)
        self.root = ft.Column(
            [
                self.create_card,
                ft.Divider(height=1),
                self.cards_column,
                self.totals_text,
            ],
            spacing=10,
            scroll=ft.ScrollMode.AUTO,
            expand=True,
        )

    # ------------------------------------------------------------------ build
    def build(self) -> ft.Control:
        self.refresh(update=False)
        return self.root

    def _build_create_card(self) -> None:
        self.template_dropdown = ft.Dropdown(
            key="group-template",
            label="Template",
            width=190,
            value=list_templates()[0].id,
            options=[
                ft.DropdownOption(key=template.id, text=template.name)
                for template in list_templates()
            ],
            on_select=lambda e=None: self._on_template_change(),
        )
        self.name_field = ft.TextField(
            key="group-name",
            label="Group name",
            width=250,
            max_length=60,
            on_change=lambda e: self._on_name_change(),
        )
        self.selection_text = ft.Text(
            "", key="selection-count", size=12, color=ft.Colors.GREY_800
        )
        self.csp_preview = ft.Text("", key="csp-preview", size=12, color=ft.Colors.GREY_800)
        self.cc_shares = ft.TextField(
            key="cc-shares", label="Stock shares", width=110, value="100",
            input_filter=ft.InputFilter(allow=True, regex_string=r"^[0-9.,-]*$"),
        )
        self.cc_basis = ft.TextField(
            key="cc-basis", label="Cost basis", width=110,
            input_filter=ft.InputFilter(allow=True, regex_string=r"^[0-9.,]*$"),
        )
        self.cc_mark = ft.TextField(
            key="cc-mark", label="Stock mark", width=110,
            input_filter=ft.InputFilter(allow=True, regex_string=r"^[0-9.,]*$"),
        )
        self.cc_coverage = ft.Text(
            "", key="cc-coverage", size=12, color=ft.Colors.GREY_800
        )
        self.cc_row = ft.Row(
            [self.cc_shares, self.cc_basis, self.cc_mark], spacing=8, visible=False
        )
        self.issues_column = ft.Column(key="group-issues", spacing=2)
        self.create_button = ft.FilledButton(
            "Create group", key="group-create", on_click=lambda e=None: self._on_submit()
        )
        self.cancel_edit_button = ft.TextButton(
            "Cancel edit", key="group-edit-cancel", visible=False,
            on_click=lambda e=None: self._cancel_edit(),
        )
        self.heading = ft.Text(
            "Create group", key="group-form-title", weight=ft.FontWeight.BOLD
        )
        self.create_card = ft.Card(
            key="group-create-card",
            content=ft.Container(
                padding=10,
                content=ft.Column(
                    [
                        self.heading,
                        self.selection_text,
                        ft.Row([self.template_dropdown, self.name_field], spacing=8, wrap=True),
                        self.cc_row,
                        self.cc_coverage,
                        self.csp_preview,
                        self.issues_column,
                        ft.Row([self.create_button, self.cancel_edit_button], spacing=8),
                    ],
                    spacing=8,
                    tight=True,
                ),
            ),
        )

    # --------------------------------------------------------------- state io
    def _selected_legs(self) -> list[Any]:
        provider = getattr(self.state, "selected_legs", None)
        if callable(provider):
            return list(provider())
        index = getattr(self.state, "leg_index", lambda: {})()
        selection = getattr(self.state, "selection", set()) or set()
        return [index[leg_id] for leg_id in sorted(selection) if leg_id in index]

    def _leg_index(self) -> dict[str, Any]:
        return self.state.leg_index()

    def _group_pnls(self) -> tuple[pnl_mod.GroupPnl, ...]:
        return pnl_mod.portfolio_pnl(self.state.groups, self._leg_index())

    def _page(self) -> ft.Page | None:
        return getattr(self.state, "page", None)

    def _flush(self) -> None:
        page = self._page()
        if page is not None:
            page.update()

    def _notify(self, message: str) -> None:
        setter = getattr(self.state, "set_status", None)
        if callable(setter):
            setter(message)

    # -------------------------------------------------------------- selection
    def _selection_summary(self) -> str:
        selected = len(self._selected_legs())
        grouped = len(self._grouped_leg_ids())
        total = len(self._leg_index())
        unassigned = max(total - grouped, 0)
        if selected == 0:
            return f"Select legs to begin · {grouped} grouped · {unassigned} unassigned"
        return f"{selected} selected · {grouped} grouped · {unassigned} unassigned"

    def _grouped_leg_ids(self) -> set[str]:
        provider = getattr(self.state, "grouped_leg_ids", None)
        if callable(provider):
            return set(provider())
        return {leg_id for group in self.state.groups for leg_id in group.leg_ids}

    def _stock_leg(self) -> StockLeg | None:
        if self.template_dropdown.value != "covered_call":
            return None
        symbol = ""
        legs = self._selected_legs()
        if legs:
            symbol = str(getattr(legs[0], "root", "") or "")
        shares = _num(self.cc_shares.value)
        basis = _num(self.cc_basis.value)
        if not symbol or shares is None or basis is None:
            return None
        return StockLeg(
            symbol=symbol,
            shares=shares,
            entry_price=basis,
            mark=_num(self.cc_mark.value),
        )

    # ------------------------------------------------------------- validation
    def _current_validation(self):
        template_id = self.template_dropdown.value or ""
        legs = self._selected_legs()
        exclude = getattr(self.state, "group_edit_id", None)
        return self.state.validate_new_group(
            template_id,
            self.name_field.value,
            [leg.leg_id for leg in legs],
            self._stock_leg(),
            exclude_group_id=exclude,
        )

    def _on_template_change(self) -> None:
        self._autofill_name()
        self.refresh()

    def _on_name_change(self) -> None:
        self._name_touched = bool((self.name_field.value or "").strip())

    def _autofill_name(self) -> None:
        template_id = self.template_dropdown.value or ""
        legs = self._selected_legs()
        generated = default_name(template_id, legs) if legs else ""
        current = (self.name_field.value or "").strip()
        if not self._name_touched or current == self._auto_name:
            self.name_field.value = generated
            self._auto_name = generated

    # ------------------------------------------------------------------ render
    def refresh(self, update: bool = True) -> None:
        """Rebuild the create card state and every group card (structural change)."""
        self._autofill_name()
        self.selection_text.value = self._selection_summary()
        template_id = self.template_dropdown.value or ""
        editing = getattr(self.state, "group_edit_id", None) is not None
        self.heading.value = "Edit group" if editing else "Create group"
        self.create_button.text = "Save changes" if editing else "Create group"
        self.cancel_edit_button.visible = editing
        self.cc_row.visible = template_id == "covered_call"
        self._render_template_hints(template_id)
        self._render_issues()
        self._render_cards()
        self._render_totals()
        if update:
            self._flush()

    def _render_template_hints(self, template_id: str) -> None:
        legs = self._selected_legs()
        if template_id == "csp" and legs:
            probe = StrategyGroup(
                id="preview",
                name="preview",
                template_id="csp",
                leg_ids=[leg.leg_id for leg in legs],
            )
            risk = pnl_mod.group_pnl(probe, self._leg_index()).risk
            parts: list[str] = []
            if risk.collateral is not None:
                parts.append(f"Collateral {format_cell(risk.collateral, 'dollar')[0]}")
            if risk.max_loss is not None:
                parts.append(f"max loss {format_cell(risk.max_loss, 'dollar')[0]}")
            if risk.break_even is not None:
                parts.append(f"break-even {risk.break_even:,.2f}")
            self.csp_preview.value = " · ".join(parts) or "Collateral —"
            self.csp_preview.visible = True
        else:
            self.csp_preview.value = ""
            self.csp_preview.visible = False

        if template_id == "covered_call" and legs:
            leg = legs[0]
            shares = _num(self.cc_shares.value) or 0.0
            needed = abs(float(leg.quantity or 0.0)) * int(leg.multiplier or 100)
            if needed <= 0:
                self.cc_coverage.value = "Coverage n/a"
            else:
                ratio = shares / needed
                label = "Covered" if ratio >= 1 - 1e-9 else "Partial"
                if shares <= 0:
                    label = "Uncovered"
                self.cc_coverage.value = f"{label} {ratio:.2f}×"
            self.cc_coverage.visible = True
        else:
            self.cc_coverage.value = ""
            self.cc_coverage.visible = False

    def _render_issues(self) -> None:
        if not self._selected_legs():
            self.issues_column.controls = [
                ft.Text(
                    "Select legs to begin.",
                    key="issue-NO_LEGS",
                    size=11,
                    color=ft.Colors.GREY_700,
                )
            ]
            self.create_button.disabled = True
            return
        result = self._current_validation()
        controls: list[ft.Control] = []
        for issue in result.errors:
            controls.append(
                ft.Text(f"● {issue.message}", size=11, color=ft.Colors.RED_700, key=f"issue-{issue.code}")
            )
        for issue in result.warnings:
            controls.append(
                ft.Text(
                    f"▲ {issue.message}",
                    size=11,
                    color=ft.Colors.ORANGE_800,
                    key=f"issue-{issue.code}",
                )
            )
        self.issues_column.controls = controls
        self.create_button.disabled = not result.ok

    def _render_cards(self) -> None:
        pnls = self._group_pnls()
        index = self._leg_index()
        cards: list[ft.Control] = []
        self._totals = {}
        self._risk_texts = {}
        if not pnls:
            cards.append(
                ft.Text(
                    "No strategy groups yet — select legs above to build one.",
                    key="group-empty",
                    size=12,
                    color=ft.Colors.GREY_700,
                )
            )
        for group, group_pnl in zip(self.state.groups, pnls):
            cards.append(self._build_group_card(group, group_pnl, index))
        self.cards_column.controls = cards

    def _build_group_card(
        self, group: StrategyGroup, group_pnl: pnl_mod.GroupPnl, index: dict[str, Any]
    ) -> ft.Control:
        total_text, total_color = self._total_text(group_pnl)
        self._totals[group.id] = ft.Text(
            total_text, key=f"group-total-{group.id}", size=18, weight=ft.FontWeight.BOLD,
            color=total_color,
        )
        basis = ft.Text(
            f"basis {group_pnl.basis}", size=11, color=_COLORS.get(group_pnl.basis, ft.Colors.GREY_700)
        )
        open_text, _ = format_cell(group_pnl.open_pl, "money")
        stock_text, _ = format_cell(group_pnl.stock_pl, "money")
        roll_text, _ = format_cell(group_pnl.realized_pl, "money")
        subtitle = ft.Text(
            f"open {open_text} · stock {stock_text} · roll {roll_text} · "
            f"{group_pnl.complete_leg_count}/{group_pnl.leg_count} complete",
            size=11,
            color=ft.Colors.GREY_800,
            key=f"group-sub-{group.id}",
        )

        risk_texts: dict[str, ft.Text] = {}
        for label, value in (
            ("collateral", group_pnl.risk.collateral),
            ("max_profit", group_pnl.risk.max_profit),
            ("max_loss", group_pnl.risk.max_loss),
            ("break_even", group_pnl.risk.break_even),
        ):
            display = format_cell(value, "money")[0] if value is not None else "—"
            risk_texts[label] = ft.Text(
                f"{label.replace('_', ' ')} {display}",
                size=11,
                color=ft.Colors.GREY_700,
                key=f"group-risk-{label}-{group.id}",
            )
        self._risk_texts[group.id] = risk_texts

        warnings_row = ft.Row(
            [
                ft.Text(f"▲ {code}", size=10, color=ft.Colors.ORANGE_800)
                for code in group_pnl.warnings
            ],
            spacing=8,
            wrap=True,
        )

        editing = getattr(self.state, "group_edit_id", None) == group.id
        members = self._build_members(group, index, editing)

        return ft.Card(
            key=f"group-card-{group.id}",
            content=ft.Container(
                padding=10,
                content=ft.Column(
                    [
                        ft.Row(
                            [
                                ft.Text(group.name, weight=ft.FontWeight.BOLD, size=14),
                                ft.Text(f"[{group.template_id}]", size=11, color=ft.Colors.GREY_700),
                                self._totals[group.id],
                                basis,
                            ],
                            spacing=8,
                            wrap=True,
                        ),
                        subtitle,
                        ft.Row(list(risk_texts.values()), spacing=12, wrap=True),
                        warnings_row,
                        members,
                        ft.Row(
                            [
                                ft.TextButton(
                                    "Edit",
                                    key=f"group-edit-{group.id}",
                                    on_click=lambda e, g=group: self._begin_edit(g),
                                ),
                                ft.TextButton(
                                    "Rename",
                                    key=f"group-rename-{group.id}",
                                    on_click=lambda e, g=group: self._rename(g),
                                ),
                                ft.TextButton(
                                    "Delete…",
                                    key=f"group-delete-{group.id}",
                                    on_click=lambda e, g=group: self._delete(g),
                                ),
                            ],
                            spacing=4,
                        ),
                    ],
                    spacing=6,
                    tight=True,
                ),
            ),
        )

    def _build_members(
        self, group: StrategyGroup, index: dict[str, Any], editing: bool
    ) -> ft.Control:
        rows: list[ft.Control] = []
        for leg_id in group.leg_ids:
            leg = index.get(leg_id)
            if leg is None:
                rows.append(
                    ft.Text(f"{leg_id} — missing", size=11, color=ft.Colors.RED_700)
                )
                continue
            leg_pnl = pnl_mod.leg_pnl(leg)
            amount, color = format_cell(leg_pnl.pnl_dollars, "money")
            entry, _ = format_cell(leg_pnl.entry_price, "money_simple")
            mark, _ = format_cell(leg_pnl.current_value, "money_simple")
            rows.append(
                ft.Row(
                    [
                        ft.Text(f"{leg.display_symbol or '—'}", size=11, width=130),
                        ft.Text(leg.side, size=11, width=52),
                        ft.Text(f"{leg.quantity:g}", size=11, width=40),
                        ft.Text(f"E {entry}", size=11, width=64),
                        ft.Text(f"M {mark}", size=11, width=64),
                        ft.Text(amount, size=11, color=color, width=80),
                        ft.Text(leg_pnl.valuation, size=10, color=ft.Colors.GREY_600, width=64),
                        ft.TextButton(
                            "Remove",
                            key=f"leg-remove-{group.id}-{leg_id}",
                            visible=editing,
                            on_click=lambda e, g=group, lid=leg_id: self._remove_member(g, lid),
                        ),
                    ],
                    spacing=6,
                    wrap=True,
                )
            )
        return ft.ExpansionTile(
            key=f"group-members-{group.id}",
            title=ft.Text(f"{len(group.leg_ids)} leg(s)", size=12),
            expanded=True,
            controls=[ft.Column(rows, spacing=2, tight=True)] if rows else [],
        )

    # ---------------------------------------------------------------- totals
    def _total_text(self, group_pnl: pnl_mod.GroupPnl) -> tuple[str, str]:
        text, color = format_cell(group_pnl.total_pl, "money")
        incomplete = "INCOMPLETE_LEGS" in group_pnl.warnings or (
            group_pnl.complete_leg_count < group_pnl.leg_count
        )
        if group_pnl.total_pl is not None and incomplete:
            return f"≈ {text}", color
        return text, color

    def _render_totals(self) -> None:
        pnls = self._group_pnls()
        totals = [item.total_pl for item in pnls if item.total_pl is not None]
        total_pl = sum(totals) if totals else None
        amount, _ = format_cell(total_pl, "money")
        index = self._leg_index()
        live = sum(
            1
            for item in pnls
            for leg_id in self._group_leg_ids(item.group_id)
            if getattr(index.get(leg_id), "valuation", "") == "LIVE"
        )
        legs = sum(item.leg_count for item in pnls)
        self.totals_text.value = f"Groups: {len(pnls)} · Total P/L {amount} · Live legs {live}/{legs}"

    def _group_leg_ids(self, group_id: str) -> list[str]:
        for group in self.state.groups:
            if group.id == group_id:
                return list(group.leg_ids)
        return []

    def update_totals(self, flush: bool = False) -> None:
        """Recompute every total in place after a market tick.

        Mutates the bound ``ft.Text`` values only.  ``flush=True`` also calls
        ``page.update()``.  The normal path leaves flushing to
        ``AppState.apply_market_update`` so a tick produces exactly one update
        (architecture §10.5).
        """
        pnls = self._group_pnls()
        for group_pnl in pnls:
            control = self._totals.get(group_pnl.group_id)
            if control is not None:
                text, color = self._total_text(group_pnl)
                control.value = text
                control.color = color
            risk_texts = self._risk_texts.get(group_pnl.group_id) or {}
            for label, value in (
                ("collateral", group_pnl.risk.collateral),
                ("max_profit", group_pnl.risk.max_profit),
                ("max_loss", group_pnl.risk.max_loss),
                ("break_even", group_pnl.risk.break_even),
            ):
                control = risk_texts.get(label)
                if control is not None:
                    control.value = (
                        f"{label.replace('_', ' ')} {format_cell(value, 'money')[0]}"
                        if value is not None
                        else f"{label.replace('_', ' ')} —"
                    )
        self._render_totals()
        if flush:
            self._flush()

    # -------------------------------------------------------------- actions
    def _on_submit(self) -> None:
        editing_id = getattr(self.state, "group_edit_id", None)
        template_id = self.template_dropdown.value or ""
        legs = self._selected_legs()
        leg_ids = [leg.leg_id for leg in legs]
        stock = self._stock_leg()
        try:
            if editing_id:
                self.state.update_group(
                    editing_id,
                    name=self.name_field.value,
                    leg_ids=leg_ids,
                    stock=stock,
                    clear_stock=stock is None,
                )
                remaining = self.state.find_group(editing_id)
                watch_ids = list(remaining.leg_ids) if remaining is not None else []
                message = "Group updated"
                if remaining is None:
                    # Removing the last member deletes the group; stop the watch.
                    self.state.stop_live_refresh()
            else:
                group = self.state.create_group(
                    template_id, self.name_field.value or "", leg_ids, stock
                )
                watch_ids = leg_ids
                message = f"Created “{group.name}”"
        except GroupError as exc:
            self._render_issues()
            self._notify(f"{exc.code}: {exc.message}")
            self._flush()
            return

        if watch_ids:
            # Confirmation starts the live watch on the confirmed legs.  A new
            # confirmation replaces the previous focus instead of stacking one.
            if self.state.start_live_refresh(watch_ids):
                message = f"{message} · live refresh every 1s"
        elif editing_id:
            self.state.stop_live_refresh()

        self._reset_form()
        self._notify(message)
        # Re-render the strip/banner so the Live indicator reflects the new focus,
        # then rebuild the group cards (structural change).
        if callable(getattr(self.state, "strategy_refresh", None)):
            self.state.strategy_refresh()
        self.refresh()

    def _reset_form(self) -> None:
        self.state.group_edit_id = None
        self._name_touched = False
        self._auto_name = ""
        self.name_field.value = ""
        self.cc_basis.value = ""
        self.cc_mark.value = ""
        self.cc_shares.value = "100"

    def _begin_edit(self, group: StrategyGroup) -> None:
        self.state.group_edit_id = group.id
        self.template_dropdown.value = group.template_id
        self.name_field.value = group.name
        self._name_touched = True
        self._auto_name = ""
        stock = group.stock_leg
        if stock is not None:
            self.cc_shares.value = f"{stock.shares:g}"
            self.cc_basis.value = f"{stock.entry_price:g}"
            self.cc_mark.value = "" if stock.mark is None else f"{stock.mark:g}"
        self.state.set_selection(group.leg_ids)
        self.refresh()

    def _cancel_edit(self) -> None:
        self._reset_form()
        self.state.clear_selection()
        self.refresh()

    def _remove_member(self, group: StrategyGroup, leg_id: str) -> None:
        remaining = [current for current in group.leg_ids if current != leg_id]
        try:
            self.state.update_group(group.id, leg_ids=remaining)
        except GroupError as exc:
            self._notify(f"{exc.code}: {exc.message}")
        else:
            # Membership changes are applied immediately, so the edit session ends.
            self.state.group_edit_id = None
            self._reset_form()
            self.state.clear_selection()
            self._notify("Leg removed from group")
        self.refresh()

    def _rename(self, group: StrategyGroup) -> None:
        from .group_dialog import open_rename_group_dialog

        page = self._page()
        if page is None:
            return
        open_rename_group_dialog(page, self.state, group, on_saved=self._on_dialog_saved)

    def _delete(self, group: StrategyGroup) -> None:
        from .group_dialog import open_delete_group_dialog

        page = self._page()
        if page is None:
            return
        open_delete_group_dialog(page, self.state, group, on_deleted=self._on_dialog_saved)

    def _on_dialog_saved(self) -> None:
        if getattr(self.state, "group_edit_id", None) is not None:
            self._reset_form()
        self.refresh()
