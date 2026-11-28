"""Contract table for the Strategies screen (architecture §7, §10.3, §10.5).

One row per normalized :class:`~otp_tracker.legs.OptionLeg`, with an explicit
per-row checkbox (never ``show_checkbox_column``) so every row has a stable key,
a deterministic disabled state for already-grouped legs, and a testable control.

Two update disciplines coexist here and must not be mixed (§10.5):

* **structural** changes (import, add/remove leg, group membership) call
  :meth:`ContractTableView.rebuild`, which reassigns ``control.rows``;
* **ticks and checkbox toggles** call :meth:`update_market` /
  :meth:`update_selection`, which mutate the already-bound ``ft.Text`` /
  ``ft.Checkbox`` / ``fdt.DataRow2`` instances in place and never rebind rows —
  that is what keeps the scroll position and the focused control stable.

The table owns no domain state: membership of the selection lives in
``AppState.selection`` and every number is recomputed from the projection.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from typing import Any, Callable, Iterable, Sequence

import flet as ft
import flet_datatable2 as fdt

from ..formatting import EMPTY, format_cell
from ..legs import OptionLeg, index_by_id

__all__ = [
    "COLUMNS",
    "ColumnSpec",
    "ContractTableView",
    "SELECTED_TINT",
    "build_columns",
    "resolve_leg_pnl",
]

#: Row tint for a selected leg (§7 "Highlight").
SELECTED_TINT = "#E8F0FE"

_GROUP_CHIP_BG = "#E3F2FD"
_MONO = "monospace"

#: Src badge label per valuation state (§10.3 column 14).
_SRC_LABEL = {
    "LIVE": "LIVE",
    "DELAYED": "DLY",
    "FROZEN": "FRZ",
    "CACHED": "CACHE",
    "INTRINSIC": "INT",
    "ENTRY": "ENTRY",
    "UNRESOLVED": "UNRES",
}
_SRC_COLOR = {
    "LIVE": ft.Colors.GREEN_700,
    "DELAYED": "#1565C0",
    "FROZEN": "#EF6C00",
    "CACHED": ft.Colors.GREY_700,
    "INTRINSIC": "#6A1B9A",
    "ENTRY": ft.Colors.GREY_600,
    "UNRESOLVED": ft.Colors.RED_700,
}

#: Valuations whose mark is displayed grey/italic because it is not fresh.
_NOT_FRESH = frozenset({"CACHED", "ENTRY", "INTRINSIC"})


@dataclass(frozen=True)
class ColumnSpec:
    """One header of the contract table (§10.3)."""

    slot: str
    header: str
    width: int
    numeric: bool = False
    tooltip: str = ""


#: The 16 columns, in display order. Widths are the spec's px targets.
COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("select", "", 44, tooltip="Select this leg for strategy grouping"),
    ColumnSpec("symbol", "Symbol", 148, tooltip="OPRA display symbol (tooltip: full OSI)"),
    ColumnSpec("group", "Group", 96, tooltip="Strategy group that already owns this leg"),
    ColumnSpec("underlying", "Und", 64),
    ColumnSpec("expiry", "Expiry", 96, tooltip="Expiration date (tooltip: days to expiry)"),
    ColumnSpec("right", "C/P", 44),
    ColumnSpec("strike", "Strike", 74, True),
    ColumnSpec("qty", "Qty", 64, True, "Contracts, signed (tooltip: signed shares)"),
    ColumnSpec("entry", "Entry", 82, True, "Entry premium per share"),
    ColumnSpec("mark", "Mark", 82, True, "Current value per share"),
    ColumnSpec("bid", "Bid", 74, True),
    ColumnSpec("ask", "Ask", 74, True),
    ColumnSpec("last", "Last", 74, True),
    ColumnSpec("pl", "P/L $", 96, True, "Open P/L in contract dollars"),
    ColumnSpec("src", "Src", 92, False, "Where the current value came from"),
    ColumnSpec("asof", "As of", 74, False, "Exchange timestamp of the quote"),
)


def build_columns() -> list[fdt.DataColumn2]:
    """Build the DataColumn2 list (16 columns, §10.3)."""
    return [
        fdt.DataColumn2(
            label=ft.Text(
                spec.header,
                size=11,
                weight=ft.FontWeight.BOLD,
                no_wrap=True,
                overflow=ft.TextOverflow.CLIP,
            ),
            tooltip=spec.tooltip or None,
            numeric=spec.numeric,
            fixed_width=spec.width,
        )
        for spec in COLUMNS
    ]


# --------------------------------------------------------------------------- #
# P/L resolution
# --------------------------------------------------------------------------- #
@dataclass(frozen=True)
class _PnlView:
    """The three facts the table needs from a leg's P/L."""

    dollars: float | None
    valuation: str
    complete: bool


