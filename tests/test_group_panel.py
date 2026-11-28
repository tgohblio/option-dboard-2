"""Group panel widget tests (architecture §10.4, §12.2), driven through StubPage.

The panel is built from the real app's state and real Flet controls; only the page
is a stub.  Assertions are on behaviour (groups created, totals, in-place ticks)
rather than on private attributes wherever possible.
"""

from __future__ import annotations

import pytest

from otp_tracker import pnl
from otp_tracker.components.group_panel import build_group_panel
from otp_tracker.legs import index_by_id, project_portfolio
from otp_tracker.models import MarketState
from otp_tracker.store import bootstrap
from tests.conftest import by_key, joined_text


@pytest.fixture()
def panel(state):
    current, page = state
    root = build_group_panel(current)
    return current, page, root


def _select(current, *leg_ids: str) -> None:
    current.set_selection(leg_ids)


def _create(current, root, *, template: str, name: str, legs: list[str]):
    _select(current, *legs)
    panel = current.group_panel
    panel.template_dropdown.value = template
    panel._on_template_change()
    panel.name_field.value = name
    panel._on_name_change()
    by_key(root, "group-create").on_click(None)
    return current.groups[-1]


def test_no_selection_shows_hint_and_disables_create(panel):
    current, _page, root = panel
    assert "Select legs to begin." in joined_text(root)
    assert by_key(root, "group-create").disabled is True
    assert current.groups == []


def test_selection_summary_separates_grouped_from_unassigned(panel):
    current, _page, root = panel
    _select(current, "row:7", "row:8")
    current.group_panel.refresh()
    text = by_key(root, "selection-count").value
    assert "2 selected" in text
    assert "0 grouped" in text
    assert "9 unassigned" in text

    _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])
    text = by_key(root, "selection-count").value
    assert "2 grouped" in text
    assert "7 unassigned" in text
    assert current.selection == set()


def test_create_diagonal_from_two_selected_legs(panel):
    current, _page, root = panel
    group = _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])

    assert group.leg_ids == ["row:7", "row:8"]
    assert group.template_id == "diagonal"
    assert current.selection == set()  # creation clears the selection
    assert by_key(root, f"group-card-{group.id}") is not None


def test_card_total_matches_group_pnl(panel):
    current, _page, root = panel
    group = _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])

    index = index_by_id(project_portfolio(current.portfolio))
    expected = pnl.group_pnl(group, index)
    assert by_key(root, f"group-total-{group.id}").value == "(2,650.00)"
    assert expected.total_pl == pytest.approx(-2650.0, abs=1e-9)
    assert "open (2,650.00)" in by_key(root, f"group-sub-{group.id}").value


def test_roll_credits_are_added_to_the_card_total(panel):
    current, _page, root = panel
    _select(current, "row:7", "row:8")
    current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"], realized_pl=511.0)
    current.group_panel.refresh()

    group = current.groups[0]
    assert by_key(root, f"group-total-{group.id}").value == "(2,139.00)"


def test_create_is_disabled_when_the_template_rejects_the_selection(panel):
    current, _page, root = panel
    _select(current, "row:7")
    form = current.group_panel
    form.template_dropdown.value = "diagonal"
    form._on_template_change()

    assert by_key(root, "group-create").disabled is True
    assert "exactly two legs" in joined_text(root)

    by_key(root, "group-create").on_click(None)  # even if clicked, nothing is created
    assert current.groups == []


def test_duplicate_name_is_reported_inline(panel):
    current, _page, root = panel
    _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])

    _create(current, root, template="diagonal", name="amd diagonal", legs=["row:9", "row:10"])
    assert len(current.groups) == 1
    assert "already exists" in joined_text(root)


def test_already_grouped_leg_cannot_be_reused(panel):
    current, _page, root = panel
    _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])

    _select(current, "row:8", "row:9")
    form = current.group_panel
    form.template_dropdown.value = "custom"
    form._on_template_change()
    form.name_field.value = "Second"
    form._on_name_change()
    by_key(root, "group-create").on_click(None)

    assert len(current.groups) == 1
    assert "already belong" in joined_text(root)


def test_edit_membership_moves_legs(panel):
    current, _page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7", "row:8"])

    by_key(root, f"group-edit-{group.id}").on_click(None)
    assert current.group_edit_id == group.id
    assert current.selection == {"row:7", "row:8"}  # pre-checked

    current.set_selection(["row:8", "row:9"])
    by_key(root, "group-create").on_click(None)

    assert current.groups[0].leg_ids == ["row:8", "row:9"]
    assert current.group_edit_id is None


def test_cancel_edit_restores_the_group(panel):
    current, _page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7"])

    by_key(root, f"group-edit-{group.id}").on_click(None)
    current.set_selection(["row:9"])
    by_key(root, "group-edit-cancel").on_click(None)

    assert current.groups[0].leg_ids == ["row:7"]
    assert current.group_edit_id is None
    assert current.selection == set()


def test_delete_group_keeps_the_legs(panel):
    current, page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7"])
    legs_before = len(current.portfolio.all_legs())

    by_key(root, f"group-delete-{group.id}").on_click(None)
    dialog = page.dialogs[-1]
    by_key(dialog, "group-delete-confirm").on_click(None)

    assert current.groups == []
    assert len(current.portfolio.all_legs()) == legs_before
    assert by_key(root, "group-empty") is not None


def test_rename_via_dialog(panel):
    current, page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7"])

    by_key(root, f"group-rename-{group.id}").on_click(None)
    dialog = page.dialogs[-1]
    by_key(dialog, "group-rename-field").value = "Purse"
    by_key(dialog, "group-rename-save").on_click(None)

    assert current.groups[0].name == "Purse"
    assert by_key(root, f"group-card-{group.id}") is not None


