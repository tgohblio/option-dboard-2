"""Selection state + market-sink wiring (architecture §7, §10.6, §12.2)."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from otp_tracker.models import MarketState, StrategyGroup
from otp_tracker.views.strategy_view import banner_spec, build_strategy_view


# --------------------------------------------------------------- membership
def test_toggle_adds_and_removes(state):
    current, _ = state
    assert current.toggle_selection("row:7") is True
    assert current.selection == {"row:7"}
    assert current.toggle_selection("row:7") is False
    assert current.selection == set()


def test_toggle_ignores_unknown_ids(state):
    current, _ = state
    assert current.toggle_selection("row:999") is False
    assert current.selection == set()


def test_toggle_ignores_unresolved_legs(state):
    current, _ = state
    assert current.toggle_selection("row:5") is False
    assert current.selection == set()


def test_toggle_ignores_legs_owned_by_a_group(state):
    current, _ = state
    current.groups.append(
        StrategyGroup(id="g-1", name="AMD Diagonal", template_id="diagonal", leg_ids=["row:7"])
    )
    assert current.toggle_selection("row:7") is False
    assert current.selection == set()


def test_selection_revision_bumps_once_per_mutation(state):
    current, _ = state
    before = current.selection_revision
    current.toggle_selection("row:7")
    assert current.selection_revision == before + 1
    current.clear_selection()
    assert current.selection_revision == before + 2


def test_set_selection_filters_unknown_ids_and_drops_duplicates(state):
    current, _ = state
    current.set_selection(["row:7", "row:7", "row:8", "row:999", "row:5"])
    # row:5 is a real leg id, so it survives; row:999 does not.
    assert current.selection == {"row:7", "row:8", "row:5"}


def test_selected_legs_are_projected_in_table_order(state):
    current, _ = state
    current.set_selection(["row:13", "row:7", "row:11"])
    assert [leg.leg_id for leg in current.selected_legs()] == ["row:7", "row:11", "row:13"]
    assert [leg.sheet_row for leg in current.selected_legs()] == [7, 11, 13]


def test_clear_selection_empties_it(state):
    current, _ = state
    current.set_selection(["row:7", "row:8"])
    current.clear_selection()
    assert current.selection == set()
    assert current.selected_legs() == []


def test_prune_drops_ids_of_deleted_legs(state):
    current, _ = state
    current.set_selection(["row:7", "row:13"])
    current.remove_leg(current.leg_by_id("row:13"))
    assert current.selection == {"row:7"}


def test_selection_is_not_persisted(state):
    current, _ = state
    current.set_selection(["row:7"])
    payload = current.payload()
    assert "selection" not in payload
    assert "selection" not in str(payload.get("blocks"))


# ------------------------------------------------------------- market sink
def test_apply_market_update_stores_the_state_on_the_leg(state):
    current, _ = state
    market = MarketState(conid=730679583, mark=0.60, state="LIVE", source="ib")
    current.apply_market_update({"row:7": market})
    leg = current.leg_by_id("row:7")
    assert leg.market is market
    assert leg.market.state == "LIVE"
    assert current.market_loading is False


def test_apply_market_update_ignores_unknown_and_empty_payloads(state):
    current, _ = state
    before = current.leg_by_id("row:7").market
    current.apply_market_update({})
    current.apply_market_update({"row:999": MarketState(mark=1.0)})
    assert current.leg_by_id("row:7").market is before


def test_apply_market_update_coerces_non_marketstate_values(state):
    current, _ = state
    current.apply_market_update({"row:7": None})  # type: ignore[dict-item]
    assert isinstance(current.leg_by_id("row:7").market, MarketState)
    assert current.leg_by_id("row:7").market.mark is None


def test_apply_market_update_repaints_the_mounted_table_once(state):
    current, page = state
    build_strategy_view(page)
    table = current.contract_table
    row_before = table.row_controls["row:7"]
    page.updates = 0

    current.apply_market_update(
        {"row:7": MarketState(mark=0.66, state="LIVE", as_of="2026-11-28T05:12:31+00:00")}
    )

    assert page.updates == 1
    assert table.row_controls["row:7"] is row_before
    assert table.leg_control("row:7", "mark").value == "0.66"
    assert table.leg_control("row:7", "pl").value == "36.00"


def test_on_market_status_mirrors_into_the_banner(state):
    current, page = state
    build_strategy_view(page)
    current.market_loading = True

    current.on_market_status(SimpleNamespace(state="LIVE"))

    assert current.market_status.state == "LIVE"
    assert current.market_loading is False
    severity, text, spinner = banner_spec(current)
    assert severity == "ok"
    assert text.startswith("IB LIVE")
    assert spinner is False


# ------------------------------------------------------------ view contract
def test_strategy_view_builds_table_strip_and_panel(state):
    current, page = state
    view = build_strategy_view(page)
    assert current.contract_table is not None
    assert current.contract_table.row_count() == 9
    assert view is not None


def test_checkbox_toggle_updates_the_selection_strip(state):
    current, page = state
    view = build_strategy_view(page)
    table = current.contract_table

    table.checkboxes["row:7"].on_change(None)

    assert current.selection == {"row:7"}
    strip = _by_key(view, "selection-strip")
    assert strip is not None and "1 leg(s) selected" in strip.value


def test_clear_selection_button_resets_every_checkbox(state):
    current, page = state
    view = build_strategy_view(page)
    table = current.contract_table
    table.checkboxes["row:7"].on_change(None)
    table.checkboxes["row:8"].on_change(None)

    _by_key(view, "clear-selection").on_click(None)

    assert current.selection == set()
    assert table.checkboxes["row:7"].value is False
    assert table.row_controls["row:8"].selected is False


@pytest.mark.parametrize(
    ("status", "severity"),
    [
        (SimpleNamespace(state="AUTH_REQUIRED"), "auth"),
        (SimpleNamespace(state="UNREACHABLE"), "error"),
        (SimpleNamespace(state="RATE_LIMITED"), "rate_limit"),
        (SimpleNamespace(state="DISABLED"), "info"),
    ],
)
def test_banner_severity_follows_the_status(state, status, severity):
    current, _ = state
    current.on_market_status(status)
    assert banner_spec(current)[0] == severity


def test_banner_reports_fixture_mode(state):
    current, _ = state
    current.market_mode = "fixture"
    severity, text, spinner = banner_spec(current)
    assert severity == "info"
    assert "fixture data" in text
    assert spinner is False


def test_banner_reports_waiting_progress_while_loading(state):
    current, _ = state
    current.market_loading = True
    severity, text, spinner = banner_spec(current)
    assert severity == "info"
    assert "Waiting for market data" in text
    assert spinner is True


def test_banner_reports_the_empty_book(state):
    current, _ = state
    current.market_loading = False
    current.portfolio.blocks.clear()
    severity, text, _ = banner_spec(current)
    assert severity == "info"
    assert "No option legs" in text


# --------------------------------------------------- selection -> summed P/L strip
def test_selection_strip_sums_the_p_l_across_selected_legs(state):
    current, page = state
    view = build_strategy_view(page)
    table = current.contract_table

    table.checkboxes["row:7"].on_change(None)
    table.checkboxes["row:8"].on_change(None)
    table.checkboxes["row:12"].on_change(None)

    strip = _by_key(view, "selection-strip")
    assert strip is not None
    assert "3 leg(s) selected" in strip.value
    # 51.00 + (-2,701.00) + 810.00 = -1,840.00
    assert "(1,840.00)" in strip.value
    assert "≈" not in strip.value


def test_selection_strip_reports_unassigned_selected_legs_and_the_book(state):
    current, page = state
    view = build_strategy_view(page)
    table = current.contract_table

    table.checkboxes["row:7"].on_change(None)
    table.checkboxes["row:8"].on_change(None)

    strip = _by_key(view, "selection-strip")
    detail = _by_key(view, "selection-detail")
    assert strip is not None
    assert "2 leg(s) selected · open P/L (2,650.00)" in strip.value
    assert detail is not None
    assert "0 group(s)" in detail.value
    assert "9 leg(s) in the book" in detail.value


def test_selection_strip_never_fabricates_a_pl_when_price_or_entry_is_missing(state):
    current, page = state
    view = build_strategy_view(page)
    table = current.contract_table

    table.checkboxes["row:7"].on_change(None)
    leg = current.leg_by_id("row:7")
    leg.market = MarketState(mark=None, state="ENTRY", source="ib")
    leg.entry_price = None
    current.strategy_refresh()

    strip = _by_key(view, "selection-strip")
    assert strip is not None
    assert "1 leg(s) selected · open P/L —" in strip.value


def _by_key(root, key):
    from tests.conftest import walk

    for control in walk(root):
        if getattr(control, "key", None) == key:
            return control
    return None