def resolve_leg_pnl(leg: OptionLeg) -> _PnlView:
    """Per-leg P/L, delegated to ``pnl.leg_pnl`` as soon as that module exists.

    ``pnl.py`` belongs to the grouping workstream (t_d4dbbb51) and is the single
    authority for valuation precedence and for the intrinsic fallback.  While it
    is absent the table still has to render, so a minimal local valuation is used
    — same formula as §5.2, ``(V - E) × signed_shares`` — and it is dropped the
    moment the real module imports.  Never round here; display rounding only.
    """
    try:
        from ..pnl import leg_pnl as authoritative
    except ModuleNotFoundError as exc:
        if (exc.name or "").rsplit(".", 1)[-1] != "pnl":
            raise
    else:
        result = authoritative(leg)
        return _PnlView(
            dollars=result.pnl_dollars,
            valuation=result.valuation,
            complete=result.complete,
        )

    value = leg.mark
    valuation = leg.valuation
    if value is None and leg.underlying_price is not None and leg.strike > 0:
        if leg.right == "CALL":
            value = max(0.0, leg.underlying_price - leg.strike)
        else:
            value = max(0.0, leg.strike - leg.underlying_price)
        valuation = "INTRINSIC"
    if leg.entry_price is None or value is None:
        return _PnlView(dollars=None, valuation=valuation, complete=False)
    return _PnlView(
        dollars=(value - leg.entry_price) * leg.signed_shares,
        valuation=valuation,
        complete=True,
    )


# --------------------------------------------------------------------------- #
# small renderers
# --------------------------------------------------------------------------- #
def _text(
    value: Any,
    fmt: str,
    *,
    size: int = 12,
    color: str | None = None,
    bold: bool = False,
    italic: bool = False,
    tooltip: str | None = None,
    key: str | None = None,
    font_family: str | None = None,
) -> ft.Text:
    text, computed = format_cell(value, fmt)
    return ft.Text(
        text,
        key=key,
        color=color or computed,
        size=size,
        weight=ft.FontWeight.BOLD if bold else None,
        italic=italic,
        tooltip=tooltip,
        no_wrap=True,
        overflow=ft.TextOverflow.CLIP,
        font_family=font_family,
    )


def _set_text(
    control: ft.Text,
    text: str,
    color: str | None = None,
    *,
    italic: bool | None = None,
    tooltip: str | None = None,
) -> None:
    """In-place cell update (never replaces the control, §10.5)."""
    control.value = text
    if color is not None:
        control.color = color
    if italic is not None:
        control.italic = italic
    if tooltip is not None:
        control.tooltip = tooltip


def _qty_text(leg: OptionLeg) -> str:
    return f"{leg.signed_contracts:+g}"


def _qty_tooltip(leg: OptionLeg) -> str:
    return (
        f"{leg.quantity:g} contract(s) × {leg.multiplier} = "
        f"{leg.signed_shares:+g} signed shares"
    )


def _mark_render(leg: OptionLeg, valuation: str) -> tuple[str, str | None, bool]:
    text, color = format_cell(leg.mark, "money")
    if leg.mark is None:
        return text, color, False
    if valuation in _NOT_FRESH or "STALE" in leg.flags:
        return text, ft.Colors.GREY_600, True
    return text, color, False


def _expiry_text(leg: OptionLeg) -> str:
    if leg.expiry == date.min:
        return EMPTY
    return leg.expiry.isoformat()


def _expiry_tooltip(leg: OptionLeg) -> str:
    if leg.expiry == date.min:
        return "Symbol not parsed — expiry unknown"
    days = (leg.expiry - date.today()).days
    return f"{days} DTE" if days >= 0 else f"expired {abs(days)} day(s) ago"


