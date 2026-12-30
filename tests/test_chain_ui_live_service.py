"""UI wiring against the **real** service and registry (§12, §14.3, §11).

The UI track tested ``ChainScreen``/``provider_selector`` against a local
``StubProviderService`` (the §13.3 widget double) — correct for widget speed,
but it could not prove the live integration points:

* the dropdown is populated from the **real** ``build_default_registry``
  enumeration (including the frozen "(unavailable)" treatment),
* selecting Yahoo persists the selection (real ``ChainService``, real
  ``save_active_provider`` under a tmp root) and the re-fetch really travels
  through the selected provider to rendered cells,
* **real** ``OptionsProviderError`` objects (produced by the real provider
  stack, not shim classes) render the frozen ``USER_MESSAGES`` copy — the raw
  ``detail`` never reaches the screen,
* the §14.3 dynamic hook works: attaching ``state.chain_service`` (as main()
  now does) makes ``build_chain_view`` bind it and auto-load,
* and the capstone runs the real ``main()`` with ``bootstrap`` stubbed and the
  yfinance edge patched **at the instance level**: the app's own wiring, the
  app's own ``ChainService`` and the app's own screen produce a normalized
  Yahoo chain with the real ``YFinanceClient`` never importing yfinance.

Everything is offline: fake IB transport / NullAdapter, scripted
:class:`FakeYahooClient`, injected clocks, and :mod:`tests.offline_guard`
turns any accidental Internet socket into a loud test failure.  Tests never
write into the repo's ``data/`` directory (persisted selections are rooted
under ``tmp_path``; a module guard asserts the directory stays untouched).
"""

from __future__ import annotations

import asyncio
import json
from pathlib import Path
from time import monotonic
from types import SimpleNamespace

import flet as ft
import pytest

import main as main_mod
from otp_tracker import app_state as app_state_mod
from otp_tracker.market.config import IbConfig
from otp_tracker.market.fixtures import NullAdapter
from otp_tracker.providers import (
    CODE_INVALID_TICKER,
    CODE_RATE_LIMITED,
    CODE_UNAVAILABLE,
    CODE_UNKNOWN_TICKER,
    USER_MESSAGES,
    ChainService,
    OptionsProviderError,
    ProviderConfig,
    YahooFinanceProvider,
    build_default_registry,
)
from otp_tracker.providers.ib_provider import IbOptionsProvider
from otp_tracker.providers.yahoo_provider import YFinanceClient
from otp_tracker.views.chain_view import ChainScreen, build_chain_view
from tests import offline_guard
from tests.conftest import by_key, click, joined_text
from tests.test_ib_provider import make_adapter, make_transport
from tests.test_yahoo_provider import EXPIRY_ISO, FakeClock, FakeYahooClient, payload_from

ROOT = Path(__file__).resolve().parents[1]
DATA_DIR = ROOT / "data"


@pytest.fixture(autouse=True)
def _block_network(monkeypatch):
    offline_guard.install(monkeypatch)


@pytest.fixture(autouse=True)
def _repo_data_untouched():
    """Selection persistence must never leak into the repository's data/."""
    before = sorted(p.name for p in DATA_DIR.iterdir()) if DATA_DIR.is_dir() else []
    yield
    after = sorted(p.name for p in DATA_DIR.iterdir()) if DATA_DIR.is_dir() else []
    assert after == before, f"repo data/ changed during a UI test: {set(after) ^ set(before)}"


