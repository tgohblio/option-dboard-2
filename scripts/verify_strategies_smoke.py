"""Strategies-screen smoke test — headless, fixture mode, no network.

Run from the project root:

    IB_MODE=fixture .venv/bin/python scripts/verify_strategies_smoke.py

What it proves (architecture §13.1 Gate A + §15.5):

  * ``/strategies`` renders one row per leg, 16 columns, sticky header, 1360 px;
  * every row has a keyed, labelled checkbox; unresolved/grouped rows are disabled;
  * toggling a checkbox updates the shared selection, the row tint and the strip
    in one frame, and never creates a duplicate;
  * a real ``LiveDataService.refresh_once()`` through the ``FixtureAdapter``
    feeds ``AppState.apply_market_update`` and the table repaints **in place**
    (same ``DataRow2`` object) with LIVE marks and recomputed P/L.

Only ``ft.Page`` is faked; every widget comes from the app's own builders.
"""

from __future__ import annotations

import asyncio
import os
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / "src"))

os.environ["OTP_TRACKER_STORE"] = str(Path(tempfile.mkdtemp(prefix="otp_strategy_smoke_")) / "store.json")
os.environ["IB_MODE"] = "fixture"

from tests.conftest import StubPage, by_key, walk  # noqa: E402

from otp_tracker import app_state as app_state_mod  # noqa: E402
from otp_tracker.app import build_app  # noqa: E402
from otp_tracker.store import bootstrap  # noqa: E402

failures: list[str] = []


def check(label: str, actual, expected) -> None:
    if actual != expected:
        failures.append(f"{label}: actual={actual!r} expected={expected!r}")


def ok(label: str, condition: bool) -> None:
    if not condition:
        failures.append(f"{label}: condition failed")


def close_to(label: str, actual, expected, tol: float = 1e-6) -> None:
    if actual is None or abs(actual - expected) > tol:
        failures.append(f"{label}: actual={actual!r} expected≈{expected!r}")


def text_of(root, key) -> str:
    control = by_key(root, key)
    return "" if control is None else str(getattr(control, "value", ""))


def main() -> int:
    page = StubPage()
    boot = bootstrap()
    state = app_state_mod.init_state(boot, page)
    root = build_app(page)

    # ---------------------------------------------------------------- routing
    state.navigate("/strategies")
    view = by_key(root, "contract-table")
    ok("strategies route renders the contract table", view is not None)
    check("rows (one per leg)", len(view.rows), 9)
    check("columns", len(view.columns), 16)
    check("min_width", view.min_width, 1360)
    check("fixed_left_columns", view.fixed_left_columns, 3)
    check("data_row_height", view.data_row_height, 34)
    check("title", text_of(root, "strategy-title"), "Strategy Builder")

    table = state.contract_table
    check("checkbox per row", len(table.checkboxes), 9)
    ok("checkbox keys", all(key == f"leg-check-{leg_id}" for leg_id, key in
                            ((lid, c.key) for lid, c in table.checkboxes.items())))
    ok("accessible labels", all(c.semantics_label for c in table.checkboxes.values()))
    check("blank-symbol row disabled", table.checkboxes["row:5"].disabled, True)
    check("valid row enabled", table.checkboxes["row:7"].disabled, False)

    # --------------------------------------------------------------- selection
    updates_before = page.updates
    table.checkboxes["row:7"].on_change(None)
    check("selection after toggle", state.selection, {"row:7"})
    check("checkbox value", table.checkboxes["row:7"].value, True)
    check("row tint", table.row_controls["row:7"].color, "#E8F0FE")
    check("row selected flag", table.row_controls["row:7"].selected, True)
    check("one flush per toggle", page.updates, updates_before + 1)
    ok("strip reports the selection", "1 leg(s) selected" in text_of(root, "selection-strip"))

    table.checkboxes["row:7"].on_change(None)
    check("toggle is idempotent (no duplicates)", state.selection, set())
    table.checkboxes["row:7"].on_change(None)  # leave one selected for the P/L strip

    # ------------------------------------------------- fixture live data tick
    from main import _build_service  # noqa: PLC0415 - env must be set first

    service = _build_service(state)
    check("fixture mode", state.market_mode, "fixture")
    row_obj = table.row_controls["row:7"]
    mark_obj = table.leg_control("row:7", "mark")
    pl_before = table.leg_control("row:8", "pl").value

    asyncio.run(service.refresh_once())

    check("row object stable across a tick", table.row_controls["row:7"] is row_obj, True)
    check("bound mark control stable", table.leg_control("row:7", "mark") is mark_obj, True)
    check("row 7 source after tick", table.leg_control("row:7", "src").value, "LIVE")
    check("row 7 mark after tick", table.leg_control("row:7", "mark").value, "0.51")
    check("row 7 P/L after tick", table.leg_control("row:7", "pl").value, "51.00")
    check("row 8 P/L unchanged text for the same marks", table.leg_control("row:8", "pl").value, pl_before)
    check("row 7 as-of populated", len(table.leg_control("row:7", "asof").value), 8)
    ok("leg market state stored", state.leg_by_id("row:7").market.mark == 0.51)
    ok("fixture banner", "fixture data" in text_of(root, "strategy-banner-text"))

    # §8.4 caps contract resolution at 5 per tick, so 5 of the 7 contracts are live
    # after the first tick and the remainder resolve on the next one (never dropped).
    live_after_first = sum(1 for leg in state.projected_legs() if leg.valuation == "LIVE")
    check("live legs after tick 1 (resolution budget)", live_after_first, 5)

    asyncio.run(service.refresh_once())
    live_after_second = sum(1 for leg in state.projected_legs() if leg.valuation == "LIVE")
    check("live legs after tick 2", live_after_second, 7)
    check("row 12 source after tick 2", table.leg_control("row:12", "src").value, "LIVE")
    check("row 12 P/L (10 short lots)", table.leg_control("row:12", "pl").value, "810.00")

    # ------------------------------------------------------------ group panel
    ok("group panel mounted", by_key(root, "group-create-card") is not None)
    ok("group totals strip", by_key(root, "group-totals") is not None)

    # --------------------------------------------------------------- summary
    page.close_pending()
    if failures:
        print("FAILED")
        for item in failures:
            print(f"  - {item}")
        return 1
    print("strategies smoke: OK")
    print(
        f"  legs=9 rows=9 cols=16 selected={len(state.selection)} "
        f"live={sum(1 for leg in state.projected_legs() if leg.valuation == 'LIVE')} "
        f"unresolved={sum(1 for leg in state.projected_legs() if leg.valuation == 'UNRESOLVED')}"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
