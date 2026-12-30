"""Independent acceptance verification for t_ac5cc071.

Covers the two landed changes from the outside, through the app's own public
wiring (not the implementation's private helpers):

Provider switching (Settings)
* default behaviour is unchanged when the setting is never touched (IB),
* switching to Yahoo persists the choice and option requests route to Yahoo,
* switching back routes to IB again and survives a "restart" (new service),
* the Settings control is reachable from the Positions toolbar and shows the
  active value, and a refused switch reverts without writing.

1-second auto-refresh after confirmation
* the loop really ticks at 1.0 s (virtual clock) and refreshes *every* leg,
* explicit stop / leaving the view ends the 1 s cadence and restores the book,
* a new confirmation retargets the loop (no stale second loop, no old legs),
* a rejected fetch neither stops the loop nor raises out of it,
* a slow response never overlaps the next tick,
* the Strategies banner exposes an explicit Stop control, and group creation
  starts the watch on every confirmed leg.

The auto-refresh tests drive the real ``LiveDataService`` with a virtual clock
and an injected sleep (deterministic fake time) — no wall-clock waiting, and
all loop-affine objects are created inside the event loop that runs them.
"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from datetime import date
from types import SimpleNamespace

import main as main_mod

import pytest

from otp_tracker.app import build_app
from otp_tracker.components.group_panel import build_group_panel
from otp_tracker.components.settings_dialog import SETTINGS_TITLE, build_settings_dialog
from otp_tracker.market.config import IbConfig
from otp_tracker.market.errors import IbGatewayUnreachable
from otp_tracker.market.port import QuoteTarget, RawQuote
from otp_tracker.market.service import LiveDataService
from otp_tracker.providers import load_provider_config
from otp_tracker.views.strategy_view import build_status_banner
from tests.conftest import by_key, click, joined_text
from tests.provider_fakes import FakeProvider, make_chain, make_chain_service
from tests.test_live_service import FakeAdapter, Sink, WALL, quote

EXPIRY = date(2022, 7, 15)
TARGETS = [
    QuoteTarget("row:7", "AMD220715C00085000", conid=730679583),
    QuoteTarget("row:8", "AMD221021C00100000", conid=730679584),
    QuoteTarget("row:10", "JPM220916C00130000", conid=730679585),
    QuoteTarget("row:12", "MSFT220715C00300000", conid=730679586),
]
CONIDS = [target.conid for target in TARGETS]


class FakeIb(FakeProvider):
    provider_id = "ib"
    display_name = "Interactive Brokers"
    description = "Live option chains through the Client Portal Gateway."


class FakeYahoo(FakeProvider):
    provider_id = "yahoo"
    display_name = "Yahoo Finance"
    description = "Delayed option chains from Yahoo Finance via yfinance."


def build_stack(tmp_path, *, active: str | None = "ib"):
    """Real ChainService over fake provider edges, persisting under tmp_path."""
    ib = FakeIb(
        expirations=(EXPIRY,),
        chains={
            ("TEST", EXPIRY): make_chain(source="ib"),
            ("AAPL", EXPIRY): make_chain(underlying="AAPL", source="ib"),
        },
    )
    yahoo = FakeYahoo(
        expirations=(EXPIRY,),
        chains={
            ("TEST", EXPIRY): make_chain(source="yahoo"),
            ("AAPL", EXPIRY): make_chain(underlying="AAPL", source="yahoo"),
        },
    )
    service = make_chain_service(
        ib, yahoo, active_id=active, persist=True, config_root=tmp_path
    )
    return service, {"ib": ib, "yahoo": yahoo}


def _config_path(root):
    return root / "data" / "options_provider.json"


def _select(group, provider_id: str) -> None:
    group.value = provider_id
    group.on_change(SimpleNamespace(control=group))


def _drain(page) -> None:
    """Run every coroutine StubPage parked (build_chain_view auto-loads)."""
    while page.pending:
        asyncio.run(page.pending.pop(0))


# --------------------------------------------------------------------------- #
# Provider switching: default + persistence + routing
# --------------------------------------------------------------------------- #
def test_default_provider_is_ib_when_the_setting_is_never_touched(tmp_path):
    service, fakes = build_stack(tmp_path, active=None)
    assert service.active_id == "ib"

    chain = asyncio.run(service.get_chain("TEST", EXPIRY))

    assert chain.source == "ib"
    assert ("chain", "TEST", EXPIRY) in fakes["ib"].calls
    assert fakes["yahoo"].calls == []


def test_switching_to_yahoo_persists_and_new_session_restores_it(tmp_path):
    service, fakes = build_stack(tmp_path, active="ib")
    dialog = build_settings_dialog(SimpleNamespace(update=lambda: None), service)
    _select(by_key(dialog, "settings-provider-group"), "yahoo")

    assert service.active_id == "yahoo"
    payload = json.loads(_config_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["active_provider"] == "yahoo"

    # "Restart": a brand-new ChainService with no explicit id reloads the file.
    reloaded = make_chain_service(
        fakes["ib"],
        fakes["yahoo"],
        active_id=None,
        persist=True,
        config_root=tmp_path,
        config=load_provider_config(root=tmp_path),
    )
    assert reloaded.active_id == "yahoo"
    assert asyncio.run(reloaded.get_chain("TEST", EXPIRY)).source == "yahoo"


def test_switching_back_to_ib_routes_through_ib_and_persists(tmp_path):
    service, fakes = build_stack(tmp_path, active="yahoo")
    dialog = build_settings_dialog(SimpleNamespace(update=lambda: None), service)
    _select(by_key(dialog, "settings-provider-group"), "ib")

    assert service.active_id == "ib"
    assert json.loads(_config_path(tmp_path).read_text(encoding="utf-8"))[
        "active_provider"
    ] == "ib"
    assert asyncio.run(service.get_chain("TEST", EXPIRY)).source == "ib"
    assert not any(
        call[0] == "chain" and call[1] == "TEST" for call in fakes["yahoo"].calls
    )


def test_settings_dialog_control_shows_active_value_and_opens_from_toolbar(
    state, tmp_path
):
    current, page = state
    service, _ = build_stack(tmp_path, active="yahoo")
    current.chain_service = service  # what main() attaches at startup

    from otp_tracker.views.positions_view import build_positions_view

    root = build_positions_view(page)
    click(root, "settings")

    dialog = page.dialogs[-1]
    assert SETTINGS_TITLE in joined_text(dialog)
    group = by_key(dialog, "settings-provider-group")
    assert group is not None and group.value == "yahoo"
    assert by_key(dialog, "settings-provider-ib").disabled is False
    assert by_key(dialog, "settings-provider-yahoo").disabled is False
    assert "Active: Yahoo Finance" in by_key(
        dialog, "settings-provider-status"
    ).value


def test_settings_switch_propagates_to_the_chain_view_on_next_open(state, tmp_path):
    current, page = state
    service, fakes = build_stack(tmp_path, active="ib")
    current.chain_service = service  # what main() attaches at startup

    root = build_app(page)
    click(root, "settings")
    dialog = page.dialogs[-1]
    _select(by_key(dialog, "settings-provider-group"), "yahoo")
    assert service.active_id == "yahoo"

    # Leaving Positions and returning to /chain rebuilds the screen against the
    # service's active provider — the persisted choice governs the new load.
    current.navigate("/chain")
    _drain(page)

    screen = current.chain_screen
    assert screen is not None
    assert screen.state.chain is not None
    assert screen.state.chain.source == "yahoo"
    assert ("chain", "AAPL", EXPIRY) in fakes["yahoo"].calls
    assert not any(
        call[0] == "chain" and call[1] == "AAPL" for call in fakes["ib"].calls
    )


def test_default_chain_view_uses_ib_when_nothing_was_selected(state, tmp_path):
    current, page = state
    service, fakes = build_stack(tmp_path, active=None)
    assert service.active_id == "ib"
    current.chain_service = service

    root = build_app(page)
    current.navigate("/chain")
    _drain(page)

    screen = current.chain_screen
    assert screen is not None
    assert screen.state.chain is not None
    assert screen.state.chain.source == "ib"  # default unchanged
    assert ("chain", "AAPL", EXPIRY) in fakes["ib"].calls
    assert fakes["yahoo"].calls == []


def test_refused_switch_reverts_without_writing_or_crashing(tmp_path, monkeypatch):
    service, _ = build_stack(tmp_path, active="ib")

    def boom(_provider_id: str):
        from otp_tracker.providers import OptionsProviderError
        from otp_tracker.providers.errors import CODE_UNAVAILABLE

        raise OptionsProviderError("refused", code=CODE_UNAVAILABLE)

    monkeypatch.setattr(service, "set_active_provider", boom)
    dialog = build_settings_dialog(SimpleNamespace(update=lambda: None), service)
    _select(by_key(dialog, "settings-provider-group"), "yahoo")

    assert service.active_id == "ib"
    assert by_key(dialog, "settings-provider-group").value == "ib"
    assert "Could not switch" in by_key(
        dialog, "settings-provider-status"
    ).value
    assert not _config_path(tmp_path).exists()


# --------------------------------------------------------------------------- #
# Auto-refresh harness — every loop-affine object lives inside one event loop
# --------------------------------------------------------------------------- #
class VirtualClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start

    def __call__(self) -> float:
        return self.now


def varying_adapter() -> FakeAdapter:
    """Quotes whose last price advances on every snapshot (proves ticks)."""
    adapter = FakeAdapter(quotes={conid: quote(conid) for conid in CONIDS})
    state = {"n": 0}

    def snapshots(conids, fields):
        state["n"] += 1
        tick = state["n"]
        patched = {}
        for conid in conids:
            base = adapter.quotes[int(conid)]
            fields_copy = dict(base.fields)
            fields_copy["31"] = str(100 + tick)  # last price moves every tick
            patched[int(conid)] = RawQuote(int(conid), fields_copy)
        return patched

    adapter.snapshots = snapshots  # type: ignore[method-assign]
    return adapter


def make_service_in_loop(sink, adapter, delays: list[float], *, real: bool = False):
    clock = VirtualClock()

    if real:

        async def real_sleep(seconds: float) -> None:
            delays.append(seconds)
            await asyncio.sleep(seconds)

        return LiveDataService(
            sink,
            adapter,
            IbConfig(mode="cpgw"),
            clock=time.monotonic,
            sleep=real_sleep,
            wall_clock=lambda: WALL,
            random_source=lambda: 0.5,
        )

    async def fake_sleep(seconds: float) -> None:
        delays.append(seconds)
        clock.now += seconds
        await asyncio.sleep(0)

    return LiveDataService(
        sink,
        adapter,
        IbConfig(mode="cpgw"),
        clock=clock,
        sleep=fake_sleep,
        wall_clock=lambda: WALL,
        random_source=lambda: 0.5,
    )


async def _wait_until(predicate, timeout: float = 5.0) -> None:
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() > deadline:
            raise AssertionError("timed out waiting for the refresh loop")
        await asyncio.sleep(0.005)


async def _scenario(adapter, sink, delays, body, *, before=None, real: bool = False) -> None:
    service = make_service_in_loop(sink, adapter, delays, real=real)
    if before is not None:
        before(service)
    task = asyncio.ensure_future(service.run())
    # Mirror LiveDataService.start(): the loop owns its handle so stop() can
    # cancel/await it rather than leaving it running detached.
    service._task = task
    try:
        await body(service)
    finally:
        # stop() owns the task handle and awaits its cancellation (as start()
        # would have); awaiting it a second time re-raises CancelledError.
        await service.stop()


def test_one_second_loop_refreshes_every_confirmed_leg() -> None:
    adapter = varying_adapter()
    sink = Sink(TARGETS)
    delays: list[float] = []

    async def body(service) -> None:
        await _wait_until(lambda: len(sink.updates) >= 3)
        assert all(abs(d - 1.0) < 1e-9 for d in delays)
        # Every tick carries ALL three confirmed legs (and not the unselected row:12).
        for updates in sink.updates:
            assert set(updates) == {"row:7", "row:8", "row:10"}
            assert len(updates) == 3
        # Values really moved between ticks (not a no-op re-render).
        assert sink.updates[0]["row:7"].last != sink.updates[-1]["row:7"].last

    asyncio.run(_scenario(adapter, sink, delays, body, before=lambda s: s.focus_legs(
        ["row:7", "row:8", "row:10"]
    )))


def test_stop_and_leaving_view_end_the_one_second_cadence() -> None:
    adapter = varying_adapter()
    sink = Sink(TARGETS)
    delays: list[float] = []

    async def body(service) -> None:
        await _wait_until(lambda: len(sink.updates) >= 2)
        focused_updates = len(sink.updates)
        assert service.clear_focus() is True
        # The loop wakes immediately, ticks the whole book, then falls back to
        # the normal ~10 s cadence (jittered 9–11 s) — never another 1 s tick.
        await _wait_until(lambda: len(sink.updates) > focused_updates and delays[-1] > 5.0)
        assert delays[-1] > 5.0
        assert set(sink.updates[-1]) == {"row:7", "row:8", "row:10", "row:12"}

    asyncio.run(_scenario(adapter, sink, delays, body, before=lambda s: s.focus_legs(
        ["row:7", "row:8"]
    )))


def test_new_confirmation_retargets_the_loop_without_leaving_old_legs() -> None:
    adapter = varying_adapter()
    sink = Sink(TARGETS)
    delays: list[float] = []

    async def body(service) -> None:
        await _wait_until(lambda: len(sink.updates) >= 2)
        before = len(sink.updates)
        # "New confirmation" for a single different leg.
        assert service.focus_legs(["row:10"]) is True
        assert service.focused_leg_ids == frozenset({"row:10"})
        await _wait_until(lambda: len(sink.updates) >= before + 2)
        post = sink.updates[before:]
        # An in-flight tick that started before the retarget may still land; the
        # first tick that carries the new leg marks the end of the old watch.
        first_new = next(
            (i for i, updates in enumerate(post) if set(updates) == {"row:10"}),
            None,
        )
        assert first_new is not None, "the retargeted leg was never quoted"
        assert all(
            set(updates) == {"row:10"} for updates in post[first_new:]
        )
        # Still a single 1 s cadence, no duplicate loop interleaving.
        assert all(abs(d - 1.0) < 1e-9 for d in delays[-3:])

    asyncio.run(_scenario(adapter, sink, delays, body, before=lambda s: s.focus_legs(
        ["row:7", "row:8"]
    )))


def test_rejected_fetch_does_not_stop_the_loop_or_raise() -> None:
    adapter = FakeAdapter(quotes={conid: quote(conid) for conid in CONIDS})
    adapter.snapshot_error = IbGatewayUnreachable("gateway down")
    sink = Sink(TARGETS)
    delays: list[float] = []

    async def body(service) -> None:
        await _wait_until(lambda: len(sink.statuses) >= 3)
        assert len(sink.updates) == 0
        assert any(status.state.name == "OFFLINE" for status in sink.statuses)
        # The loop is still alive and still on the 1 s cadence after failures.
        assert len(delays) >= 3
        assert all(abs(d - 1.0) < 1e-9 for d in delays[:3])
        # Recover through the same loop: it resumes without a restart.
        adapter.snapshot_error = None
        await _wait_until(lambda: len(sink.updates) >= 1)
        assert set(sink.updates[-1]) == {"row:7", "row:8"}

    asyncio.run(_scenario(adapter, sink, delays, body, before=lambda s: s.focus_legs(
        ["row:7", "row:8"]
    )))


def test_slow_response_never_overlaps_the_next_tick() -> None:
    adapter = FakeAdapter(quotes={conid: quote(conid) for conid in CONIDS})
    adapter.snapshot_delay = 0.35
    state = {"current": 0, "max": 0}
    original = adapter.snapshots

    def counting(conids, fields):
        state["current"] += 1
        state["max"] = max(state["max"], state["current"])
        try:
            return original(conids, fields)
        finally:
            state["current"] -= 1

    adapter.snapshots = counting  # type: ignore[method-assign]
    sink = Sink(TARGETS)
    delays: list[float] = []

    async def body(service) -> None:
        await asyncio.sleep(3.2)

    asyncio.run(
        _scenario(adapter, sink, delays, body, real=True, before=lambda s: s.focus_legs(
            ["row:7", "row:8"]
        ))
    )

    assert state["max"] == 1, "a tick started while the previous snapshot was in flight"
    assert len(sink.updates) >= 2


# --------------------------------------------------------------------------- #
# UI wiring: banner stop control and group confirmation
# --------------------------------------------------------------------------- #
def test_banner_exposes_stop_and_click_it_clears_focus(state) -> None:
    current, _page = state
    stopped: list[bool] = []

    class FakeLiveService:
        def focus_legs(self, leg_ids):  # noqa: ANN001, D102
            return True

        def clear_focus(self):  # noqa: ANN001, D102
            stopped.append(True)
            return True

    current.live_service = FakeLiveService()
    assert current.start_live_refresh(["row:7", "row:8"]) is True

    root = build_status_banner(current, on_stop=lambda _e=None: current.stop_live_refresh())
    stop = by_key(root, "strategy-live-stop")
    assert stop is not None, "focused banner must expose the explicit Stop control"
    assert "Live 1s" in joined_text(root)

    click(root, "strategy-live-stop")
    assert stopped == [True]
    assert current.live_focus_ids == set()


def test_group_confirmation_starts_the_loop_on_every_selected_leg(state) -> None:
    current, _page = state
    calls: list[set[str]] = []

    class FakeLiveService:
        def focus_legs(self, leg_ids):  # noqa: ANN001, D102
            calls.append({str(leg_id) for leg_id in leg_ids})
            return True

        def clear_focus(self):  # noqa: ANN001, D102
            return True

    current.live_service = FakeLiveService()
    root = build_group_panel(current)
    current.set_selection(["row:7", "row:8"])
    panel = current.group_panel
    panel.template_dropdown.value = "diagonal"
    panel._on_template_change()
    panel.name_field.value = "Verified Group"
    panel._on_name_change()
    click(root, "group-create")

    assert calls == [{"row:7", "row:8"}]
    assert current.live_focus_ids == {"row:7", "row:8"}


def test_leaving_strategies_clears_the_focus(app_session) -> None:
    current, _page, _root = app_session
    cleared: list[bool] = []

    class FakeLiveService:
        def focus_legs(self, leg_ids):  # noqa: ANN001, D102
            return True

        def clear_focus(self):  # noqa: ANN001, D102
            cleared.append(True)
            return True

    current.live_service = FakeLiveService()
    assert current.start_live_refresh(["row:7"]) is True
    current.navigate("/summary")
    assert cleared == [True]
    assert current.live_focus_ids == set()


# --------------------------------------------------------------------------- #
# End-to-end: confirm a group in the real UI, watch the real table tick ~1/s
# --------------------------------------------------------------------------- #
def test_confirmed_group_ticks_the_real_ui_about_every_second(app_session) -> None:
    current, _page, root = app_session
    current.navigate("/strategies")

    # Production wiring: the app's own sink bridges the service into AppState,
    # so a tick really updates the contract table and the status strip.
    sink = main_mod.AppStateSink(current)
    targets = [target for target in sink.quote_targets() if target.conid]
    adapter = FakeAdapter(quotes={target.conid: quote(target.conid) for target in targets})
    counter = {"n": 0}

    def snapshots(conids, fields):
        counter["n"] += 1
        patched = {}
        for conid in conids:
            base = adapter.quotes[int(conid)]
            fields_copy = dict(base.fields)
            fields_copy["31"] = str(100 + counter["n"])  # last price moves
            patched[int(conid)] = RawQuote(int(conid), fields_copy)
        return patched

    adapter.snapshots = snapshots  # type: ignore[method-assign]
    service = LiveDataService(
        sink,
        adapter,
        IbConfig(mode="cpgw"),
        clock=time.monotonic,
        sleep=asyncio.sleep,
        wall_clock=lambda: WALL,
        random_source=lambda: 0.5,
    )
    current.live_service = service
    current.market_service = service

    loop = asyncio.new_event_loop()
    box: dict[str, asyncio.Event] = {}

    async def runner() -> None:
        service._stop_event = asyncio.Event()
        service._task = asyncio.ensure_future(service.run())
        box["stop"] = asyncio.Event()
        await box["stop"].wait()

    def run_loop() -> None:
        asyncio.set_event_loop(loop)
        loop.run_until_complete(runner())

    thread = threading.Thread(target=run_loop, daemon=True)
    thread.start()

    calls: list[tuple[float, list[str]]] = []
    table = current.contract_table
    original_update = table.update_market

    def counting_update(legs):  # noqa: ANN001, D102
        calls.append((time.monotonic(), [leg.leg_id for leg in legs]))
        return original_update(legs)

    table.update_market = counting_update  # type: ignore[method-assign]
    try:
        # Confirm a two-leg group through the real UI action.
        current.set_selection(["row:7", "row:8"])
        panel = current.group_panel
        panel.template_dropdown.value = "diagonal"
        panel._on_template_change()
        panel.name_field.value = "Live Verified"
        panel._on_name_change()
        click(root, "group-create")

        assert current.live_focus_ids == {"row:7", "row:8"}
        stop_button = by_key(root, "strategy-live-stop")
        assert stop_button is not None, "focused banner must offer Stop"
        assert "Live 1s" in joined_text(root)

        # Wait for three focused ticks; they should be ~1s apart, not batched.
        deadline = time.monotonic() + 6.0
        focused: list[tuple[float, list[str]]] = []
        while time.monotonic() < deadline and len(focused) < 3:
            focused = [
                (stamp, ids)
                for stamp, ids in calls
                if set(ids) == {"row:7", "row:8"}
            ]
            if len(focused) < 3:
                time.sleep(0.05)
        assert len(focused) >= 3, f"expected ~1s ticks, saw {calls[-5:]}"

        gaps = [
            focused[i + 1][0] - focused[i][0] for i in range(len(focused) - 1)
        ]
        assert all(0.6 <= gap <= 1.8 for gap in gaps), f"cadence gaps: {gaps}"
        assert all(set(ids) == {"row:7", "row:8"} for _stamp, ids in focused)

        # Explicit Stop from the banner ends the fast cadence and resumes the book.
        before_stop = len(calls)
        click(root, "strategy-live-stop")
        assert current.live_focus_ids == set()
        deadline = time.monotonic() + 4.0
        while time.monotonic() < deadline and not any(
            "row:12" in ids for _stamp, ids in calls[before_stop:]
        ):
            time.sleep(0.05)
        assert any(
            "row:12" in ids for _stamp, ids in calls[before_stop:]
        ), "after Stop the loop should resume quoting the whole book"
        assert not any(
            set(ids) == {"row:7", "row:8"} for _stamp, ids in calls[before_stop:]
        ), "a focused-only tick leaked after Stop"
    finally:
        async def shutdown() -> None:
            await service.stop()
            box["stop"].set()

        asyncio.run_coroutine_threadsafe(shutdown(), loop).result(timeout=5)
        thread.join(timeout=5)
        loop.close()