# --------------------------------------------------------------------------- #
# Harness: real registry + real ChainService; only the wire edges are fake.
# --------------------------------------------------------------------------- #
def build_stack(
    *,
    ib_available: bool,
    clock=monotonic,
    persist: bool = False,
    config_root=None,
    provider_config_overrides=None,
):
    overrides = {"yahoo_min_interval_seconds": 0.0}  # pacing off unless measured
    overrides.update(provider_config_overrides or {})
    provider_config = ProviderConfig(**overrides)

    if ib_available:
        transport = make_transport()
        ib_adapter = make_adapter(transport)  # IbRestAdapter, mode cpgw, source "ib"
    else:
        transport = None
        ib_adapter = NullAdapter(IbConfig(mode="off", enabled=False))

    yahoo_client = FakeYahooClient(
        expirations=(EXPIRY_ISO,),
        chains={EXPIRY_ISO: payload_from("chain_intraday.json")},
    )
    registry = build_default_registry(
        ib_config=IbConfig(mode="cpgw" if ib_available else "off", enabled=ib_available),
        ib_adapter=ib_adapter,
        provider_config=provider_config,
        yahoo_client=yahoo_client,
        clock=clock,
    )
    service = ChainService(
        registry, active_id=None, config=provider_config, persist=persist, config_root=config_root
    )
    return SimpleNamespace(
        registry=registry,
        service=service,
        transport=transport,
        ib_adapter=ib_adapter,
        yahoo=yahoo_client,
        provider_config=provider_config,
    )


def make_screen(stub_page, stack, app_state=None):
    screen = ChainScreen(
        stub_page, app_state if app_state is not None else SimpleNamespace(), stack.service
    )
    return screen, screen.build()


def drain(page) -> None:
    """Run every coroutine StubPage parked, in order."""
    while page.pending:
        coro = page.pending.pop(0)
        asyncio.run(coro)


# --------------------------------------------------------------------------- #
# Dropdown populated from the registry (§12.4)
# --------------------------------------------------------------------------- #
def test_provider_dropdown_is_populated_from_the_registry(stub_page) -> None:
    stack = build_stack(ib_available=True)
    screen, root = make_screen(stub_page, stack)

    selector = by_key(root, "chain-provider-select")
    assert selector is screen.provider_select
    assert selector.label == "Data source"

    infos = stack.service.list_providers()  # the real registry enumeration
    assert [option.key for option in selector.options] == ["ib", "yahoo"]  # frozen order
    assert [option.text for option in selector.options] == [info.display_name for info in infos]
    assert [option.text for option in selector.options] == [
        "Interactive Brokers",
        "Yahoo Finance",
    ]
    assert [option.disabled for option in selector.options] == [False, False]
    assert [option.tooltip for option in selector.options] == [info.description for info in infos]
    assert selector.value == stack.service.active_id == "ib"  # selection never auto-substitutes


def test_unavailable_provider_is_listed_disabled_with_reason(stub_page) -> None:
    # NullAdapter(IB_MODE=off) => the real IbOptionsProvider reports unavailable.
    stack = build_stack(ib_available=False)
    screen, root = make_screen(stub_page, stack)

    selector = by_key(root, "chain-provider-select")
    ib_option, yahoo_option = selector.options
    assert (ib_option.key, ib_option.text) == ("ib", "Interactive Brokers (unavailable)")
    assert ib_option.disabled is True
    assert ib_option.tooltip == IbOptionsProvider.REASON_OFF
    assert (yahoo_option.key, yahoo_option.text) == ("yahoo", "Yahoo Finance")
    assert yahoo_option.disabled is False

    # The unavailable-but-active provider stays selected (§12.4): loading it
    # surfaces the failure instead of silently swapping providers.
    assert selector.value == "ib"
    click(root, "chain-load-button")
    drain(stub_page)

    error_slot = by_key(root, "chain-error-slot")
    assert error_slot.visible is True
    assert by_key(root, "chain-error").value == USER_MESSAGES[CODE_UNAVAILABLE]
    assert by_key(root, "chain-notice").value == "No chain to display."
    # Unavailable severity palette (§12.5): info icon on the blue-grey tone.
    assert by_key(root, "chain-error-slot").content.controls[0].name == ft.Icons.INFO_OUTLINE
    # Controls recover after the failure; the screen is interactive again.
    assert selector.disabled is False
    assert by_key(root, "chain-loading").visible is False


