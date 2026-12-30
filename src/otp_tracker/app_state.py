"""Application state: the single Portfolio + MonthlyLedger, live control refs, autosave.

Views are rebuilt by the router when the route changes; within a route they
mutate the model and then call :meth:`AppState.refresh`, which **rebinds** the
grid collections (Flet pitfall A) and flushes the UI.  Persistence is debounced
500 ms so every mutation survives an abrupt close (docs/spec.md §11.6, §12).
"""

from __future__ import annotations

import asyncio
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import flet as ft

from . import calculations, store
from .legs import OptionLeg, index_by_id, leg_id_for, project_portfolio
from .models import Leg, MarketState, MonthlyLedger, Portfolio, PositionBlock, StrategyGroup
from .store import BootResult, DataSourceError, Store

try:  # pragma: no cover - the normal path once the grouping workstream lands
    from .groups_state import GroupsMixin  # type: ignore[assignment]
except ModuleNotFoundError as _missing_groups:  # noqa: N816 - module-level probe
    # ``groups_state.py`` belongs to t_d4dbbb51.  Before it lands the Strategies
    # screen still needs a base class and an empty ``groups`` list, so declare the
    # mixin's annotations here; the real implementation replaces this silently.
    if (_missing_groups.name or "").rsplit(".", 1)[-1] != "groups_state":
        raise

    class GroupsMixin:  # type: ignore[no-redef]
        """Type-only stand-in used until ``groups_state.py`` exists."""

        groups: list[StrategyGroup]
        selection: set[str]


__all__ = ["AppState", "init_state", "get_state", "DataSourceError"]

_AUTOSAVE_DELAY = 0.5


