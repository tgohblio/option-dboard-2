"""Confirmed-strategy live refresh: ~1 s cadence, no overlap, clean teardown.

The app's existing :class:`LiveDataService` already owns the single refresh loop,
the single-flight guard and the error/status plumbing.  These tests lock in the
new "focus" behaviour added for ``t_5ded3bc8``: after a strategy is confirmed,
only the confirmed legs are quoted, once per second, and leaving/stopping the
watch restores the normal whole-book cadence.
"""

from __future__ import annotations

import asyncio
import time
from pathlib import Path

import pytest

from otp_tracker.components.group_panel import build_group_panel
from otp_tracker.market.config import IbConfig
from otp_tracker.market.fixtures import FixtureAdapter
from otp_tracker.market.errors import IbGatewayUnreachable
from otp_tracker.market.port import QuoteTarget
from otp_tracker.market.service import LiveDataService
from otp_tracker.models import MarketState
from main import AppStateSink  # noqa: E402
from otp_tracker.views.strategy_view import build_status_banner, build_strategy_view
from tests.conftest import by_key, texts
from tests.test_live_service import FakeAdapter, Sink, WALL, quote


class CountingSink(AppStateSink):
    """AppStateSink that also records every update the loop delivers."""

    def __init__(self, state) -> None:
        super().__init__(state)
        self.updates: list[dict] = []

    def on_market_update(self, updates) -> None:
        self.updates.append(dict(updates))
        super().on_market_update(updates)


class VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


class FakeLiveService:
    """Records the focus/cleared calls without owning a refresh loop."""

    def __init__(self) -> None:
        self.focused: set[str] | None = None
        self.clears = 0

    def focus_legs(self, leg_ids) -> bool:
        self.focused = {str(leg_id) for leg_id in leg_ids}
        return True

    def clear_focus(self) -> bool:
        self.clears += 1
        self.focused = None
        return True


def _targets() -> list[QuoteTarget]:
    return [
        QuoteTarget("row:7", "AMD220715C00085000", conid=730679583),
        QuoteTarget("row:8", "AMD221021C00100000", conid=730679584),
        QuoteTarget("row:10", "JPM220916C00130000", conid=730679585),
    ]


def _quotes() -> dict[int, object]:
    return {
        730679583: quote(730679583),
        730679584: quote(730679584),
        730679585: quote(730679585),
    }


def make_virtual_service(sink: Sink, adapter: FakeAdapter) -> tuple[LiveDataService, VirtualClock, list[float]]:
    clock = VirtualClock()
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    service = LiveDataService(
        sink,
        adapter,
        IbConfig(mode="cpgw"),
        clock=clock,
        sleep=fake_sleep,
        wall_clock=lambda: WALL,
        random_source=lambda: 0.5,
    )
    return service, clock, delays


def make_real_service(sink: Sink, adapter: FakeAdapter) -> LiveDataService:
    return LiveDataService(
        sink,
        adapter,
        IbConfig(mode="cpgw"),
        clock=time.monotonic,
        sleep=asyncio.sleep,
        wall_clock=lambda: WALL,
        random_source=lambda: 0.5,
    )


def _run_until(service: LiveDataService, sink: Sink, predicate, timeout: float = 5.0) -> None:
    async def scenario() -> None:
        # ``run`` binds its stop event; ``stop()`` needs the same object.
        service._stop_event = asyncio.Event()
        task = asyncio.ensure_future(service.run())
        try:
            deadline = time.monotonic() + timeout
            while not predicate():
                if time.monotonic() > deadline:
                    raise AssertionError("timed out waiting for the refresh loop")
                await asyncio.sleep(0.005)
        finally:
            await service.stop()
            await task

    asyncio.run(scenario())


# --------------------------------------------------------------------- cadence


def test_focused_refresh_runs_every_second_and_only_targets_confirmation() -> None:
    adapter = FakeAdapter(quotes=_quotes())
    sink = Sink(_targets())
    service, _clock, delays = make_virtual_service(sink, adapter)

    assert service.focus_legs(["row:7", "row:8"]) is True
    assert service.is_focused is True
    assert service.focused_leg_ids == {"row:7", "row:8"}

    _run_until(
        service,
        sink,
        lambda: len(sink.updates) >= 3,
        timeout=5.0,
    )

    assert len(delays) >= 3
    assert all(abs(delay - 1.0) < 1e-9 for delay in delays)
    # Every tick quoted only the confirmed legs — not the whole book.
    assert all(set(updates) == {"row:7", "row:8"} for updates in sink.updates)
    assert all(len(updates) == 2 for updates in sink.updates)


def test_clear_focus_restores_whole_book_and_normal_cadence() -> None:
    adapter = FakeAdapter(quotes=_quotes())
    sink = Sink(_targets())
    service, _clock, _delays = make_virtual_service(sink, adapter)

    if not service.focus_legs(["row:7"]):
        pytest.fail("could not focus a single leg")

    asyncio.run(service.refresh_once())
    assert set(sink.updates[-1]) == {"row:7"}

    assert service.clear_focus() is True
    assert service.is_focused is False
    # Back to the configured whole-book cadence (default 10 s), not 1 s.
    assert service.refresh_seconds == 10
    assert service._next_delay() >= 5

    asyncio.run(service.refresh_once())
    assert set(sink.updates[-1]) == {"row:7", "row:8", "row:10"}