# --------------------------------------------------------------------------- #
# Selecting Yahoo: persist (real) + re-fetch (real) + render (real model)
# --------------------------------------------------------------------------- #
def test_selecting_yahoo_persists_then_refetches_through_it(stub_page, tmp_path) -> None:
    stack = build_stack(ib_available=True, persist=True, config_root=tmp_path)
    screen, root = make_screen(stub_page, stack)

    selector = by_key(root, "chain-provider-select")
    selector.value = "yahoo"
    selector.on_select(None)  # the framework fires on_select after setting value

    # Real ChainService state flipped, and the choice really hit disk (tmp root).
    assert stack.service.active_id == "yahoo"
    persisted = tmp_path / "data" / "options_provider.json"
    assert json.loads(persisted.read_text(encoding="utf-8"))["active_provider"] == "yahoo"
    assert persisted.stat().st_mode & 0o777 == 0o600  # private file (§10.2)

    # Exactly one load was scheduled; the old provider's chain never lingers.
    assert len(stub_page.pending) == 1
    assert screen.state.chain is None
    drain(stub_page)

    # The re-fetch traveled through yahoo: IB saw zero traffic, Yahoo saw all.
    assert stack.transport.calls == []
    assert ("expirations", "AAPL") in stack.yahoo.calls
    assert ("chain", "AAPL", EXPIRY_ISO) in stack.yahoo.calls

    chain = screen.state.chain
    assert chain is not None and chain.source == "yahoo"
    assert [record.strike for record in chain.calls] == [200.0, 205.0]
    assert [record.strike for record in chain.puts] == [200.0]

    expiry_select = by_key(root, "chain-expiry-select")
    assert [option.key for option in expiry_select.options] == [EXPIRY_ISO]
    assert expiry_select.value == EXPIRY_ISO
    assert expiry_select.disabled is False

    calls_table = by_key(root, "calls-table")
    puts_table = by_key(root, "puts-table")
    assert len(calls_table.rows) == 2 and len(puts_table.rows) == 1
    rendered = joined_text(by_key(root, "chain-panels-holder").content)
    assert "200.00" in rendered and "205.00" in rendered

    source_line = by_key(root, "chain-source-line")
    assert source_line.visible is True
    assert source_line.value.startswith("Yahoo Finance · ")
    assert "AAPL @ 201.00" in source_line.value
    assert EXPIRY_ISO in source_line.value


# --------------------------------------------------------------------------- #
# Errors render friendly copy — raw details never reach the screen (§6.2 r.5)
# --------------------------------------------------------------------------- #
def test_real_provider_error_renders_user_message_not_detail(stub_page) -> None:
    stack = build_stack(ib_available=True)
    screen, root = make_screen(stub_page, stack)
    raw = OptionsProviderError(
        "upstream lookup exploded",
        code=CODE_UNKNOWN_TICKER,
        provider_id="yahoo",
        detail="HTTP Error 404: Not Found — ZZZZNOPE99",
    )
    stack.yahoo.errors[("expirations", "BADTICK")] = raw

    screen.ticker_field.value = "BADTICK"
    selector = by_key(root, "chain-provider-select")
    selector.value = "yahoo"
    selector.on_select(None)  # switch + scheduled load_current for BADTICK
    drain(stub_page)  # raises here if any exception ever escaped the screen

    # The identical error object survived provider -> service -> screen.
    assert screen.state.error is raw
    assert screen.state.error.code == CODE_UNKNOWN_TICKER

    error_text = by_key(root, "chain-error")
    assert error_text.value == USER_MESSAGES[CODE_UNKNOWN_TICKER]
    assert by_key(root, "chain-error-slot").visible is True
    rendered = joined_text(root)
    assert "ZZZZNOPE99" not in rendered  # detail is logs-only
    assert "404" not in rendered
    assert "exploded" not in rendered
    # Error severity palette: ERROR_OUTLINE on the red tone.
    assert by_key(root, "chain-error-slot").content.controls[0].name == ft.Icons.ERROR_OUTLINE
    # The screen recovered: no spinner, controls live, notice explains the gap.
    assert by_key(root, "chain-loading").visible is False
    assert by_key(root, "chain-provider-select").disabled is False
    assert by_key(root, "chain-notice").value == "No chain to display."


