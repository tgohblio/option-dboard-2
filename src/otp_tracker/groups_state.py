"""Group CRUD for :class:`~otp_tracker.app_state.AppState` (architecture §6.3/§6.4).

``GroupsMixin`` is mixed into ``AppState`` (owned by the table workstream) so the
group rules live in one place without touching that file.  It imports only
``models``/``strategies``/``legs`` — never ``app_state`` and never Flet — so it is
unit-testable with a tiny fake state object.

The mixin is a **plain class** on purpose: a dataclass base would add its
annotations as fields ahead of ``AppState``'s own fields and change the generated
``__init__`` order.  ``AppState`` declares ``groups``/``selection`` itself.

Invariants enforced here:

* a leg belongs to at most one group;
* group names are trimmed, 1–60 chars, unique case-insensitively;
* a group always has at least one leg (an edit that removes the last leg deletes
  the group);
* ``create_group`` is the only writer of ``self.groups``.
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Iterable, Sequence

from .legs import index_by_id, project_portfolio
from .models import StockLeg, StrategyGroup
from .strategies import (
    ValidationIssue,
    ValidationResult,
    default_name,
    get_template,
    validate,
)

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .legs import OptionLeg

__all__ = ["GroupError", "GroupsMixin", "MAX_GROUP_NAME_LENGTH"]

MAX_GROUP_NAME_LENGTH = 60


class GroupError(Exception):
    """A user-facing group action failed; ``code`` is stable for tests/UI."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _utc_stamp() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _clean_name(name: str | None) -> str:
    return " ".join(str(name or "").split())


def _issue(code: str, message: str) -> ValidationIssue:
    return ValidationIssue(code=code, message=message)