def test_remove_member_in_edit_mode(panel):
    current, _page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7", "row:8"])

    by_key(root, f"group-edit-{group.id}").on_click(None)
    by_key(root, f"leg-remove-{group.id}-row:7").on_click(None)

    assert current.groups[0].leg_ids == ["row:8"]
    assert current.group_edit_id is None


def test_deleting_the_last_leg_removes_the_group(panel):
    current, _page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7"])

    by_key(root, f"group-edit-{group.id}").on_click(None)
    by_key(root, f"leg-remove-{group.id}-row:7").on_click(None)

    assert current.groups == []


def test_totals_update_in_place_on_a_market_tick(panel):
    current, page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:8"])

    total_control = by_key(root, f"group-total-{group.id}")
    before_value = total_control.value
    updates_before = page.updates

    current.apply_market_update({"row:8": MarketState(mark=1.46, state="LIVE")})

    # Same control object mutated in place (no row/card rebind) and exactly one flush.
    assert by_key(root, f"group-total-{group.id}") is total_control
    assert total_control.value != before_value
    assert total_control.value == "(2,801.00)"
    assert page.updates == updates_before + 1


def test_totals_never_fabricate_a_number_for_incomplete_groups(panel):
    current, _page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7"])
    current.portfolio.blocks[1].legs[0].entry_price = None
    current.group_panel.update_totals()

    assert by_key(root, f"group-total-{group.id}").value == "—"


def test_group_totals_strip_counts_groups_and_legs(panel):
    current, _page, root = panel
    _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])
    _create(current, root, template="custom", name="BWB", legs=["row:11", "row:12", "row:13"])

    strip = by_key(root, "group-totals").value
    assert "Groups: 2" in strip
    assert "Total P/L (3,075.00)" in strip
    assert "Live legs 0/5" in strip


def test_covered_call_with_stock_flows_through_the_panel(panel):
    current, _page, root = panel
    _select(current, "row:7")  # .AMD220715C85 short call
    form = current.group_panel
    form.template_dropdown.value = "covered_call"
    form._on_template_change()
    form.name_field.value = "AMD Covered Call"
    form._on_name_change()
    form.cc_shares.value = "100"
    form.cc_basis.value = "78.21"
    form.cc_mark.value = "84.12"
    form.refresh()

    assert by_key(root, "cc-coverage").value == "Covered 1.00×"
    by_key(root, "group-create").on_click(None)

    group = current.groups[0]
    assert group.template_id == "covered_call"
    assert group.stock_leg is not None and group.stock_leg.shares == 100.0
    # K=85, B=78.21, E=1.02 → 679 + 102 profit; 7,821 − 102 risk; break-even 77.19.
    assert by_key(root, f"group-risk-max_profit-{group.id}").value == "max profit 781.00"
    assert by_key(root, f"group-risk-max_loss-{group.id}").value == "max loss 7,719.00"
    assert by_key(root, f"group-risk-break_even-{group.id}").value == "break even 77.19"
    assert "UNCOVERED_CALL" not in joined_text(by_key(root, f"group-card-{group.id}"))


def test_csp_preview_shows_collateral_and_max_loss(panel):
    current, _page, root = panel
    _select(current, "row:12")  # .QQQ220330P318 short 10 puts, E 1.98
    form = current.group_panel
    form.template_dropdown.value = "csp"
    form._on_template_change()

    preview = by_key(root, "csp-preview").value
    assert "Collateral $318,000.00" in preview
    assert "max loss $316,020.00" in preview
    assert "break-even 316.02" in preview


def test_pruned_group_disappears_from_the_panel(panel):
    current, _page, root = panel
    group = _create(current, root, template="custom", name="Bag", legs=["row:7"])

    current.prune_groups(["row:8"])  # row:7 no longer exists
    current.group_panel.refresh()

    assert by_key(root, f"group-card-{group.id}") is None
    assert by_key(root, "group-empty") is not None


def test_groups_survive_a_save_and_reboot(state):
    """Gate B: a created group is persisted in store v2 and reloads on restart."""
    current, page = state
    root = build_group_panel(current)
    group = _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])

    assert current.save_now()
    boot = bootstrap(current.store)
    assert [item.id for item in boot.groups] == [group.id]

    from otp_tracker import app_state as app_state_mod

    app_state_mod._STATE = None
    reborn = app_state_mod.init_state(boot, page)
    try:
        assert [item.name for item in reborn.groups] == ["AMD Diagonal"]
        assert reborn.groups[0].leg_ids == ["row:7", "row:8"]
        index = index_by_id(project_portfolio(reborn.portfolio))
        assert pnl.group_pnl(reborn.groups[0], index).total_pl == pytest.approx(-2650.0, abs=1e-9)
    finally:
        app_state_mod._STATE = current


def test_strategies_view_mounts_the_group_panel_and_refreshes_on_ticks(state):
    """Integration with the table workstream's view: same controls, one flush per tick."""
    current, page = state
    from otp_tracker.views.strategy_view import build_strategy_view

    root = build_strategy_view(page)
    assert by_key(root, "strategy-title") is not None
    assert by_key(root, "group-create") is not None
    assert current.group_panel is not None

    group = _create(current, root, template="diagonal", name="AMD Diagonal", legs=["row:7", "row:8"])
    total_control = by_key(root, f"group-total-{group.id}")
    updates_before = page.updates

    current.apply_market_update({"row:8": MarketState(mark=1.46, state="LIVE")})

    assert by_key(root, f"group-total-{group.id}") is total_control
    assert total_control.value == "(2,750.00)"  # +51 (row 7) − 2,801 (row 8)
    assert page.updates == updates_before + 1
    assert current.group_edit_id is None