def test_invalid_ticker_is_gated_locally_before_any_wire_call(stub_page) -> None:
    stack = build_stack(ib_available=True)
    screen, root = make_screen(stub_page, stack)

    screen.ticker_field.value = "not a ticker!"
    click(root, "chain-load-button")
    drain(stub_page)

    assert screen.state.error is not None
    assert screen.state.error.code == CODE_INVALID_TICKER
    assert by_key(root, "chain-error").value == USER_MESSAGES[CODE_INVALID_TICKER]
    assert stack.yahoo.calls == []  # zero Yahoo round-trips
    assert stack.transport.calls == []  # zero IB round-trips
    assert screen.state.ticker == "AAPL"  # the field was rejected, state untouched
    assert screen.state.request_seq == 1  # the attempt still counted as a request


# --------------------------------------------------------------------------- #
# Stale fallback through the real provider cache + real clock injection
# --------------------------------------------------------------------------- #
def test_stale_rate_limit_renders_cached_chain_dimmed_with_note(stub_page) -> None:
    clock = FakeClock(1000.0)
    stack = build_stack(
        ib_available=False,
        clock=clock,
        provider_config_overrides={
            "yahoo_chain_ttl_seconds": 5.0,
            "yahoo_expirations_ttl_seconds": 5.0,
        },
    )
    screen, root = make_screen(stub_page, stack)
    selector = by_key(root, "chain-provider-select")
    selector.value = "yahoo"
    selector.on_select(None)
    drain(stub_page)

    good = screen.state.chain
    assert good is not None and good.source == "yahoo"
    chain_calls_after_good = len([c for c in stack.yahoo.calls if c[0] == "chain"])

    # The source starts rate-limiting; caches age past their 5 s TTL but stay retained.
    stack.yahoo.errors[("chain", "AAPL", EXPIRY_ISO)] = OptionsProviderError(
        "Too Many Requests.", code=CODE_RATE_LIMITED, provider_id="yahoo"
    )
    clock.advance(6.0)

    click(root, "chain-refresh-button")  # full reload
    drain(stub_page)

    error = screen.state.error
    assert error is not None and error.code == CODE_RATE_LIMITED
    assert error.stale is not None  # §9.4: the retained cache rode along
    assert "STALE" in error.stale.flags

    # Banner: frozen rate-limit copy + the stale note suffix (§12.5).
    assert by_key(root, "chain-error").value == (
        USER_MESSAGES[CODE_RATE_LIMITED] + " Showing the last cached chain."
    )
    # The last-known-good chain still fills the panels — dimmed, never blanked.
    holder = by_key(root, "chain-panels-holder")
    assert holder.visible is True
    assert holder.opacity == 0.5
    assert "200.00" in joined_text(holder.content)
    assert "· STALE" in by_key(root, "chain-source-line").value

    # Impatient re-clicks fail fast off the block countdown — and the countdown
    # keeps ticking down (the block is never extended by re-clicks, §9.6).
    frozen_calls = len([c for c in stack.yahoo.calls if c[0] == "chain"])
    clock.advance(1.0)
    click(root, "chain-refresh-button")
    drain(stub_page)
    assert len([c for c in stack.yahoo.calls if c[0] == "chain"]) == frozen_calls
    retry_error = screen.state.error
    assert retry_error.code == CODE_RATE_LIMITED
    assert retry_error.retry_after == pytest.approx(29.0)  # 30 s block, 1 s elapsed

    clock.advance(1.0)
    click(root, "chain-refresh-button")
    drain(stub_page)
    assert screen.state.error.retry_after == pytest.approx(28.0)  # still counting down
    assert len([c for c in stack.yahoo.calls if c[0] == "chain"]) == frozen_calls  # zero wire


