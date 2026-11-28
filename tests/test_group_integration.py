"""Leg-level group wiring: prune on delete, clear on workbook import.

Covers architecture §6.3 rule 4 (deleting a leg prunes groups and names an
emptied group in the status strip) and §4.4 rule 5 (workbook import replaces
row identity, so groups and selection are cleared).  These are the two call
sites outside ``groups_state.py``; the CRUD rules themselves live in
``tests/test_groups_state.py``.
"""

from __future__ import annotations

import asyncio
import json

import pytest

from otp_tracker import excel_io
from otp_tracker.models import Leg, MonthlyLedger, Portfolio, PositionBlock
from otp_tracker.views import positions_view
from tests.conftest import click

EMPTY_GROUP_MESSAGE = "Group(s) \u201c{name}\u201d removed: they had no remaining legs."


def _leg(current, row: int) -> Leg:
    return next(leg for leg in current.legs() if leg.sheet_row == row)


def _payload_groups(current) -> list[dict]:
    return current.payload()["strategy_groups"]


# --------------------------------------------------------------- leg deletion
def test_deleting_one_of_two_legs_keeps_the_group_with_one_leg(state):
    current, _ = state
    group = current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    status_before = current.status

    current.remove_leg(_leg(current, 8))

    assert current.groups == [group]
    assert group.leg_ids == ["row:7"]
    assert current.status == status_before  # a surviving group is not reported
    assert current.changed_since_save is True  # membership changed -> autosave


def test_deleting_the_last_leg_removes_the_group_and_names_it(state):
    current, _ = state
    group = current.create_group("custom", "BWB Nov", ["row:11", "row:12"])

    current.remove_leg(_leg(current, 12))
    assert group.leg_ids == ["row:11"]
    assert group in current.groups

    current.remove_leg(_leg(current, 11))
    assert current.groups == []
    assert current.find_group(group.id) is None
    assert current.status == EMPTY_GROUP_MESSAGE.format(name="BWB Nov")


def test_deleting_the_last_legs_of_two_groups_reports_each_in_turn(state):
    current, _ = state
    current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    current.create_group("custom", "BWB Nov", ["row:11", "row:12"])

    current.remove_leg(_leg(current, 7))
    current.remove_leg(_leg(current, 11))
    assert len(current.groups) == 2  # each group still has one leg

    current.remove_leg(_leg(current, 8))
    assert current.status == EMPTY_GROUP_MESSAGE.format(name="AMD Diagonal")
    current.remove_leg(_leg(current, 12))
    assert current.groups == []
    assert current.status == EMPTY_GROUP_MESSAGE.format(name="BWB Nov")


def test_deleting_an_ungrouped_leg_leaves_groups_untouched(state):
    current, _ = state
    group = current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    current.changed_since_save = False
    status_before = current.status

    current.remove_leg(_leg(current, 5))  # row 5 belongs to no group

    assert current.groups == [group]
    assert group.leg_ids == ["row:7", "row:8"]
    assert current.status == status_before
    assert current.changed_since_save is False  # no group mutated -> no touch()


def test_payload_reflects_the_pruned_groups(state):
    current, _ = state
    group = current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])

    current.remove_leg(_leg(current, 8))
    payload = _payload_groups(current)
    assert len(payload) == 1
    assert payload[0]["id"] == group.id
    assert payload[0]["leg_ids"] == ["row:7"]

    current.remove_leg(_leg(current, 7))
    assert _payload_groups(current) == []


# ---------------------------------------------------------------- import path
def _fresh_import_result(path: str) -> excel_io.ImportResult:
    leg = Leg(sheet_row=5, symbol=".SPY220617C400", entry_date=None, qty=-2.0, entry_price=5.5)
    portfolio = Portfolio(blocks=[PositionBlock(row_start=5, row_end=5, legs=[leg])])
    return excel_io.ImportResult(
        portfolio=portfolio,
        ledger=MonthlyLedger(),
        source={"file": path},
        warnings=[],
    )


def test_import_clears_groups_and_selection(state, monkeypatch):
    current, page = state
    current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    current.set_selection(["row:5"])
    current.selected_leg = _leg(current, 5)
    current.expanded_group_ids = {current.groups[0].id}
    current.group_edit_id = current.groups[0].id

    monkeypatch.setattr(
        excel_io, "import_workbook", lambda path: _fresh_import_result(str(path))
    )
    asyncio.run(positions_view.apply_workbook_import(current, page, "/tmp/import.xlsx"))

    assert current.groups == []
    assert current.selection == set()
    assert current.selected_leg is None
    assert current.expanded_group_ids == set()
    assert current.group_edit_id is None
    assert current.source == {"file": "/tmp/import.xlsx"}
    assert [leg.sheet_row for leg in current.legs()] == [5]
    assert current.status.startswith("Imported 1 legs / 1 blocks")
    assert _payload_groups(current) == []

    # The import went through the normal save path, so the store is v2-clean too.
    saved = json.loads(current.store.path.read_text(encoding="utf-8"))
    assert saved["strategy_groups"] == []
    assert len(saved["blocks"]) == 1


def test_import_failure_leaves_groups_and_portfolio_intact(state, monkeypatch):
    current, page = state
    group = current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    portfolio_before = current.portfolio

    def boom(path):
        raise excel_io.WorkbookImportError("not an OTP tracker")

    monkeypatch.setattr(excel_io, "import_workbook", boom)
    asyncio.run(positions_view.apply_workbook_import(current, page, "/tmp/bad.xlsx"))

    assert current.status == "Import failed: not an OTP tracker"
    assert current.groups == [group]
    assert current.portfolio is portfolio_before
    assert len(current.legs()) == 9


def test_import_confirmation_mentions_cleared_groups():
    message = positions_view._import_confirmation("/tmp/import.xlsx")
    assert "/tmp/import.xlsx" in message
    assert "replaces the current portfolio and ledger" in message
    assert "clears all strategy groups" in message


# --------------------------------------------------- selection after deletion
def test_delete_action_surfaces_the_removed_group_message(app_session):
    """The toolbar Delete flow must not overwrite the group notice (§6.3.4)."""
    state, page, root = app_session
    state.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])

    state.selected_leg = _leg(state, 7)
    click(root, "delete-row")
    click(page.dialogs[-1], "confirm-ok")
    assert state.status == "Deleted row 7"  # group survives -> plain row message

    state.selected_leg = _leg(state, 8)
    click(root, "delete-row")
    click(page.dialogs[-1], "confirm-ok")
    assert state.groups == []
    assert state.status == EMPTY_GROUP_MESSAGE.format(name="AMD Diagonal")


def test_delete_drops_the_removed_leg_from_the_selection(state):
    current, _ = state
    current.set_selection(["row:7", "row:8"])
    current.remove_leg(_leg(current, 8))
    assert current.selection == {"row:7"}


@pytest.mark.parametrize("row", [7, 8])
def test_pruning_a_group_frees_its_removed_leg_for_selection(state, row):
    current, _ = state
    current.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    other = 8 if row == 7 else 7

    current.remove_leg(_leg(current, row))

    assert current.is_grouped(f"row:{other}")
    assert current.is_grouped(f"row:{row}") is False
