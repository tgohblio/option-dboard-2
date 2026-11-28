"""GroupsMixin CRUD rules (architecture §6.3/§6.4), tested without Flet."""

from __future__ import annotations

import pytest

from otp_tracker.groups_state import GroupError, GroupsMixin
from otp_tracker.models import StockLeg


class FakeState(GroupsMixin):
    """The smallest object the mixin needs: a portfolio, groups and a selection."""

    def __init__(self, portfolio) -> None:
        self.portfolio = portfolio
        self.groups = []
        self.selection: set[str] = set()
        self.cleared = 0

    def clear_selection(self) -> None:  # the real AppState provides this
        self.cleared += 1
        self.selection = set()


@pytest.fixture()
def fake(portfolio):
    return FakeState(portfolio)


def test_create_group_records_membership_and_clears_selection(fake):
    fake.selection = {"row:7", "row:8"}

    group = fake.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"], realized_pl=511.0)

    assert group.template_id == "diagonal"
    assert group.leg_ids == ["row:7", "row:8"]
    assert group.realized_pl == 511.0
    assert group.created_at and group.updated_at
    assert group.id
    assert fake.groups == [group]
    assert fake.selection == set()
    assert fake.cleared == 1


def test_create_group_generates_the_default_name_for_custom(fake):
    group = fake.create_group("custom", "   ", ["row:7", "row:8"])
    assert group.name == "AMD Custom (2 legs)"


def test_blank_name_for_a_known_shape_is_rejected(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("diagonal", "", ["row:7", "row:8"])
    assert excinfo.value.code == "GROUP_NAME_REQUIRED"


def test_duplicate_name_is_case_insensitive(fake):
    fake.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("custom", "  amd diagonal ", ["row:11", "row:12"])
    assert excinfo.value.code == "GROUP_DUPLICATE_NAME"


def test_a_leg_belongs_to_at_most_one_group(fake):
    fake.create_group("diagonal", "AMD Diagonal", ["row:7", "row:8"])
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("custom", "Second", ["row:8", "row:9"])
    assert excinfo.value.code == "LEG_ALREADY_GROUPED"
    assert "AMD Diagonal" in excinfo.value.message


def test_unknown_leg_id_is_rejected(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("custom", "Ghost", ["row:404"])
    assert excinfo.value.code == "LEG_NOT_FOUND"


def test_unknown_template_is_rejected(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("iron_condor", "IC", ["row:7"])
    assert excinfo.value.code == "GROUP_TEMPLATE_UNKNOWN"


def test_name_length_is_capped(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("custom", "x" * 61, ["row:7"])
    assert excinfo.value.code == "GROUP_NAME_TOO_LONG"


def test_template_validation_blocks_creation(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("diagonal", "One legged", ["row:7"])
    assert excinfo.value.code == "DIAG_TWO_LEGS"


def test_unresolved_leg_cannot_be_grouped(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.create_group("custom", "Bad symbol", ["row:5"])
    assert excinfo.value.code == "UNRESOLVED_SYMBOL"


def test_validate_new_group_lists_errors_for_the_panel(fake):
    result = fake.validate_new_group("diagonal", "Nope", ["row:7"])
    assert not result.ok
    assert [issue.code for issue in result.errors] == ["DIAG_TWO_LEGS"]
    assert fake.groups == []


def test_update_group_moves_members_and_renames(fake):
    group = fake.create_group("custom", "Bag", ["row:7", "row:8"])
    updated = fake.update_group(group.id, name="Renamed bag", leg_ids=["row:8", "row:9"])

    assert updated.name == "Renamed bag"
    assert updated.leg_ids == ["row:8", "row:9"]
    assert updated.updated_at is not None


def test_update_group_keeps_its_own_name(fake):
    group = fake.create_group("custom", "Bag", ["row:7"])
    fake.update_group(group.id, name="BAG", leg_ids=["row:8"])  # same name, new case
    assert fake.groups[0].name == "BAG"


def test_update_group_with_no_legs_deletes_it(fake):
    group = fake.create_group("custom", "Bag", ["row:7"])
    fake.update_group(group.id, leg_ids=[])
    assert fake.groups == []


def test_update_group_validates_new_membership(fake):
    group = fake.create_group("custom", "Bag", ["row:7"])
    fake.create_group("custom", "Other", ["row:8"])
    with pytest.raises(GroupError) as excinfo:
        fake.update_group(group.id, leg_ids=["row:8"])
    assert excinfo.value.code == "LEG_ALREADY_GROUPED"


def test_update_group_manages_the_stock_leg(fake):
    group = fake.create_group("custom", "Bag", ["row:7"])
    stock = StockLeg(symbol="AMD", shares=100.0, entry_price=100.0, mark=108.0)
    fake.update_group(group.id, stock=stock)
    assert fake.groups[0].stock_leg == stock
    fake.update_group(group.id, clear_stock=True)
    assert fake.groups[0].stock_leg is None


def test_update_unknown_group_raises(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.update_group("nope", name="x")
    assert excinfo.value.code == "GROUP_NOT_FOUND"


def test_delete_group_keeps_the_legs(fake, portfolio):
    before = len(portfolio.all_legs())
    group = fake.create_group("custom", "Bag", ["row:7"])
    fake.delete_group(group.id)
    assert fake.groups == []
    assert len(fake.portfolio.all_legs()) == before
    assert fake.leg_index()["row:7"].display_symbol


def test_delete_unknown_group_raises(fake):
    with pytest.raises(GroupError) as excinfo:
        fake.delete_group("nope")
    assert excinfo.value.code == "GROUP_NOT_FOUND"


def test_rename_group_uses_the_update_path(fake):
    group = fake.create_group("custom", "Bag", ["row:7"])
    renamed = fake.rename_group(group.id, "Purse")
    assert renamed.name == "Purse"
    assert renamed.leg_ids == ["row:7"]


def test_prune_groups_drops_missing_legs_and_empty_groups(fake):
    first = fake.create_group("custom", "Keeps one", ["row:7", "row:8"])
    second = fake.create_group("custom", "Loses all", ["row:11"])

    removed = fake.prune_groups(["row:7"])

    assert removed == [second.id]
    assert [group.id for group in fake.groups] == [first.id]
    assert fake.groups[0].leg_ids == ["row:7"]


def test_prune_groups_is_a_no_op_when_everything_exists(fake):
    fake.create_group("custom", "Bag", ["row:7"])
    assert fake.prune_groups([f"row:{row}" for row in range(5, 14)]) == []


def test_group_for_leg_and_grouped_leg_ids(fake):
    group = fake.create_group("custom", "Bag", ["row:7", "row:8"])
    assert fake.group_for_leg("row:7") is group
    assert fake.group_for_leg("row:9") is None
    assert fake.grouped_leg_ids() == {"row:7", "row:8"}
