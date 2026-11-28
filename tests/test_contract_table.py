"""Contract table widget contract (architecture §7, §10.3, §10.5, §12.2)."""

from __future__ import annotations

import flet as ft
import pytest

from tests.conftest import walk

from otp_tracker.components.contract_table import (
    COLUMNS,
    SELECTED_TINT,
    ContractTableView,
    resolve_leg_pnl,
)
from otp_tracker.legs import project_leg, project_portfolio
from otp_tracker.models import Leg, MarketState, StrategyGroup
from otp_tracker.store import load_seed


@pytest.fixture()
def view(state):
    current, page = state
    return ContractTableView(current, page), current, page


def _row_ids(table):
    return [row.data["leg_id"] for row in table.control.rows]


def _cell_text(table, leg_id: str, slot: str) -> str:
    return table.leg_control(leg_id, slot).value


def _by_key(root, key):
    for control in walk(root):
        if getattr(control, "key", None) == key:
            return control
    return None


# ------------------------------------------------------------------- structure
def test_one_row_per_leg(view):
    table, state, _ = view
    assert table.row_count() == len(state.legs()) == 9
    assert _row_ids(table) == [f"row:{row}" for row in range(5, 14)]


def test_sixteen_columns_with_the_spec_widths(view):
    table, _, _ = view
    assert len(table.control.columns) == 16
    assert len(COLUMNS) == 16
    assert [spec.slot for spec in COLUMNS] == [
        "select", "symbol", "group", "underlying", "expiry", "right", "strike", "qty",
        "entry", "mark", "bid", "ask", "last", "pl", "src", "asof",
    ]
    assert [column.fixed_width for column in table.control.columns][:3] == [44, 148, 96]


def test_table_flags_match_the_spec(view):
    table, _, _ = view
    assert table.control.min_width == 1360
    assert table.control.fixed_left_columns == 3
    assert table.control.fixed_top_rows == 1
    assert table.control.data_row_height == 34
    assert table.control.key == "contract-table"


def test_rendered_columns_carry_the_expected_values(view):
    table, _, _ = view
    assert _cell_text(table, "row:7", "qty") == "-1"
    assert _cell_text(table, "row:7", "entry") == "1.02"
    assert _cell_text(table, "row:7", "mark") == "0.51"
    assert _cell_text(table, "row:7", "pl") == "51.00"
    assert _cell_text(table, "row:8", "pl") == "(2,701.00)"
    assert _cell_text(table, "row:7", "src") == "CACHE"
    # A cached mark is deliberately grey + italic: it is displayable, not fresh.
    assert table.leg_control("row:7", "mark").color == ft.Colors.GREY_600
    assert table.leg_control("row:7", "mark").italic is True


def test_golden_pl_values_match_the_workbook():
    pnls = {leg.leg_id: resolve_leg_pnl(leg) for leg in project_portfolio(load_seed().portfolio)}
    assert pnls["row:7"].pnl_dollars == pytest.approx(51.0)
    assert pnls["row:8"].pnl_dollars == pytest.approx(-2701.0)
    assert pnls["row:11"].pnl_dollars == pytest.approx(-1055.0)
    assert pnls["row:12"].pnl_dollars == pytest.approx(810.0)
    assert pnls["row:13"].pnl_dollars == pytest.approx(-180.0)


# ------------------------------------------------------------------ checkboxes
def test_every_row_has_a_keyed_checkbox_with_a_semantics_label(view):
    table, _, _ = view
    assert len(table.checkboxes) == 9
    for leg_id, checkbox in table.checkboxes.items():
        assert checkbox.key == f"leg-check-{leg_id}"
        assert checkbox.value is False
        assert "Select" in checkbox.semantics_label
        assert checkbox.on_change is not None


def test_unresolved_rows_cannot_be_selected(view):
    table, state, _ = view
    checkbox = table.checkboxes["row:5"]
    assert checkbox.disabled is True
    assert "unresolved" in checkbox.tooltip
    checkbox.on_change(None)
    assert state.selection == set()
    assert checkbox.value is False