@dataclass
class AppState(GroupsMixin):
    portfolio: Portfolio
    ledger: MonthlyLedger
    store: Store
    source: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)

    show_market: bool = True
    selected_leg: Leg | None = None
    status: str = "Ready"
    changed_since_save: bool = False

    # strategy groups (persisted) + ephemeral checkbox selection (§3.3, §7)
    groups: list[StrategyGroup] = field(default_factory=list)
    selection: set[str] = field(default_factory=set)
    selection_revision: int = 0
    group_edit_id: str | None = None
    expanded_group_ids: set[str] = field(default_factory=set)

    # live-data mirrors, written by the MarketSink wrapper (t_7c1db41c)
    market_status: Any = None
    market_loading: bool = True
    market_mode: str = ""

    page: ft.Page | None = None
    navigate: Any = None  # callable(route) injected by the shell

    # live control bindings, refreshed by each view mount
    grid: Any = None
    status_text: Any = None
    totals: dict[str, Any] = field(default_factory=dict)
    contract_table: Any = None  # ContractTableView on the Strategies route
    strategy_refresh: Any = None  # callable() that re-renders strip + banner

    #: Legs quoted on the ~1 s cadence after a strategy is confirmed.
    #: Empty means the normal whole-book cadence applies.
    live_focus_ids: set[str] = field(default_factory=set)

    _autosave_pending: bool = False
    _autosave_running: bool = False
    _revision: int = 0

    # ------------------------------------------------------------------ data
    def payload(self) -> dict[str, Any]:
        # Groups are part of the store-v2 payload; ``make_payload`` prunes nothing,
        # so AppState must hand it the live list (§4.4).
        return store.make_payload(self.portfolio, self.ledger, self.source, groups=self.groups)

    def blocks(self) -> list[PositionBlock]:
        return self.portfolio.blocks

    def legs(self) -> list[Leg]:
        return self.portfolio.all_legs()

    def block_of(self, leg: Leg) -> PositionBlock | None:
        return self.portfolio.find_block(leg.sheet_row)

    def total_delta(self) -> float:
        return calculations.portfolio_total_delta(self.portfolio.blocks)

    def total_theta(self) -> float:
        return calculations.portfolio_total_theta(self.portfolio.blocks)

    def open_pl(self) -> float:
        return calculations.portfolio_open_pl(self.portfolio.blocks)

    def total_pl(self) -> float:
        return calculations.portfolio_total_pl(self.portfolio.blocks)

    def total_capital(self) -> float:
        return calculations.portfolio_capital(self.portfolio.blocks)

    # ------------------------------------------------------------- mutations
    def next_row(self) -> int:
        return self.portfolio.next_sheet_row()

    def append_leg(self, leg: Leg, block: PositionBlock | None = None) -> PositionBlock:
        """Append ``leg`` to ``block`` (or the last block, creating one if needed)."""
        target = block or (self.portfolio.blocks[-1] if self.portfolio.blocks else None)
        if target is None:
            target = PositionBlock(row_start=leg.sheet_row, row_end=leg.sheet_row)
            self.portfolio.blocks.append(target)
        target.legs.append(leg)
        target.row_end = max(target.row_end, leg.sheet_row)
        self._prune_selection()
        return target

    def remove_leg(self, leg: Leg) -> None:
        block = self.block_of(leg)
        if block is None:
            return
        block.legs = [item for item in block.legs if item.sheet_row != leg.sheet_row]
        if not block.legs:
            self.portfolio.blocks = [item for item in self.portfolio.blocks if item is not block]
        else:
            block.row_end = max(item.sheet_row for item in block.legs)
        if self.selected_leg is leg:
            self.selected_leg = None
        self._prune_selection()
        self._prune_groups_after_removal()

    def _prune_groups_after_removal(self) -> None:
        """Drop the deleted leg from every group; report groups left empty (§6.3.4).

        ``prune_groups`` removes emptied groups from ``self.groups``, so the names
        are captured first and only the ids it actually removed are reported.
        """
        current_ids = self.leg_ids()
        stale = [
            (group.id, group.name)
            for group in self.groups
            if any(leg_id not in current_ids for leg_id in group.leg_ids)
        ]
        if not stale:
            return
        removed = set(self.prune_groups(current_ids))
        names = ", ".join(
            f"\u201c{name}\u201d" for group_id, name in stale if group_id in removed
        )
        if names:
            self.set_status(f"Group(s) {names} removed: they had no remaining legs.")
        self.touch()

    def replace_portfolio(
        self,
        portfolio: Portfolio,
        ledger: MonthlyLedger,
        source: dict[str, Any] | None = None,
        warnings: Iterable[str] = (),
    ) -> None:
        """Swap the whole dataset (workbook import, architecture §4.4 rule 5).

        Row identity changes with the new portfolio, so every strategy group and
        the ephemeral selection/group-edit UI state are dropped instead of being
        left dangling until the next boot.
        """
        if self.live_focus_ids:
            # Row identity changes: the watched legs no longer exist.
            self.stop_live_refresh()
        self.portfolio = portfolio
        self.ledger = ledger
        self.source = source
        self.warnings = list(warnings)
        self.selected_leg = None
        self.groups = []
        self.expanded_group_ids = set()
        self.group_edit_id = None
        self.clear_selection()

    def new_leg(self, **kwargs: Any) -> Leg:
        row = self.next_row()
        leg = Leg(sheet_row=row, symbol=None, entry_date=None, qty=0.0, entry_price=None)
        for key, value in kwargs.items():
            setattr(leg, key, value)
        return leg

    # --------------------------------------------------- normalized projections
    def projected_legs(self) -> list[OptionLeg]:
        """Every leg as a normalized :class:`OptionLeg`, in table (sheet) order."""
        return project_portfolio(self.portfolio)

    def projected_index(self) -> dict[str, OptionLeg]:
        """``leg_id -> OptionLeg`` for the current portfolio."""
        return index_by_id(self.projected_legs())

    def leg_ids(self) -> set[str]:
        return {leg_id_for(leg) for leg in self.portfolio.all_legs()}

    def leg_by_id(self, leg_id: str) -> Leg | None:
        for leg in self.portfolio.all_legs():
            if leg_id_for(leg) == leg_id:
                return leg
        return None

    def group_name_for(self, leg_id: str) -> str | None:
        """Name of the group owning ``leg_id``, or ``None``.

        Works with or without ``groups_state.GroupsMixin``: when the mixin has
        landed its ``group_for_leg`` is authoritative, otherwise the raw
        ``groups`` list is scanned.
        """
        getter = getattr(self, "group_for_leg", None)
        if callable(getter):
            group = getter(leg_id)
            return None if group is None else getattr(group, "name", None)
        for group in self.groups:
            if leg_id in group.leg_ids:
                return group.name
        return None

    def is_grouped(self, leg_id: str) -> bool:
        return self.group_name_for(leg_id) is not None

    # ------------------------------------------------ selection (architecture §7)
    def toggle_selection(self, leg_id: str) -> bool:
        """Flip membership of ``leg_id`` and return the new membership.

        Unknown, unresolved and already-grouped ids are ignored (the checkbox is
        disabled for them anyway); the returned flag lets the handler write the
        authoritative value back into the control instead of trusting the widget.
        """
        option = self.projected_index().get(leg_id)
        if option is None:
            return leg_id in self.selection
        if option.valuation == "UNRESOLVED" or self.is_grouped(leg_id):
            return leg_id in self.selection
        if leg_id in self.selection:
            self.selection.discard(leg_id)
        else:
            self.selection.add(leg_id)
        self.selection_revision += 1
        return leg_id in self.selection

    def set_selection(self, leg_ids: Iterable[str]) -> None:
        """Replace the selection, dropping ids that no longer exist.

        Grouped legs are accepted on purpose: editing a group pre-checks its own
        members, and the ownership check happens in ``GroupsMixin.create_group``.
        """
        valid = self.leg_ids()
        self.selection = {leg_id for leg_id in leg_ids if leg_id in valid}
        self.selection_revision += 1

    def clear_selection(self) -> None:
        if self.selection:
            self.selection = set()
        self.selection_revision += 1

    def selected_legs(self) -> list[OptionLeg]:
        """Selected legs projected in table order (never in set iteration order)."""
        if not self.selection:
            return []
        return [leg for leg in self.projected_legs() if leg.leg_id in self.selection]

    def _prune_selection(self) -> None:
        """Intersect the selection with the legs that still exist (§7)."""
        if not self.selection:
            return
        surviving = self.selection & self.leg_ids()
        if surviving != self.selection:
            self.selection = surviving
            self.selection_revision += 1

    # ------------------------------------------------------- market data (sink)
    def apply_market_update(self, updates: Mapping[str, MarketState]) -> None:
        """Store fresh quotes on their legs, then refresh the bound table once.

        Called by the ``MarketSink`` wrapper from the event-loop thread.  Values
        are written onto the persisted legs (so the cache survives a restart) and
        the mounted ``ContractTableView`` is updated **in place** — rows are never
        rebound on a tick (§10.5), which is what keeps scroll position and focus.
        """
        if not updates:
            return
        legs = {leg_id_for(leg): leg for leg in self.portfolio.all_legs()}
        applied = 0
        for leg_id, market in updates.items():
            leg = legs.get(leg_id)
            if leg is None:
                continue
            leg.market = market if isinstance(market, MarketState) else MarketState()
            applied += 1
        if not applied:
            return
        self.market_loading = False
        # Update only the rows that actually received a quote; the table's
        # in-place bindings keep scroll/focus stable and avoid re-rendering the
        # whole book on every tick.
        if self.contract_table is not None:
            projected = {leg.leg_id: leg for leg in self.projected_legs()}
            fresh = [projected[leg_id] for leg_id in updates if leg_id in projected]
            if fresh:
                self.contract_table.update_market(fresh)
        if callable(self.strategy_refresh):
            self.strategy_refresh()
        if self.page is not None:
            self.page.update()

    def start_live_refresh(self, leg_ids: Iterable[str]) -> bool:
        """Watch ``leg_ids`` on the ~1 s cadence after a strategy is confirmed.

        The request goes through the live-data service (the same abstraction the
        "Refresh now" button uses), so the configured adapter/provider stays in
        one place.  Returns False when there is no live service, live data is
        disabled, or none of the ids is quotable; the caller keeps showing
        cached values in that case.  Starting a new confirmation replaces the
        previous focus (no timer is left running).
        """
        ids = {str(leg_id) for leg_id in leg_ids if leg_id}
        if not ids:
            return False
        service = getattr(self, "live_service", None)
        focus = getattr(service, "focus_legs", None)
        if not callable(focus):
            return False
        try:
            if not focus(ids):
                return False
        except Exception:  # noqa: BLE001 - live refresh must never break a confirmation
            return False
        self.live_focus_ids = ids
        return True

    def stop_live_refresh(self) -> bool:
        """Return to the normal refresh cadence; True if a watch was running."""
        service = getattr(self, "live_service", None)
        clear = getattr(service, "clear_focus", None)
        if callable(clear):
            try:
                clear()
            except Exception:  # noqa: BLE001 - cleanup must never raise
                pass
        was_focused = bool(self.live_focus_ids)
        self.live_focus_ids = set()
        return was_focused

    def on_market_status(self, status: Any) -> None:
        """Mirror the live-data ``ConnectionStatus`` into the Strategies banner."""
        self.market_status = status
        state_name = getattr(status, "state", "")
        state_name = str(getattr(state_name, "value", state_name) or "").upper()
        self.market_loading = bool(getattr(status, "connecting", False)) and state_name not in {
            "LIVE",
            "DEGRADED",
            "DISABLED",
            "OFF",
        }
        if callable(self.strategy_refresh):
            self.strategy_refresh()
        if self.page is not None:
            self.page.update()

    # ------------------------------------------------------------ UI plumbing
    def bind(self, grid: Any, status_text: Any, totals: dict[str, Any]) -> None:
        self.grid = grid
        self.status_text = status_text
        self.totals = totals

    def set_status(self, message: str) -> None:
        self.status = message
        if self.status_text is not None:
            self.status_text.value = message

    def refresh(self, message: str | None = None) -> None:
        """Rebind the grid + totals from the model and flush."""
        if message is not None:
            self.status = message
        if self.status_text is not None:
            self.status_text.value = self.status
        if self.grid is not None:
            from .components.position_table import build_columns, build_rows

            self.grid.columns = build_columns(self.show_market)
            self.grid.rows = build_rows(self.portfolio, self.show_market, callbacks=None)
        self._refresh_totals()
        if self.page is not None:
            self.page.update()

    def _refresh_totals(self) -> None:
        from .formatting import format_cell

        updates = {
            "delta": (self.total_delta(), "money"),
            "theta": (self.total_theta(), "money"),
            "pl": (self.total_pl(), "money"),
            "capital": (self.total_capital(), "money_simple"),
        }
        for key, (value, fmt) in updates.items():
            control = self.totals.get(key)
            if control is None:
                continue
            text, color = format_cell(value, fmt)
            control.value = text
            control.color = color

    # ------------------------------------------------------------- autosave
    def touch(self, message: str | None = None) -> None:
        """Mark the state dirty and schedule a debounced save."""
        self.changed_since_save = True
        self._revision += 1
        if message is not None:
            self.set_status(message)
        elif self.status_text is not None:
            self.status_text.value = self.status
        if self.page is not None:
            self.page.run_task(self._debounced_save)

    async def _debounced_save(self) -> None:
        self._autosave_pending = True
        if self._autosave_running:
            return
        self._autosave_running = True
        try:
            while self._autosave_pending:
                self._autosave_pending = False
                await asyncio.sleep(_AUTOSAVE_DELAY)
                if self.changed_since_save:
                    await self.save_async(silent=True)
        finally:
            self._autosave_running = False

    async def save_async(self, silent: bool = False) -> bool:
        revision = self._revision
        try:
            await asyncio.to_thread(self.store.save_payload, self.payload())
        except OSError as exc:
            self.set_status(f"Save failed: {exc}")
            if self.page is not None:
                self.page.update()
            return False
        self.changed_since_save = False
        if not silent or revision != self._revision:
            self.set_status(f"Saved to {self.store.path.name}")
        if self.page is not None:
            self.page.update()
        return True

    def save_now(self) -> bool:
        """Blocking save for shutdown handlers (called off the event loop)."""
        try:
            self.store.save_payload(self.payload())
        except OSError:
            return False
        self.changed_since_save = False
        return True