def _asof_text(leg: OptionLeg) -> str:
    return leg.as_of.strftime("%H:%M:%S") if leg.as_of else EMPTY


def _asof_tooltip(leg: OptionLeg) -> str:
    return leg.as_of.isoformat() if leg.as_of else "No live quote received yet"


def _src_render(leg: OptionLeg, valuation: str) -> tuple[str, str]:
    label = _SRC_LABEL.get(valuation, valuation[:5] or EMPTY)
    color = _SRC_COLOR.get(valuation, ft.Colors.GREY_700)
    return label, color


def _src_tooltip(leg: OptionLeg, valuation: str, quality: str | None) -> str:
    parts = [f"Valuation: {valuation}"]
    if quality:
        parts.append(f"IB quality: {quality}")
    if leg.as_of:
        parts.append(f"as of {leg.as_of.isoformat()}")
    if leg.osi:
        parts.append(f"OSI {leg.osi}")
    return " · ".join(parts)


def _disable_reason(leg: OptionLeg, group_name: str | None) -> str | None:
    """Why a leg's checkbox is disabled (§7): grouped or unresolved, else ``None``."""
    if group_name:
        return f"Already in {group_name} — edit that group to change membership"
    if leg.valuation == "UNRESOLVED":
        return "Cannot group: the contract is unresolved (blank or invalid symbol)"
    return None


def _group_name(state: Any, leg_id: str) -> str | None:
    getter = getattr(state, "group_name_for", None)
    if callable(getter):
        return getter(leg_id)
    for group in getattr(state, "groups", ()) or ():
        if leg_id in getattr(group, "leg_ids", ()):
            return getattr(group, "name", None)
    return None


def _quality_for(state: Any, leg_id: str) -> str | None:
    """Raw IBKR ``6509`` quality class of a leg's cached market state."""
    getter = getattr(state, "leg_by_id", None)
    leg = getter(leg_id) if callable(getter) else None
    quality = getattr(getattr(leg, "market", None), "quality", None)
    return None if quality is None else str(quality)