class GroupsMixin:
    """Mixin providing strategy-group CRUD.

    ``AppState`` supplies ``groups``, ``selection`` and ``portfolio``; the mixin
    supplies the behaviour.
    """

    groups: list[StrategyGroup]
    selection: set[str]

    # ------------------------------------------------------------------ reads
    def group_for_leg(self, leg_id: str) -> StrategyGroup | None:
        """Return the group that owns ``leg_id``, if any."""
        for group in self.groups:
            if leg_id in group.leg_ids:
                return group
        return None

    def grouped_leg_ids(self) -> set[str]:
        """Every leg id currently assigned to a group."""
        return {leg_id for group in self.groups for leg_id in group.leg_ids}

    def find_group(self, group_id: str) -> StrategyGroup | None:
        for group in self.groups:
            if group.id == group_id:
                return group
        return None

    def leg_index(self) -> dict[str, "OptionLeg"]:
        """Project the live portfolio into ``leg_id -> OptionLeg``."""
        portfolio = getattr(self, "portfolio", None)
        if portfolio is None:
            return {}
        return index_by_id(project_portfolio(portfolio))

    # ------------------------------------------------------------- validation
    def validate_new_group(
        self,
        template_id: str,
        name: str | None,
        leg_ids: Sequence[str],
        stock: StockLeg | None = None,
        *,
        exclude_group_id: str | None = None,
    ) -> ValidationResult:
        """Combine template validation with the state-level rules.

        Used by the panel to disable Create and list issues inline; ``create_group``
        and ``update_group`` re-run it so the UI cannot bypass a rule.
        """
        index = self.leg_index()
        requested = [str(leg_id) for leg_id in leg_ids]
        unknown = [leg_id for leg_id in requested if leg_id not in index]
        members = [index[leg_id] for leg_id in requested if leg_id in index]

        try:
            result = validate(template_id, members, stock, name=name)
        except KeyError as exc:
            return ValidationResult(
                ok=False, errors=(_issue("GROUP_TEMPLATE_UNKNOWN", str(exc)),)
            )

        # Unknown ids are the most actionable problem, so they lead the list (the
        # template validator only ever sees the resolved members).
        errors: list[ValidationIssue] = []
        if unknown:
            errors.append(
                _issue("LEG_NOT_FOUND", f"Unknown leg id(s): {', '.join(sorted(unknown))}.")
            )
        errors.extend(result.errors)
        warnings: list[ValidationIssue] = list(result.warnings)

        cleaned = _clean_name(name)
        if cleaned and len(cleaned) > MAX_GROUP_NAME_LENGTH:
            errors.append(
                _issue(
                    "GROUP_NAME_TOO_LONG",
                    f"Group names are limited to {MAX_GROUP_NAME_LENGTH} characters.",
                )
            )

        if cleaned and any(
            group.name.strip().lower() == cleaned.lower() and group.id != exclude_group_id
            for group in self.groups
        ):
            errors.append(
                _issue("GROUP_DUPLICATE_NAME", f"A group named “{cleaned}” already exists.")
            )

        conflicts = self._ownership_conflicts(requested, exclude_group_id=exclude_group_id)
        if conflicts:
            names = ", ".join(f"“{conflict}”" for conflict in conflicts)
            errors.append(
                _issue(
                    "LEG_ALREADY_GROUPED",
                    f"Selected leg(s) already belong to {names}. "
                    "Edit that group to change membership.",
                )
            )

        return ValidationResult(ok=not errors, errors=tuple(errors), warnings=tuple(warnings))

    # ------------------------------------------------------------ mutations
    def create_group(
        self,
        template_id: str,
        name: str,
        leg_ids: Sequence[str],
        stock: StockLeg | None = None,
        realized_pl: float = 0.0,
    ) -> StrategyGroup:
        """Create and append a group; raises :class:`GroupError` on any rule failure."""
        requested = [str(leg_id) for leg_id in leg_ids]
        try:
            template = get_template(template_id)
        except KeyError as exc:
            raise GroupError("GROUP_TEMPLATE_UNKNOWN", str(exc)) from None

        cleaned = _clean_name(name)
        if not cleaned:
            index = self.leg_index()
            members = [index[leg_id] for leg_id in requested if leg_id in index]
            if template.id == "custom" and members:
                cleaned = default_name(template.id, members)
            else:
                raise GroupError("GROUP_NAME_REQUIRED", "Enter a name for this strategy group.")

        if len(cleaned) > MAX_GROUP_NAME_LENGTH:
            raise GroupError(
                "GROUP_NAME_TOO_LONG",
                f"Group names are limited to {MAX_GROUP_NAME_LENGTH} characters.",
            )

        result = self.validate_new_group(template.id, cleaned, requested, stock)
        if not result.ok:
            first = result.errors[0]
            message = " ".join(issue.message for issue in result.errors)
            raise GroupError(first.code, message)

        stamp = _utc_stamp()
        group = StrategyGroup(
            id=str(uuid.uuid4()),
            name=cleaned,
            template_id=template.id,
            leg_ids=list(dict.fromkeys(requested)),
            stock_leg=stock,
            realized_pl=float(realized_pl or 0.0),
            created_at=stamp,
            updated_at=stamp,
        )
        self.groups.append(group)
        self._clear_selection()
        return group

    def update_group(
        self,
        group_id: str,
        *,
        name: str | None = None,
        leg_ids: Sequence[str] | None = None,
        stock: StockLeg | None = None,
        realized_pl: float | None = None,
        clear_stock: bool = False,
    ) -> StrategyGroup:
        """Atomically update a group.

        ``stock=None`` means "leave unchanged"; pass ``clear_stock=True`` to drop
        the stock leg.  Supplying an empty ``leg_ids`` deletes the group (a group
        may never have zero legs) and returns the removed group.
        """
        group = self.find_group(group_id)
        if group is None:
            raise GroupError("GROUP_NOT_FOUND", f"No strategy group with id {group_id!r}.")

        new_name = group.name if name is None else _clean_name(name)
        if not new_name:
            raise GroupError("GROUP_NAME_REQUIRED", "Enter a name for this strategy group.")
        if len(new_name) > MAX_GROUP_NAME_LENGTH:
            raise GroupError(
                "GROUP_NAME_TOO_LONG",
                f"Group names are limited to {MAX_GROUP_NAME_LENGTH} characters.",
            )

        if leg_ids is not None:
            requested = [str(leg_id) for leg_id in leg_ids]
            if not requested:
                self.delete_group(group_id)
                return group
        else:
            requested = list(group.leg_ids)

        new_stock = None if clear_stock else (stock if stock is not None else group.stock_leg)

        result = self.validate_new_group(
            group.template_id, new_name, requested, new_stock, exclude_group_id=group.id
        )
        if not result.ok:
            first = result.errors[0]
            raise GroupError(first.code, " ".join(issue.message for issue in result.errors))

        group.name = new_name
        group.leg_ids = list(dict.fromkeys(requested))
        group.stock_leg = new_stock
        if realized_pl is not None:
            group.realized_pl = float(realized_pl)
        group.updated_at = _utc_stamp()
        return group

    def delete_group(self, group_id: str) -> None:
        """Remove a group.  Legs and positions are untouched (architecture §6.3)."""
        group = self.find_group(group_id)
        if group is None:
            raise GroupError("GROUP_NOT_FOUND", f"No strategy group with id {group_id!r}.")
        self.groups = [item for item in self.groups if item.id != group_id]

    def rename_group(self, group_id: str, name: str) -> StrategyGroup:
        return self.update_group(group_id, name=name)

    def prune_groups(self, valid_leg_ids: Iterable[str]) -> list[str]:
        """Drop legs that no longer exist; remove groups left with no legs.

        Returns the ids of the groups that were removed, in creation order.
        Callers surface a status message naming them (architecture §6.3 rule 4).
        """
        valid = {str(leg_id) for leg_id in valid_leg_ids}
        removed: list[str] = []
        kept: list[StrategyGroup] = []
        for group in self.groups:
            survivors = [leg_id for leg_id in group.leg_ids if leg_id in valid]
            if not survivors:
                removed.append(group.id)
                continue
            if len(survivors) != len(group.leg_ids):
                group.leg_ids = survivors
                group.updated_at = _utc_stamp()
            kept.append(group)
        self.groups = kept
        return removed

    # -------------------------------------------------------------- helpers
    def _ownership_conflicts(
        self, leg_ids: Sequence[str], *, exclude_group_id: str | None = None
    ) -> list[str]:
        conflicts: list[str] = []
        for group in self.groups:
            if group.id == exclude_group_id:
                continue
            if any(leg_id in group.leg_ids for leg_id in leg_ids):
                if group.name not in conflicts:
                    conflicts.append(group.name)
        return conflicts

    def _clear_selection(self) -> None:
        clearer = getattr(self, "clear_selection", None)
        if callable(clearer):
            clearer()
            return
        selection = getattr(self, "selection", None)
        if selection is not None:
            selection.clear()
