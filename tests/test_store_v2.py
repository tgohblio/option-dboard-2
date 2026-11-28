"""Store v2: strategy groups + market cache, v1 compatibility (architecture §4.4, §12.2).

The migration contract is deliberately narrow:

* v1 still loads (empty groups, pristine market cache) and the file on disk is
  **not** rewritten at boot;
* v2 round-trips groups, the market cache and every legacy leg field;
* groups referencing legs that no longer exist are dropped with a warning.
"""

from __future__ import annotations

import copy
import json

import pytest

from otp_tracker import store
from otp_tracker import pnl
from otp_tracker.models import MarketState, StockLeg, StrategyGroup
from otp_tracker.store import (
    STORE_VERSION,
    Store,
    StoreCorruptError,
    bootstrap,
    groups_from_payload,
    make_payload,
    portfolio_from_payload,
    portfolio_to_payload,
)


def v1_payload(seed_payload: dict) -> dict:
    """A genuine v1 document: no ``market``, no ``strategy_groups``."""
    payload = copy.deepcopy(seed_payload)
    payload["version"] = 1
    payload.pop("strategy_groups", None)
    for block in payload["blocks"]:
        for leg in block["legs"]:
            leg.pop("market", None)
    return payload


def sample_group(**overrides) -> StrategyGroup:
    group = StrategyGroup(
        id="6f0c2f0a-7b1e-4dc9-9b8e-1a2b3c4d5e6f",
        name="AMD Diagonal",
        template_id="diagonal",
        leg_ids=["row:7", "row:8"],
        realized_pl=511.0,
        notes="rolled twice",
        created_at="2026-11-28T05:10:00Z",
        updated_at="2026-11-28T05:12:00Z",
    )
    group.stock_leg = StockLeg(
        symbol="AMD", shares=100.0, entry_price=100.0, mark=108.5, conid=4391
    )
    for key, value in overrides.items():
        setattr(group, key, value)
    return group


def test_store_version_is_two():
    assert STORE_VERSION == 2


def test_payload_always_carries_strategy_groups(seed_payload):
    payload = make_payload(portfolio_from_payload(seed_payload), _ledger())
    assert payload["version"] == 2
    assert payload["strategy_groups"] == []


def test_v2_round_trip_preserves_groups_market_and_legacy_fields(seed_payload):
    portfolio = portfolio_from_payload(seed_payload)
    portfolio.blocks[1].legs[0].market = MarketState(
        conid=730679583,
        multiplier=100,
        mark=0.51,
        bid=0.48,
        ask=0.54,
        last=0.5,
        bid_size=320.0,
        ask_size=410.0,
        underlying_price=84.12,
        underlying_conid=4391,
        iv=41.7,
        delta=0.22,
        gamma=0.01,
        theta=-0.03,
        vega=0.04,
        open_interest=1234.0,
        quality="RpB",
        state="LIVE",
        as_of="2026-11-28T05:12:31.412000+00:00",
        received_at="2026-11-28T05:12:31.980000+00:00",
        source="ib",
    )
    groups = [sample_group()]

    payload = make_payload(portfolio, _ledger(), seed_payload.get("source"), groups)
    reloaded = portfolio_from_payload(payload)
    reloaded_groups, warnings = groups_from_payload(
        payload["strategy_groups"], [f"row:{leg.sheet_row}" for leg in reloaded.all_legs()]
    )

    assert warnings == []
    assert len(reloaded_groups) == 1
    restored = reloaded_groups[0]
    assert restored.id == groups[0].id
    assert restored.name == groups[0].name
    assert restored.template_id == "diagonal"
    assert restored.leg_ids == ["row:7", "row:8"]
    assert restored.realized_pl == 511.0
    assert restored.stock_leg == groups[0].stock_leg
    assert restored.created_at == groups[0].created_at

    market = reloaded.blocks[1].legs[0].market
    assert market == portfolio.blocks[1].legs[0].market

    # Every legacy leg field survives untouched.
    for before, after in zip(portfolio.all_legs(), reloaded.all_legs()):
        assert before.sheet_row == after.sheet_row
        assert before.symbol == after.symbol
        assert before.qty == after.qty
        assert before.entry_price == after.entry_price
        assert before.quote == after.quote
        assert before.visible == after.visible
        assert before.extra_cells == after.extra_cells


def _ledger():
    from otp_tracker.models import MonthlyLedger

    return MonthlyLedger()


def test_pristine_market_is_written_as_null_and_reads_back_default(seed_payload):
    portfolio = portfolio_from_payload(seed_payload)
    payload = portfolio_to_payload(portfolio)
    assert all(leg["market"] is None for block in payload["blocks"] for leg in block["legs"])
    reloaded = portfolio_from_payload(payload)
    assert all(leg.market == MarketState() for leg in reloaded.all_legs())