_STATE: AppState | None = None


def _boot_status(boot: BootResult) -> str:
    """One-line data-source notice for the status strip (docs/spec.md §10.1)."""
    legs = len(boot.portfolio.all_legs())
    blocks = len(boot.portfolio.blocks)
    file_label = (boot.source or {}).get("file") or "workbook"
    if boot.origin == "xlsx":
        status = f"Imported {file_label} — {legs} legs / {blocks} blocks"
    elif boot.origin == "seed":
        status = (
            f"No workbook at {os.environ.get('OTP_TRACKER_XLSX', str(store.DEFAULT_XLSX))} — "
            f"bundled sample data loaded ({legs} legs / {blocks} blocks). "
            "Use Import .xlsx… to load your own copy."
        )
    else:
        status = f"Loaded store {boot.store.path.name} — {legs} legs / {blocks} blocks"
    if boot.warnings:
        status += " · " + " · ".join(boot.warnings[:2])
    return status


def init_state(boot: BootResult, page: ft.Page | None = None) -> AppState:
    global _STATE
    _STATE = AppState(
        portfolio=boot.portfolio,
        ledger=boot.ledger,
        store=boot.store,
        source=boot.source,
        warnings=list(boot.warnings),
        groups=list(getattr(boot, "groups", ()) or ()),
        page=page,
        status=_boot_status(boot),
    )
    return _STATE


def get_state() -> AppState:
    if _STATE is None:
        raise RuntimeError("AppState not initialised — call init_state() from main()")
    return _STATE


def default_store_path() -> Path:
    return store.default_store_path()