def test_invalid_focus_leaves_the_current_watch_intact() -> None:
    adapter = FakeAdapter(quotes=_quotes())
    sink = Sink(_targets())
    service, _clock, _delays = make_virtual_service(sink, adapter)

    assert service.focus_legs(["row:7"]) is True
    assert service.focus_legs(["row:999"]) is False
    assert service.focused_leg_ids == {"row:7"}
    assert service.clear_focus() is True
    assert service.clear_focus() is False  # already clear


def test_focus_rejects_disabled_market_data() -> None:
    from dataclasses import replace

    adapter = FakeAdapter(quotes=_quotes())
    sink = Sink(_targets())
    service, _clock, _delays = make_virtual_service(sink, adapter)
    service.config = replace(service.config, mode="off")

    assert service.focus_legs(["row:7"]) is False
    assert service.is_focused is False


# ------------------------------------------------------------------ resilience


def test_focused_loop_survives_failures_and_resumes() -> None:
    adapter = FakeAdapter(quotes=_quotes())
    adapter.snapshot_error = IbGatewayUnreachable("gateway down")
    sink = Sink(_targets())
    service, _clock, _delays = make_virtual_service(sink, adapter)
    assert service.focus_legs(["row:7", "row:8"]) is True

    async def scenario() -> None:
        service._stop_event = asyncio.Event()
        task = asyncio.ensure_future(service.run())
        try:
            # Three ticks of failures: the loop must keep running.
            deadline = time.monotonic() + 5.0
            while len(sink.statuses) < 3 and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            assert len(sink.updates) == 0
            assert any(status.state.name == "OFFLINE" for status in sink.statuses)

            # Recover through the same loop: re-focusing wakes it for a tick.
            adapter.snapshot_error = None
            service.focus_legs(["row:7", "row:8"])
            deadline = time.monotonic() + 5.0
            while len(sink.updates) < 1 and time.monotonic() < deadline:
                await asyncio.sleep(0.005)
            assert set(sink.updates[-1]) == {"row:7", "row:8"}
        finally:
            await service.stop()
            await task

    asyncio.run(scenario())


def test_focused_loop_never_overlaps_a_slow_response() -> None:
    adapter = FakeAdapter(quotes=_quotes())
    adapter.snapshot_delay = 0.3
    state = {"current": 0, "max": 0}
    original = adapter.snapshots

    def counting_snapshots(conids, fields):
        state["current"] += 1
        state["max"] = max(state["max"], state["current"])
        try:
            return original(conids, fields)
        finally:
            state["current"] -= 1

    adapter.snapshots = counting_snapshots  # type: ignore[method-assign]
    sink = Sink(_targets())
    service = make_real_service(sink, adapter)
    assert service.focus_legs(["row:7", "row:8"]) is True

    async def scenario() -> None:
        service._stop_event = asyncio.Event()
        task = asyncio.ensure_future(service.run())
        try:
            await asyncio.sleep(3.2)
        finally:
            await service.stop()
            await task

    asyncio.run(scenario())

    assert state["max"] == 1  # a tick never starts while another is in flight
    assert len(sink.updates) >= 2


# ------------------------------------------------------------------------ UI


def test_app_state_start_and_stop_live_refresh(state) -> None:
    current, _page = state
    fake = FakeLiveService()
    current.live_service = fake

    assert current.start_live_refresh(["row:7", "row:8"]) is True
    assert fake.focused == {"row:7", "row:8"}
    assert current.live_focus_ids == {"row:7", "row:8"}

    assert current.stop_live_refresh() is True
    assert fake.clears == 1
    assert fake.focused is None
    assert current.live_focus_ids == set()

    # Empty and no-service paths are silent no-ops.
    assert current.start_live_refresh([]) is False
    current.live_service = None
    assert current.start_live_refresh(["row:7"]) is False
    assert current.live_focus_ids == set()


def test_create_group_starts_live_refresh_on_all_legs(state) -> None:
    current, _page = state
    fake = FakeLiveService()
    current.live_service = fake
    root = build_group_panel(current)

    current.set_selection(["row:7", "row:8"])
    panel = current.group_panel
    panel.template_dropdown.value = "diagonal"
    panel._on_template_change()
    panel.name_field.value = "AMD Diagonal"
    panel._on_name_change()
    by_key(root, "group-create").on_click(None)

    assert fake.focused == {"row:7", "row:8"}
    assert current.live_focus_ids == {"row:7", "row:8"}
    assert "live refresh" in current.status.lower()