def test_grouped_rows_are_disabled_and_badged(view):
    table, state, _ = view
    state.groups.append(
        StrategyGroup(id="g-1", name="AMD Diagonal", template_id="diagonal", leg_ids=["row:7", "row:8"])
    )
    table.rebuild(state.projected_legs())

    checkbox = table.checkboxes["row:7"]
    assert checkbox.disabled is True
    assert "AMD Diagonal" in checkbox.tooltip
    checkbox.on_change(None)
    assert "row:7" not in state.selection

    badge = _by_key(table.control, "leg-group-row:7")
    assert badge is not None
    assert badge.content.value == "AMD Diagonal"
    assert "Already in AMD Diagonal" in badge.tooltip


def test_toggle_is_idempotent_and_duplicate_free(view):
    table, state, page = view
    checkbox = table.checkboxes["row:7"]
    checkbox.on_change(None)
    assert state.selection == {"row:7"}
    assert checkbox.value is True
    updates_after_first = page.updates

    checkbox.on_change(None)
    assert state.selection == set()
    assert checkbox.value is False
    assert page.updates == updates_after_first + 1


def test_selected_rows_are_visually_distinguishable(view):
    table, _, _ = view
    table.checkboxes["row:7"].on_change(None)
    row = table.row_controls["row:7"]
    assert row.selected is True
    assert row.color == SELECTED_TINT
    other = table.row_controls["row:9"]
    assert other.selected is False
    assert other.color is None


def test_update_selection_paints_and_unpaints_rows(view):
    table, _, _ = view
    table.update_selection({"row:7", "row:8"})
    assert table.checkboxes["row:7"].value is True
    assert table.row_controls["row:8"].color == SELECTED_TINT

    table.update_selection(set())
    assert table.checkboxes["row:7"].value is False
    assert table.row_controls["row:7"].selected is False
    assert table.row_controls["row:7"].color is None


# --------------------------------------------------------------- market ticks
def test_update_market_mutates_cells_in_place_without_rebinding(view):
    table, state, _ = view
    row_before = table.row_controls["row:7"]
    rows_before = table.control.rows
    mark_before = table.leg_control("row:7", "mark")

    state.leg_by_id("row:7").market = MarketState(
        conid=730679583,
        mark=0.60,
        bid=0.58,
        ask=0.62,
        last=0.59,
        state="LIVE",
        quality="RpB",
        as_of="2026-11-28T05:12:31.412000+00:00",
    )
    table.update_market(state.projected_legs())

    assert table.row_controls["row:7"] is row_before
    assert table.control.rows is rows_before
    assert table.leg_control("row:7", "mark") is mark_before
    assert _cell_text(table, "row:7", "mark") == "0.60"
    assert _cell_text(table, "row:7", "bid") == "0.58"
    assert _cell_text(table, "row:7", "ask") == "0.62"
    assert _cell_text(table, "row:7", "last") == "0.59"
    assert _cell_text(table, "row:7", "src") == "LIVE"
    assert _cell_text(table, "row:7", "asof") == "05:12:31"
    assert _cell_text(table, "row:7", "pl") == "42.00"
    # A LIVE mark is no longer grey/italic.
    assert table.leg_control("row:7", "mark").italic is False


def test_update_market_ignores_unknown_leg_ids(view):
    table, _, _ = view
    stranger = project_leg(
        Leg(sheet_row=99, symbol=".SPY220617C400", entry_date=None, qty=100.0, entry_price=1.0)
    )
    assert table.update_market([stranger]) == 0


# ------------------------------------------------------------- empty / states
def test_empty_portfolio_renders_the_empty_state(state):
    current, page = state
    current.portfolio.blocks.clear()
    table = ContractTableView(current, page)
    assert table.row_count() == 0
    assert "No option legs" in table.control.empty.value


def test_row_identity_is_stable_across_rebuilds(view):
    table, state, _ = view
    first = _row_ids(table)
    table.rebuild(state.projected_legs())
    assert _row_ids(table) == first
