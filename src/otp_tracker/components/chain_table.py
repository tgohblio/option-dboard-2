"""Calls/puts tables for the Options Chain screen (provider design spec §12.6, §4.2).

Two side-by-side :class:`flet_datatable2.DataTable2` panels rendered from the
normalized ``OptionsChain`` model.  The module deliberately has **no runtime
dependency** on ``otp_tracker.providers``: every value is read off duck-typed
records (the frozen §4 dataclass or any test double exposing the same
attributes), so the component renders identically whether the data came from
IB, Yahoo or a widget-test fake.

Formatting rules (§4.2 — the UI owns these three tiny helpers):

* prices/strikes → ``f"{v:,.2f}"``, ``None`` → em dash;
* volumes/open interest → ``f"{v:,}"``;
* ``iv`` arrives in **percentage points** (``41.7`` == 41.7 %) → ``f"{v:.1f}%"``.

``formatting.format_cell(..., "money")`` is intentionally *not* reused for the
price grid: it colours positives blue and negatives red, which is wrong for a
bid/ask matrix (§4.2).  Cells here carry no sign colouring at all.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, NamedTuple, Sequence

import flet as ft
import flet_datatable2 as fdt

from ..formatting import EMPTY

if TYPE_CHECKING:  # pragma: no cover - typing only; the runtime path is duck-typed
    from ..providers.models import OptionQuoteRecord, OptionsChain

__all__ = ["PANEL_HEIGHT", "PANEL_WIDTH", "build_chain_tables"]

#: Fixed panel width so the two tables sit side by side on wide windows and
#: wrap (never overflow) on narrow ones (§12.6, §12.7).
PANEL_WIDTH = 580

#: Fixed panel height: fits the 1100x700 minimum window below the toolbar and
#: gives each ``DataTable2`` a bounded viewport, so long chains scroll inside
#: the panel (sticky header via ``fixed_top_rows=1``) instead of overflowing.
PANEL_HEIGHT = 480


class _Column(NamedTuple):
    header: str
    width: int
    numeric: bool = True


#: Frozen minimum columns, in display order (§12.6).
_CHAIN_COLUMNS: tuple[_Column, ...] = (
    _Column("Strike", 66),
    _Column("Bid", 62),
    _Column("Ask", 62),
    _Column("Last", 62),
    _Column("Mark", 62),
    _Column("Vol", 54),
    _Column("OI", 58),
    _Column("IV", 54),
    _Column("ITM", 40, numeric=False),
)


# --------------------------------------------------------------------------- #
# §4.2 formatters (UI-owned; never format_cell)
# --------------------------------------------------------------------------- #
def _price(value: Any) -> str:
    """Dollars per share: ``1,234.50``; ``None`` → em dash."""
    if value is None:
        return EMPTY
    return f"{float(value):,.2f}"


def _count(value: Any) -> str:
    """Contract count: ``12,345``; ``None`` → em dash."""
    if value is None:
        return EMPTY
    return f"{int(value):,}"


def _iv(value: Any) -> str:
    """Implied volatility in percentage points: ``41.7%``; ``None`` → em dash."""
    if value is None:
        return EMPTY
    return f"{float(value):.1f}%"


def _itm_cell(in_the_money: Any) -> ft.Text:
    """ITM badge (§4.2): green ``ITM`` / grey ``OTM`` / em dash."""
    if in_the_money is True:
        return ft.Text("ITM", size=10, weight=ft.FontWeight.BOLD, color=ft.Colors.GREEN_700)
    if in_the_money is False:
        return ft.Text("OTM", size=10, weight=ft.FontWeight.BOLD, color=ft.Colors.GREY_600)
    return ft.Text(EMPTY, size=10, color=ft.Colors.GREY_600)


def _cell(
    value: str,
    *,
    key: str | None = None,
    tooltip: str | None = None,
) -> ft.Text:
    return ft.Text(
        value,
        key=key,
        size=12,
        no_wrap=True,
        overflow=ft.TextOverflow.CLIP,
        tooltip=tooltip,
    )


def build_columns() -> list[fdt.DataColumn2]:
    """The nine frozen chain columns (§12.6), headers bold and clipped."""
    return [
        fdt.DataColumn2(
            label=ft.Text(
                col.header,
                size=11,
                weight=ft.FontWeight.BOLD,
                no_wrap=True,
                overflow=ft.TextOverflow.CLIP,
            ),
            numeric=col.numeric,
            fixed_width=col.width,
        )
        for col in _CHAIN_COLUMNS
    ]


def _build_row(record: Any) -> fdt.DataRow2:
    """One ``DataRow2`` per record; ``flags`` ride along as a tooltip only."""
    symbol = str(getattr(record, "contract_symbol", "") or "")
    flags = tuple(getattr(record, "flags", ()) or ())
    tooltip = ", ".join(flags) if flags else None

    def priced(attr: str) -> ft.DataCell:
        return ft.DataCell(_cell(_price(getattr(record, attr, None)), key=f"cell-{attr}-{symbol}"))

    def counted(attr: str) -> ft.DataCell:
        return ft.DataCell(_counted_text(getattr(record, attr, None), symbol, attr))

    return fdt.DataRow2(
        key=f"row-{symbol}",
        cells=[
            ft.DataCell(_cell(_price(getattr(record, "strike", None)), key=f"cell-strike-{symbol}", tooltip=tooltip)),
            priced("bid"),
            priced("ask"),
            priced("last"),
            priced("mark"),
            counted("volume"),
            counted("open_interest"),
            ft.DataCell(_cell(_iv(getattr(record, "iv", None)), key=f"cell-iv-{symbol}")),
            ft.DataCell(_itm_cell(getattr(record, "in_the_money", None))),
        ],
        data={"contract_symbol": symbol},
    )


def _counted_text(value: Any, symbol: str, attr: str) -> ft.Text:
    return _cell(_count(value), key=f"cell-{attr}-{symbol}")


def _side_panel(
    title: str,
    records: Sequence[Any],
    *,
    side_key: str,
    table_key: str,
    empty_text: str,
) -> ft.Container:
    return ft.Container(
        key=side_key,
        width=PANEL_WIDTH,
        height=PANEL_HEIGHT,
        padding=8,
        border_radius=6,
        bgcolor=ft.Colors.SURFACE_CONTAINER_LOW,
        content=ft.Column(
            spacing=8,
            controls=[
                ft.Text(title, size=13, weight=ft.FontWeight.BOLD),
                fdt.DataTable2(
                    key=table_key,
                    columns=build_columns(),
                    rows=[_build_row(record) for record in records],
                    fixed_top_rows=1,
                    min_width=540,
                    data_row_height=32,
                    heading_row_height=36,
                    horizontal_margin=6,
                    column_spacing=4,
                    divider_thickness=0.5,
                    visible_horizontal_scroll_bar=True,
                    empty=ft.Text(empty_text, size=12, color=ft.Colors.GREY_700),
                    expand=True,
                ),
            ],
        ),
    )


def build_chain_tables(chain: Any) -> ft.Control:
    """Calls + puts panels for one normalized chain (§12.6).

    The two sides are never merged or aligned positionally — they have
    independent strike grids (§4.1 rule 7).  Returns the wrapping ``ft.Row``
    holding both panels; ``None``/empty inputs degrade to the empty-state
    texts rather than raising.
    """
    calls = tuple(getattr(chain, "calls", ()) or ()) if chain is not None else ()
    puts = tuple(getattr(chain, "puts", ()) or ()) if chain is not None else ()
    return ft.Row(
        key="chain-panels-row",
        vertical_alignment=ft.CrossAxisAlignment.START,
        spacing=12,
        run_spacing=12,
        scroll=ft.ScrollMode.AUTO,
        expand=True,
        wrap=True,
        controls=[
            _side_panel(
                "Calls",
                calls,
                side_key="calls-panel",
                table_key="calls-table",
                empty_text="No calls",
            ),
            _side_panel(
                "Puts",
                puts,
                side_key="puts-panel",
                table_key="puts-table",
                empty_text="No puts",
            ),
        ],
    )