# --------------------------------------------------------------------------- #
# §14.3 integration point: main()-style attachment drives the screen
# --------------------------------------------------------------------------- #
def test_mount_binds_the_attached_real_service(stub_page, state) -> None:
    app_state, page = state
    stack = build_stack(
        ib_available=True, provider_config_overrides={"active_provider": "yahoo"}
    )
    app_state.chain_service = stack.service  # exactly what main._build_service does

    root = build_chain_view(page)
    screen = app_state.chain_screen
    assert screen is not None
    assert screen.service is stack.service  # the dynamic hook bound the real object
    assert len(page.pending) == 1  # auto-load scheduled because a service is attached

    drain(page)
    assert screen.state.chain is not None
    assert screen.state.chain.source == "yahoo"
    assert by_key(root, "chain-source-line").visible is True
    assert by_key(root, "calls-table").rows  # real fixture contracts rendered


def test_without_an_attached_service_the_screen_degrades_honestly(stub_page, state) -> None:
    app_state, page = state
    assert getattr(app_state, "chain_service", None) is None  # pristine fixture state

    root = build_chain_view(page)
    assert page.pending == []  # nothing is scheduled without a service
    notice = by_key(root, "chain-notice")
    assert notice.visible is True
    assert "not available" in notice.value
    assert by_key(root, "chain-provider-select").disabled is True
    assert by_key(root, "chain-load-button").disabled is True
    assert by_key(root, "chain-expiry-select").disabled is True


# --------------------------------------------------------------------------- #
# Capstone: the real main() wiring produces a normalized Yahoo chain
# --------------------------------------------------------------------------- #
@pytest.fixture()
def run_main(monkeypatch, boot, stub_page):
    """Return ``run(**env)`` -> (state, page); mirrors the wiring-test pattern."""

    def run(**env_overrides: str):
        monkeypatch.delenv("OPTIONS_PROVIDER", raising=False)
        for key, value in env_overrides.items():
            monkeypatch.setenv(key, value)
        monkeypatch.setattr(main_mod, "bootstrap", lambda *a, **k: boot)

        captured: list = []
        real_init_state = main_mod.init_state

        def recording_init_state(result, page):
            built = real_init_state(result, page)
            captured.append(built)
            return built

        monkeypatch.setattr(main_mod, "init_state", recording_init_state)
        app_state_mod._STATE = None
        main_mod.main(stub_page)
        assert captured, "main() did not build an AppState"
        return captured[0], stub_page

    yield run
    stub_page.close_pending()
    app_state_mod._STATE = None


def test_main_end_to_end_env_selection_serves_a_normalized_yahoo_chain(run_main) -> None:
    # IB_MODE=off keeps the IB edge inert; OPTIONS_PROVIDER=yahoo drives selection.
    state, page = run_main(OPTIONS_PROVIDER="yahoo", IB_MODE="off")

    service = getattr(state, "chain_service", None)
    assert isinstance(service, ChainService)
    assert service.active_id == "yahoo"
    assert service.warnings == ()
    assert tuple(info.id for info in service.list_providers()) == ("ib", "yahoo")

    # main() wired the REAL client class; patch it at the instance level so the
    # whole stack (registry -> provider -> client seam) runs, minus yfinance.
    provider = service.registry.get("yahoo")
    assert isinstance(provider, YahooFinanceProvider)
    client = provider.client
    assert isinstance(client, YFinanceClient)
    client.expirations = lambda _ticker: (EXPIRY_ISO,)
    client.chain = lambda _ticker, _iso: payload_from("chain_intraday.json")
    client.info = lambda _ticker: {}

    screen = ChainScreen(page, state, service)
    asyncio.run(screen.load_current())

    chain = screen.state.chain
    assert chain is not None
    assert chain.source == "yahoo"
    assert chain.underlying == "AAPL"
    assert [record.strike for record in chain.calls] == [200.0, 205.0]
    assert chain.underlying_price == pytest.approx(201.0)

    root = screen.build()
    assert by_key(root, "chain-source-line").value.startswith("Yahoo Finance · ")
    assert len(by_key(root, "calls-table").rows) == 2
    assert len(by_key(root, "puts-table").rows) == 1

    # The real yfinance library was never imported: the instance-level seam
    # held, so the lazy _load() never ran...
    assert client._loaded is False
    # ...and no read-only flow persisted a selection file into the repo.
    assert not (DATA_DIR / "options_provider.json").exists()
