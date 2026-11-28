"""Refresh service: cadence, auth gate, rate limits, staleness, fixtures (§12.2)."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from otp_tracker.market.config import IbConfig
from otp_tracker.market.errors import (
    CODE_GATEWAY_UNREACHABLE,
    CODE_PARTIAL_BATCH,
    CODE_RATE_LIMITED,
    CODE_SESSION_REQUIRED,
    CODE_STALE_DATA,
    IbContractUnresolved,
    IbGatewayUnreachable,
    IbRateLimited,
)
from otp_tracker.market.fixtures import FixtureAdapter, NullAdapter
from otp_tracker.market.port import (
    AuthStatus,
    ConnectionState,
    ContractRef,
    QuoteTarget,
    RawQuote,
)
from otp_tracker.market.service import LiveDataService

FIXTURES = Path(__file__).parent / "fixtures" / "ib"
WALL = 1_795_842_000.0  # 2026-11-28T05:00:00Z — matches the recorded fixtures


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class Sink:
    def __init__(self, targets) -> None:
        self.targets = list(targets)
        self.updates: list[dict] = []
        self.statuses: list = []

    def quote_targets(self):
        return list(self.targets)

    def on_market_update(self, updates):
        self.updates.append(dict(updates))

    def on_market_status(self, status):
        self.statuses.append(status)


class FakeAdapter:
    source_name = "ib"

    def __init__(self, *, auth=None, quotes=None, refs=None) -> None:
        self.auth = auth or AuthStatus(authenticated=True, connected=True, established=True)
        self.quotes = dict(quotes or {})
        self.refs = dict(refs or {})
        self.auth_calls = 0
        self.init_calls = 0
        self.tickle_calls = 0
        self.snapshot_calls = 0
        self.resolve_calls: list[str] = []
        self.snapshot_error: Exception | None = None
        self.resolve_error: Exception | None = None
        self.snapshot_delay = 0.0

    def auth_status(self):
        self.auth_calls += 1
        return self.auth

    def init_brokerage_session(self):
        self.init_calls += 1
        return AuthStatus(authenticated=True, connected=True, established=True)

    def keepalive(self):
        self.tickle_calls += 1

    def accounts(self):
        return ["DU1234567"]

    def positions(self, account_id):
        return []

    def resolve_option(self, osi):
        self.resolve_calls.append(osi)
        if self.resolve_error is not None:
            raise self.resolve_error
        ref = self.refs.get(osi)
        if ref is None:
            raise IbContractUnresolved(f"no ref for {osi}")
        return ref

    def resolve_underlying(self, ticker):
        raise IbContractUnresolved(ticker)

    def snapshots(self, conids, fields):
        self.snapshot_calls += 1
        if self.snapshot_delay:
            time.sleep(self.snapshot_delay)
        if self.snapshot_error is not None:
            raise self.snapshot_error
        return {int(conid): self.quotes[int(conid)] for conid in conids if int(conid) in self.quotes}


def quote(conid: int, **fields) -> RawQuote:
    payload = {
        "6509": "RpB",
        "_updated": int(WALL * 1000),
        "31": "0.50",
        "84": "0.48",
        "86": "0.54",
        "7635": "0.51",
    }
    payload.update(fields)
    return RawQuote(conid, payload)


def make_service(adapter, sink, *, clock=None, config=None, sleeps=None):
    clock = clock or FakeClock()
    recorded = sleeps if sleeps is not None else []

    async def _sleep(seconds: float) -> None:
        recorded.append(seconds)

    service = LiveDataService(
        sink,
        adapter,
        config or IbConfig(mode="cpgw"),
        clock=clock,
        sleep=_sleep,
        wall_clock=lambda: WALL,
        random_source=lambda: 0.5,
    )
    return service, clock, recorded


# ------------------------------------------------------------------- ticks
def test_first_tick_fetches_and_delivers_a_market_state() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583)})
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    result = asyncio.run(service.refresh_once())

    assert result.fetched == 1
    assert result.failed == 0
    assert adapter.auth_calls == 1
    assert adapter.snapshot_calls == 1
    update = sink.updates[-1]["row:7"]
    assert update.mark == 0.51
    assert update.state == "LIVE"
    assert sink.statuses[-1].state is ConnectionState.LIVE
    assert sink.statuses[-1].message.startswith("IB LIVE")


def test_second_tick_reuses_the_session_and_skips_auth() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583)})
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())
    asyncio.run(service.refresh_once())

    assert adapter.auth_calls == 1  # /iserver/auth/status is checked at most once a minute
    assert adapter.snapshot_calls == 2


def test_auth_required_blocks_all_quote_calls() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(auth=AuthStatus(authenticated=False, connected=False))
    sink = Sink([target])
    service, clock, _ = make_service(adapter, sink)

    result = asyncio.run(service.refresh_once())

    assert result.fetched == 0
    assert adapter.snapshot_calls == 0
    status = sink.statuses[-1]
    assert status.state is ConnectionState.AUTH_REQUIRED
    assert status.code == CODE_SESSION_REQUIRED
    assert "log in" in status.message

    # A second tick inside the 60s recheck window must stay quiet (§8.2: no 401 storms).
    clock.now += 5
    asyncio.run(service.refresh_once())
    assert adapter.auth_calls == 1
    assert adapter.snapshot_calls == 0
    assert sink.statuses[-1].state is ConnectionState.AUTH_REQUIRED


def test_fields_budget_stays_under_ib_limit() -> None:
    from otp_tracker.market.service import DEFAULT_FIELDS, UNDERLYING_FIELDS

    assert len(DEFAULT_FIELDS) == 19
    assert len(set(DEFAULT_FIELDS)) == len(DEFAULT_FIELDS)
    assert len(DEFAULT_FIELDS) <= 50
    assert len(UNDERLYING_FIELDS) <= 50


def test_batch_round_robins_past_one_hundred_conids() -> None:
    from otp_tracker.market.service import MAX_LEGS_PER_TICK

    sink = Sink([])
    service, _, _ = make_service(FakeAdapter(), sink)
    conid_map = {conid: [QuoteTarget(f"row:{conid}", f"X{conid}")] for conid in range(150)}

    first = service._batch(conid_map)
    second = service._batch(conid_map)
    third = service._batch(conid_map)

    assert len(first) == MAX_LEGS_PER_TICK == 100
    assert first[0] == 0
    assert second[0] == 100
    assert len(second) == 100
    assert second[-1] == 49 and second[50] == 0
    assert third[0] == 50  # cursor wrapped: 50..149 then 0..49
    assert set(first) | set(second) == set(range(150))


def test_very_stale_quote_reports_the_oldest_timestamp() -> None:
    stale_ms = int((WALL - 7_200) * 1000)
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583, _updated=stale_ms)})
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())

    message = sink.statuses[-1].message
    assert message.startswith("market data stale since ")
    assert "stale quote(s)" in message


def test_rate_limit_sets_a_cooldown_and_stops_calling_out() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583)})
    adapter.snapshot_error = IbRateLimited("slow down", retry_after=30)
    sink = Sink([target])
    service, clock, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())
    assert sink.statuses[-1].state is ConnectionState.RATE_LIMITED
    assert sink.statuses[-1].code == CODE_RATE_LIMITED
    assert adapter.snapshot_calls == 1

    adapter.snapshot_error = None
    clock.now += 5  # still inside the 30s cooldown
    result = asyncio.run(service.refresh_once())
    assert result.skipped is False
    assert adapter.snapshot_calls == 1
    assert sink.statuses[-1].retry_in == pytest.approx(25)


def test_gateway_unreachable_maps_to_offline_status() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter()
    adapter.snapshot_error = IbGatewayUnreachable("refused")
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())

    status = sink.statuses[-1]
    assert status.state is ConnectionState.OFFLINE
    assert status.code == CODE_GATEWAY_UNREACHABLE


def test_stale_quote_downgrades_the_status() -> None:
    stale_ms = int((WALL - 7_200) * 1000)
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583, _updated=stale_ms)})
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())

    status = sink.statuses[-1]
    assert status.stale == 1
    assert status.state is ConnectionState.DEGRADED
    assert status.code == CODE_STALE_DATA
    assert "stale" in status.message


def test_partial_batch_is_reported_but_other_rows_update() -> None:
    targets = [
        QuoteTarget("row:7", "AMD220715C00085000", conid=730679583),
        QuoteTarget("row:8", "AMD221021C00100000", conid=733773440),
    ]
    adapter = FakeAdapter(quotes={730679583: quote(730679583)})  # second conid missing
    sink = Sink(targets)
    service, _, _ = make_service(adapter, sink)

    result = asyncio.run(service.refresh_once())

    assert result.fetched == 1
    assert result.failed == 1
    assert "row:8" not in sink.updates[-1]
    status = sink.statuses[-1]
    assert status.code == CODE_PARTIAL_BATCH
    assert status.failed == 1


# --------------------------------------------------------------- resolution
def test_resolution_budget_is_five_contracts_per_tick() -> None:
    targets = [
        QuoteTarget(f"row:{row}", f"AMD220715C00085{row:03d}") for row in range(7, 15)
    ]
    adapter = FakeAdapter()
    adapter.resolve_error = IbContractUnresolved("nope")
    sink = Sink(targets)
    service, clock, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())
    assert len(adapter.resolve_calls) == 5
    assert sink.statuses[-1].unresolved == 8

    clock.now += 10
    asyncio.run(service.refresh_once())
    assert len(adapter.resolve_calls) == 10  # failed legs are retried, still ≤5/tick

    clock.now += 61  # rolling-minute budget resets
    asyncio.run(service.refresh_once())
    assert len(adapter.resolve_calls) == 15


def test_unresolved_legs_without_a_mark_are_flagged() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", has_mark=False)
    adapter = FakeAdapter()
    adapter.resolve_error = IbContractUnresolved("nope")
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())

    update = sink.updates[-1]["row:7"]
    assert update.state == "UNRESOLVED"
    assert update.error == "IB_CONTRACT_UNRESOLVED"


def test_unresolved_leg_with_a_cached_mark_is_left_untouched() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", has_mark=True, cached_state="CACHED")
    adapter = FakeAdapter()
    adapter.resolve_error = IbContractUnresolved("nope")
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())

    assert sink.updates == []  # keep the cached value rather than wiping it


# ---------------------------------------------------------------- lifecycle
def test_refresh_once_does_not_overlap_itself() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583)})
    adapter.snapshot_delay = 0.05
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    async def scenario():
        first = asyncio.ensure_future(service.refresh_once())
        await asyncio.sleep(0.01)
        second = await service.refresh_once()
        return await first, second

    first, second = asyncio.run(scenario())
    assert second.skipped is True
    assert first.skipped is False
    assert adapter.snapshot_calls == 1


def test_stop_cancels_the_loop_cleanly() -> None:
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=730679583)
    adapter = FakeAdapter(quotes={730679583: quote(730679583)})
    sink = Sink([target])

    class FakePage:
        def __init__(self) -> None:
            self.task = None

        def run_task(self, handler, *args, **kwargs):
            self.task = asyncio.ensure_future(handler(*args, **kwargs))
            return self.task

    async def scenario():
        service = LiveDataService(
            sink,
            adapter,
            IbConfig(mode="cpgw"),
            clock=FakeClock(),
            sleep=lambda seconds: asyncio.sleep(3600),
            wall_clock=lambda: WALL,
        )
        page = FakePage()
        service.start(page)
        await asyncio.sleep(0.02)
        await service.stop()
        return service, page.task

    service, task = asyncio.run(scenario())
    assert task.done()
    assert service.status.state is ConnectionState.DISABLED


def test_off_mode_never_calls_the_adapter() -> None:
    adapter = NullAdapter()
    sink = Sink([QuoteTarget("row:7", "AMD220715C00085000")])
    service, _, _ = make_service(adapter, sink, config=IbConfig(mode="off"))

    result = asyncio.run(service.refresh_once())

    assert result.fetched == 0
    assert sink.statuses[-1].state is ConnectionState.DISABLED


# ------------------------------------------------------------------ fixtures
def test_fixture_mode_moves_marks_end_to_end() -> None:
    config = IbConfig(mode="fixture", fixture_path=str(FIXTURES / "demo.json"))
    adapter = FixtureAdapter(config, clock=lambda: WALL)
    targets = [
        QuoteTarget("row:7", "AMD220715C00085000"),
        QuoteTarget("row:8", "AMD221021C00100000"),
    ]
    sink = Sink(targets)
    service, _, _ = make_service(adapter, sink, config=config)

    first = asyncio.run(service.refresh_once())
    assert first.fetched == 2
    assert sink.updates[-1]["row:7"].mark == 0.51
    assert sink.updates[-1]["row:7"].underlying_price == 84.12
    assert sink.updates[-1]["row:8"].mark == 2.46
    assert "fixture data" in sink.statuses[-1].message

    asyncio.run(service.refresh_once())
    assert sink.updates[-1]["row:7"].mark == 0.62
    assert sink.updates[-1]["row:7"].underlying_price == 84.90

    asyncio.run(service.refresh_once())
    assert sink.updates[-1]["row:7"].mark == 0.47


def test_fixture_mode_resolves_contracts_through_the_fixture_map() -> None:
    config = IbConfig(mode="fixture", fixture_path=str(FIXTURES / "demo.json"))
    adapter = FixtureAdapter(config, clock=lambda: WALL)
    sink = Sink([QuoteTarget("row:7", "AMD220715C00085000")])
    service, _, _ = make_service(adapter, sink, config=config)

    result = asyncio.run(service.refresh_once())

    assert result.resolved == 1
    update = sink.updates[-1]["row:7"]
    assert update.conid == 730679583
    assert update.multiplier == 100
    assert update.underlying_conid == 4391


def test_set_refresh_seconds_clamps() -> None:
    service, _, _ = make_service(FakeAdapter(), Sink([]))
    assert service.set_refresh_seconds(1) == 5
    assert service.set_refresh_seconds(999) == 300
    assert service.set_refresh_seconds("bad") == 10


def test_resolved_contract_wins_over_the_target_multiplier() -> None:
    """A ContractRef returned by the adapter supplies conid and multiplier."""
    ref = ContractRef(osi="AMD220715C00085000", conid=999, multiplier=10, underlying_conid=4391)
    target = QuoteTarget("row:7", "AMD220715C00085000", conid=None, multiplier=100)
    adapter = FakeAdapter(quotes={999: quote(999)}, refs={"AMD220715C00085000": ref})
    sink = Sink([target])
    service, _, _ = make_service(adapter, sink)

    asyncio.run(service.refresh_once())

    update = sink.updates[-1]["row:7"]
    assert update.conid == 999
    assert update.multiplier == 10