def test_v1_payload_loads_with_empty_groups_and_is_not_rewritten(tmp_path, seed_payload):
    path = tmp_path / "store.json"
    store_ = Store(path)
    store_.save_payload(v1_payload(seed_payload))
    before = path.read_bytes()

    boot = bootstrap(store_)

    assert boot.origin == "store"
    assert boot.groups == []
    assert all(leg.market == MarketState() for leg in boot.portfolio.all_legs())
    assert len(boot.portfolio.all_legs()) == 9
    assert path.read_bytes() == before  # never rewritten at boot
    assert boot.warnings == []


def test_v1_boot_payload_upgrades_to_v2_on_the_next_save(tmp_path, seed_payload):
    path = tmp_path / "store.json"
    store_ = Store(path)
    store_.save_payload(v1_payload(seed_payload))
    boot = bootstrap(store_)

    store_.save_payload(boot.payload)
    written = json.loads(path.read_text(encoding="utf-8"))
    assert written["version"] == 2
    assert written["strategy_groups"] == []


def test_dangling_group_is_pruned_with_a_warning(tmp_path, seed_payload):
    payload = copy.deepcopy(seed_payload)
    payload["strategy_groups"] = [
        store.group_to_payload(sample_group()),
        store.group_to_payload(sample_group(id="g-orphan", name="Orphan", leg_ids=["row:404"])),
    ]
    path = tmp_path / "store.json"
    Store(path).save_payload(payload)

    boot = bootstrap(Store(path))

    assert [group.id for group in boot.groups] == [sample_group().id]
    assert any("GROUP_PRUNED" in warning and "Orphan" in warning for warning in boot.warnings)


def test_groups_from_payload_skips_malformed_records():
    groups, warnings = groups_from_payload([{"name": "no id"}, {"id": "x", "name": "ok", "leg_ids": []}])
    assert [group.id for group in groups] == ["x"]
    assert len(warnings) == 1


def test_groups_from_payload_rejects_non_list():
    groups, warnings = groups_from_payload({"nope": True})
    assert groups == []
    assert warnings and "strategy_groups" in warnings[0]


def test_strategy_groups_must_be_a_list(tmp_path):
    path = tmp_path / "store.json"
    path.write_text(json.dumps({"version": 2, "blocks": [], "strategy_groups": {}}), encoding="utf-8")
    with pytest.raises(StoreCorruptError):
        Store(path).load_payload()


def test_unsupported_future_version_is_corrupt(tmp_path):
    path = tmp_path / "store.json"
    path.write_text(json.dumps({"version": 3, "blocks": []}), encoding="utf-8")
    with pytest.raises(StoreCorruptError):
        Store(path).load_payload()


def test_atomic_write_leaves_no_temp_file(tmp_path, seed_payload):
    store_ = Store(tmp_path / "nested" / "store.json")
    store_.save_payload(make_payload(portfolio_from_payload(seed_payload), _ledger(), groups=[]))
    leftovers = [item.name for item in store_.path.parent.iterdir() if item.name != store_.path.name]
    assert leftovers == []


def test_boot_demotes_persisted_live_market_to_cached(tmp_path, seed_payload):
    portfolio = portfolio_from_payload(seed_payload)
    portfolio.blocks[1].legs[0].market = MarketState(mark=0.51, state="LIVE", source="ib")
    payload = make_payload(portfolio, _ledger(), seed_payload.get("source"), [])
    path = tmp_path / "store.json"
    Store(path).save_payload(payload)

    boot = bootstrap(Store(path))

    assert boot.portfolio.blocks[1].legs[0].market.state == "CACHED"
    # The pure deserializer stays byte-faithful (round-trip tests rely on it).
    assert portfolio_from_payload(payload).blocks[1].legs[0].market.state == "LIVE"


def test_boot_result_payload_carries_groups(tmp_path, seed_payload):
    portfolio = portfolio_from_payload(seed_payload)
    groups = [sample_group()]
    path = tmp_path / "store.json"
    Store(path).save_payload(make_payload(portfolio, _ledger(), seed_payload.get("source"), groups))

    boot = bootstrap(Store(path))

    assert [group.id for group in boot.groups] == [groups[0].id]
    assert store.groups_from_payload(boot.payload["strategy_groups"])[0][0].name == "AMD Diagonal"


def test_committed_seed_is_v2_and_loads():
    boot = store.load_seed()
    assert boot.origin == "seed"
    assert boot.groups == []
    assert len(boot.portfolio.all_legs()) == 9
    assert len(boot.ledger.months) > 0


def test_group_pnl_survives_a_store_round_trip(tmp_path, seed_payload):
    """End-to-end: persist a diagonal, reload it and get the workbook parity total."""
    portfolio = portfolio_from_payload(seed_payload)
    groups = [sample_group(realized_pl=511.0)]
    groups[0].stock_leg = None  # pure option diagonal, matches workbook Y8
    path = tmp_path / "store.json"
    Store(path).save_payload(make_payload(portfolio, _ledger(), None, groups))

    boot = bootstrap(Store(path))
    from otp_tracker.legs import index_by_id, project_portfolio

    index = index_by_id(project_portfolio(boot.portfolio))
    result = pnl.group_pnl(boot.groups[0], index)
    assert result.total_pl == pytest.approx(-2139.0, abs=1e-9)