# --------------------------------------------------------------------------- #
# the component
# --------------------------------------------------------------------------- #
class ContractTableView:
    """DataTable2 of option legs with per-row checkbox selection."""

    def __init__(self, state: Any, page: ft.Page | None = None) -> None:
        self.state = state
        self.page = page
        self.legs_by_id: dict[str, OptionLeg] = {}
        self.bindings: dict[str, dict[str, ft.Text]] = {}
        self.row_controls: dict[str, fdt.DataRow2] = {}
        self.checkboxes: dict[str, ft.Checkbox] = {}
        self.on_selection_change: Callable[[], None] | None = None
        self._base_color: dict[str, str | None] = {}

        self.control = fdt.DataTable2(
            key="contract-table",
            columns=build_columns(),
            rows=[],
            fixed_top_rows=1,
            fixed_left_columns=3,
            min_width=1360,
            data_row_height=34,
            heading_row_height=40,
            horizontal_margin=6,
            column_spacing=6,
            divider_thickness=0.5,
            visible_horizontal_scroll_bar=True,
            empty=ft.Text(
                "No option legs — import a workbook or add a leg on Positions.",
                key="contract-table-empty",
            ),
            expand=True,
        )
        self.rebuild(getattr(state, "projected_legs", lambda: [])(), state)

    # ------------------------------------------------------------------ build
    def rebuild(self, legs: Sequence[OptionLeg], state: Any | None = None) -> list[fdt.DataRow2]:
        """Rebuild every row from the projection and rebind the collection."""
        if state is not None:
            self.state = state
        self.legs_by_id = index_by_id(legs)
        self.bindings = {}
        self.row_controls = {}
        self.checkboxes = {}
        self._base_color = {}
        rows = [self._build_row(leg) for leg in legs]
        self.control.rows = rows
        return rows

    def _build_row(self, leg: OptionLeg) -> fdt.DataRow2:
        state = self.state
        leg_id = leg.leg_id
        selected = leg_id in getattr(state, "selection", set())
        group_name = _group_name(state, leg_id)
        reason = _disable_reason(leg, group_name)
        pnl = resolve_leg_pnl(leg)
        valuation = pnl.valuation or leg.valuation

        checkbox = ft.Checkbox(
            key=f"leg-check-{leg_id}",
            value=selected,
            disabled=reason is not None,
            tooltip=reason or f"Select {leg.display_symbol or leg_id} for strategy grouping",
            semantics_label=(
                f"Select {leg.display_symbol or 'row ' + str(leg.sheet_row)} row {leg.sheet_row}"
            ),
            on_change=lambda event, leg_id=leg_id: self._on_toggle(event, leg_id),
        )
        self.checkboxes[leg_id] = checkbox

        symbol = _text(
            leg.display_symbol or EMPTY,
            "text",
            key=f"leg-symbol-{leg_id}",
            font_family=_MONO,
            tooltip=leg.osi or "Unparsed symbol — contract cannot be grouped",
        )

        if group_name:
            group_cell: ft.Control = ft.Container(
                key=f"leg-group-{leg_id}",
                content=ft.Text(
                    group_name,
                    size=10,
                    no_wrap=True,
                    overflow=ft.TextOverflow.ELLIPSIS,
                    color=ft.Colors.BLUE_900,
                ),
                bgcolor=_GROUP_CHIP_BG,
                border_radius=3,
                padding=ft.Padding.symmetric(horizontal=4, vertical=1),
                tooltip=f"Already in {group_name} — edit that group to change membership",
            )
        else:
            group_cell = ft.Text("", size=10, key=f"leg-group-{leg_id}")

        entry = _text(leg.entry_price, "money_simple", key=f"leg-entry-{leg_id}")
        qty = _text(_qty_text(leg), "text", key=f"leg-qty-{leg_id}", tooltip=_qty_tooltip(leg))
        mark_text, mark_color, mark_italic = _mark_render(leg, valuation)
        mark = ft.Text(
            mark_text,
            key=f"leg-mark-{leg_id}",
            color=mark_color,
            size=12,
            italic=mark_italic,
            no_wrap=True,
            overflow=ft.TextOverflow.CLIP,
            tooltip="Current value per share (grey italic = not fresh)",
        )
        bid = _text(leg.bid, "money_simple", key=f"leg-bid-{leg_id}")
        ask = _text(leg.ask, "money_simple", key=f"leg-ask-{leg_id}")
        last = _text(leg.last, "money_simple", key=f"leg-last-{leg_id}")

        pl_text, pl_color = format_cell(pnl.dollars, "money")
        pl = ft.Text(
            pl_text,
            key=f"leg-pl-{leg_id}",
            color=pl_color,
            size=12,
            weight=ft.FontWeight.BOLD,
            no_wrap=True,
            overflow=ft.TextOverflow.CLIP,
            tooltip=(
                "Open P/L in contract dollars = (value − entry) × signed shares"
                if pnl.complete
                else "Incomplete: no entry premium and/or no usable value"
            ),
        )

        src_label, src_color = _src_render(leg, valuation)
        src_text = ft.Text(
            src_label,
            size=10,
            color=src_color,
            weight=ft.FontWeight.BOLD,
            no_wrap=True,
            overflow=ft.TextOverflow.CLIP,
        )
        src = ft.Container(
            key=f"leg-src-{leg_id}",
            content=src_text,
            tooltip=_src_tooltip(leg, valuation, _quality_for(state, leg_id)),
            alignment=ft.Alignment.CENTER_LEFT,
        )

        asof = _text(
            _asof_text(leg),
            "text",
            key=f"leg-asof-{leg_id}",
            size=11,
            tooltip=_asof_tooltip(leg),
        )

        self.bindings[leg_id] = {
            "qty": qty,
            "entry": entry,
            "mark": mark,
            "bid": bid,
            "ask": ask,
            "last": last,
            "pl": pl,
            "src": src_text,
            "asof": asof,
        }

        base_color = None
        self._base_color[leg_id] = base_color
        row = fdt.DataRow2(
            key=f"leg-row-{leg_id}",
            cells=[
                ft.DataCell(checkbox),
                ft.DataCell(symbol),
                ft.DataCell(group_cell),
                ft.DataCell(_text(leg.root or EMPTY, "text", key=f"leg-underlying-{leg_id}")),
                ft.DataCell(
                    ft.Text(
                        _expiry_text(leg),
                        key=f"leg-expiry-{leg_id}",
                        size=12,
                        no_wrap=True,
                        tooltip=_expiry_tooltip(leg),
                    )
                ),
                ft.DataCell(
                    _text(
                        "C" if leg.right == "CALL" else "P",
                        "text",
                        key=f"leg-right-{leg_id}",
                    )
                ),
                ft.DataCell(
                    _text(
                        f"{leg.strike:g}" if leg.strike else EMPTY,
                        "text",
                        key=f"leg-strike-{leg_id}",
                    )
                ),
                ft.DataCell(qty),
                ft.DataCell(entry),
                ft.DataCell(mark),
                ft.DataCell(bid),
                ft.DataCell(ask),
                ft.DataCell(last),
                ft.DataCell(pl),
                ft.DataCell(src),
                ft.DataCell(asof),
            ],
            color=SELECTED_TINT if selected else base_color,
            selected=selected,
            data={"leg_id": leg_id},
        )
        self.row_controls[leg_id] = row
        return row

    # ------------------------------------------------------------ interactions
    def _on_toggle(self, event: Any, leg_id: str) -> None:
        """Checkbox handler: state first, then write the truth back (§7)."""
        selected = self.state.toggle_selection(leg_id)
        checkbox = self.checkboxes.get(leg_id)
        if checkbox is not None:
            checkbox.value = selected
        self.update_selection(getattr(self.state, "selection", set()))
        if callable(self.on_selection_change):
            self.on_selection_change()
        if self.page is not None:
            self.page.update()

    def update_selection(self, selection: Iterable[str]) -> int:
        """Reflect membership in every checkbox and row tint — in place."""
        members = set(selection)
        touched = 0
        for leg_id, checkbox in self.checkboxes.items():
            member = leg_id in members
            checkbox.value = member
            row = self.row_controls.get(leg_id)
            if row is not None:
                row.selected = member
                row.color = SELECTED_TINT if member else self._base_color.get(leg_id)
            touched += 1
        return touched

    def update_market(self, legs: Sequence[OptionLeg]) -> int:
        """Apply fresh projections to the bound cells without rebinding rows."""
        updated = 0
        for leg in legs:
            self.legs_by_id[leg.leg_id] = leg
            bound = self.bindings.get(leg.leg_id)
            if bound is None:
                continue
            pnl = resolve_leg_pnl(leg)
            valuation = pnl.valuation or leg.valuation

            _set_text(bound["qty"], _qty_text(leg), tooltip=_qty_tooltip(leg))
            entry_text, entry_color = format_cell(leg.entry_price, "money_simple")
            _set_text(bound["entry"], entry_text, entry_color)
            mark_text, mark_color, mark_italic = _mark_render(leg, valuation)
            _set_text(bound["mark"], mark_text, mark_color, italic=mark_italic)
            for key, value in (("bid", leg.bid), ("ask", leg.ask), ("last", leg.last)):
                text, color = format_cell(value, "money_simple")
                _set_text(bound[key], text, color)
            pl_text, pl_color = format_cell(pnl.dollars, "money")
            _set_text(bound["pl"], pl_text, pl_color)
            src_label, src_color = _src_render(leg, valuation)
            _set_text(
                bound["src"],
                src_label,
                src_color,
                tooltip=_src_tooltip(leg, valuation, _quality_for(self.state, leg.leg_id)),
            )
            _set_text(bound["asof"], _asof_text(leg), tooltip=_asof_tooltip(leg))

            checkbox = self.checkboxes.get(leg.leg_id)
            if checkbox is not None:
                reason = _disable_reason(leg, _group_name(self.state, leg.leg_id))
                checkbox.disabled = reason is not None
                checkbox.tooltip = reason or "Select this leg for strategy grouping"
            updated += 1
        return updated

    # --------------------------------------------------------------- accessors
    def row_count(self) -> int:
        return len(self.control.rows)

    def selected_ids(self) -> set[str]:
        return {leg_id for leg_id, box in self.checkboxes.items() if box.value}

    def leg_control(self, leg_id: str, slot: str) -> ft.Text | None:
        """Bound control for ``slot`` of ``leg_id`` (used by widget tests)."""
        return self.bindings.get(leg_id, {}).get(slot)

    def checkbox_for(self, leg_id: str) -> ft.Checkbox | None:
        return self.checkboxes.get(leg_id)