def test_new_confirmation_replaces_the_focused_legs(state) -> None:
    current, _page = state
    fake = FakeLiveService()
    current.live_service = fake
    root = build_group_panel(current)
    panel = current.group_panel

    current.set_selection(["row:7", "row:8"])
    panel.template_dropdown.value = "custom"
    panel._on_template_change()
    panel.name_field.value = "Custom AMD"
    panel._on_name_change()
    by_key(root, "group-create").on_click(None)
    assert fake.focused == {"row:7", "row:8"}

    # Edit the same group to a different single leg and save.
    group = current.groups[-1]
    current.set_selection(["row:10"])
    panel._begin_edit(group)
    current.set_selection(["row:10"])
    panel.name_field.value = "Custom JPM"
    panel._on_name_change()
    by_key(root, "group-create").on_click(None)

    assert fake.focused == {"row:10"}
    assert current.live_focus_ids == {"row:10"}


def test_stop_button_clears_the_live_focus(state) -> None:
    current, page = state
    fake = FakeLiveService()
    current.live_service = fake
    root = build_strategy_view(page)

    current.set_selection(["row:7", "row:8"])
    panel = current.group_panel
    panel.template_dropdown.value = "diagonal"
    panel._on_template_change()
    panel.name_field.value = "AMD Diagonal"
    panel._on_name_change()
    by_key(root, "group-create").on_click(None)
    assert current.live_focus_ids == {"row:7", "row:8"}

    by_key(root, "strategy-live-stop").on_click(None)

    assert current.live_focus_ids == set()
    assert fake.focused is None


def test_leaving_strategies_stops_the_live_refresh(app_session) -> None:
    current, _page, _root = app_session
    fake = FakeLiveService()
    current.live_service = fake

    assert current.start_live_refresh(["row:7", "row:8"]) is True
    current.navigate("/summary")

    assert current.live_focus_ids == set()
    assert fake.focused is None
    assert fake.clears == 1


def test_banner_shows_live_pill_and_stop_only_when_focused(state) -> None:
    current, _page = state

    class FakeState:
        market_status = None
        market_mode = ""
        live_focus_ids: set[str] = set()

        def projected_legs(self):
            return []

    plain = FakeState()
    plain_root = build_status_banner(plain)
    assert by_key(plain_root, "strategy-live-stop") is None
    assert not any("Live 1s" in text for text in texts(plain_root))

    focused = FakeState()
    focused.live_focus_ids = {"row:7"}
    focused_root = build_status_banner(focused, on_stop=lambda: None)
    stop = by_key(focused_root, "strategy-live-stop")
    assert stop is not None
    assert any("Live 1s" in text for text in texts(focused_root))


def test_apply_market_update_updates_only_fresh_rows(state) -> None:
    current, _page = state

    class RecordingTable:
        def __init__(self) -> None:
            self.calls: list[list[str]] = []

        def update_market(self, legs) -> int:
            self.calls.append([leg.leg_id for leg in legs])
            return len(legs)

    table = RecordingTable()
    current.contract_table = table

    current.apply_market_update(
        {"row:7": MarketState(conid=1, multiplier=100, state="LIVE")}
    )

    assert table.calls == [["row:7"]]


def test_confirmed_group_ticks_every_second_in_the_real_view(state) -> None:
    """End-to-end: real strategy view + real fixture adapter + the app state sink."""
    current, page = state
    root = build_strategy_view(page)
    assert current.contract_table is not None

    fixture = Path(__file__).parent / "fixtures" / "ib" / "demo.json"
    config = IbConfig(mode="fixture", fixture_path=str(fixture))
    adapter = FixtureAdapter(config, clock=lambda: WALL)
    clock = VirtualClock()
    delays: list[float] = []

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    service = LiveDataService(
        CountingSink(current),
        adapter,
        config,
        clock=clock,
        sleep=fake_sleep,
        wall_clock=lambda: WALL,
        random_source=lambda: 0.5,
    )
    current.live_service = service

    # Confirm a two-leg diagonal through the real group panel.
    current.set_selection(["row:7", "row:8"])
    panel = current.group_panel
    panel.template_dropdown.value = "diagonal"
    panel._on_template_change()
    panel.name_field.value = "AMD Diagonal"
    panel._on_name_change()
    by_key(root, "group-create").on_click(None)

    assert current.live_focus_ids == {"row:7", "row:8"}
    assert by_key(root, "strategy-live-stop") is not None

    sink = service.sink

    async def scenario() -> None:
        service._stop_event = asyncio.Event()
        task = asyncio.ensure_future(service.run())
        try:
            deadline = time.monotonic() + 5.0
            while len(sink.updates) < 3 and time.monotonic() < deadline:
                await asyncio.sleep(0.01)
            assert len(sink.updates) >= 3
            # Every focused tick quoted only the confirmed legs.
            assert all(set(updates) == {"row:7", "row:8"} for updates in sink.updates)
            assert set(service.focused_leg_ids) == {"row:7", "row:8"}
        finally:
            await service.stop()
            await task

    asyncio.run(scenario())

    assert len(sink.updates) >= 3
    assert sink.updates[-1]["row:7"].mark != sink.updates[0]["row:7"].mark
    assert len(delays) >= 2
    assert all(abs(delay - 1.0) < 1e-9 for delay in delays)