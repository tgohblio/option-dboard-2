"""Widget tests for the Options Chain screen (§13.2 ``test_chain_view.py``).

Driven entirely through the local :class:`StubProviderService` below — the
§13.3 test double with exactly the §11 public shape — so no IB config, no
yfinance and no network are ever needed.  Provider errors are constructed from
the ``OptionsProviderError`` class the view itself resolved (real package or
transitional shim), which keeps every assertion valid in both worlds.
"""

from __future__ import annotations

import asyncio
from datetime import date, datetime, timedelta, timezone
from types import SimpleNamespace

from otp_tracker.app import ROUTES
from otp_tracker.views.chain_view import (
    TITLE,
    ChainScreen,
    build_chain_view,
)
from otp_tracker.views.chain_view import OptionsProviderError as ViewError
from tests.conftest import by_key, click, joined_text, texts
from tests.test_chain_table import mk_chain, mk_record

TODAY = date.today()
D1 = TODAY + timedelta(days=16)
D2 = TODAY + timedelta(days=44)
D3 = TODAY + timedelta(days=72)

IB_INFO = SimpleNamespace(
    id="ib",
    display_name="Interactive Brokers",
    description="Live option chains through the IBKR Client Portal Gateway.",
    available=True,
    unavailable_reason=None,
)
YAHOO_INFO = SimpleNamespace(
    id="yahoo",
    display_name="Yahoo Finance",
    description="Delayed option chains from Yahoo Finance via yfinance.",
    available=True,
    unavailable_reason=None,
)


def mk_provider_chain(pid: str, ticker: str = "AAPL", expiry: date = D1, **kwargs) -> object:
    """A deterministic, provider-distinctive chain for assertions."""
    strike = 231.5 if pid == "ib" else 185.0
    price = 231.10 if pid == "ib" else 187.42
    defaults = dict(
        underlying=ticker,
        expiry=expiry,
        underlying_price=price,
        as_of=datetime(2026, 12, 30, 15, 4, 5, tzinfo=timezone.utc),
        source=pid,
        calls=[mk_record(f"{ticker}C{strike:g}", "CALL", strike, underlying=ticker, expiry=expiry, source=pid, bid=1.2, ask=1.3, mark=1.25, iv=41.7, in_the_money=True)],
        puts=[mk_record(f"{ticker}P{strike:g}", "PUT", strike, underlying=ticker, expiry=expiry, source=pid, bid=0.9, ask=1.0, mark=0.95, iv=38.2, in_the_money=False)],
    )
    defaults.update(kwargs)
    return mk_chain(**defaults)


class StubProviderService:
    """§13.3 double: the exact §11 public shape, recording every call."""

    def __init__(self, providers=(IB_INFO, YAHOO_INFO), active_id: str = "ib") -> None:
        self._providers = tuple(providers)
        self._active = active_id
        self.calls: list[tuple] = []
        self.expirations: dict[str, tuple[date, ...]] = {"ib": (D1, D2, D3), "yahoo": (D1, D2)}
        self.chains: dict[tuple, object] = {}
        self.queued_chains: list[object] = []  # FIFO overrides for get_chain
        self.raise_on_exp: Exception | None = None
        self.raise_on_chain: Exception | None = None
        self.first_exp_slow = False

    # ------------------------------------------------------------ §11 surface
    @property
    def active_id(self) -> str:
        return self._active

    def list_providers(self):
        return self._providers

    def set_active_provider(self, provider_id: str):
        self.calls.append(("set", provider_id))
        ids = {p.id for p in self._providers}
        if provider_id not in ids:
            raise ViewError(
                f"Unknown options data provider {provider_id!r}.",
                code="PROVIDER_UNKNOWN_ID",
                provider_id=provider_id,
            )
        self._active = provider_id
        return next(p for p in self._providers if p.id == provider_id)

    async def list_expirations(self, ticker: str, *, provider_id: str | None = None):
        pid = provider_id or self._active
        self.calls.append(("exp", pid, ticker))
        if self.raise_on_exp is not None:
            raise self.raise_on_exp
        if self.first_exp_slow:
            self.first_exp_slow = False
            await asyncio.sleep(0.05)
        return self.expirations.get(pid, ())

    async def get_chain(self, ticker: str, expiry: date, *, provider_id: str | None = None):
        pid = provider_id or self._active
        self.calls.append(("chain", pid, ticker, expiry))
        if self.raise_on_chain is not None:
            raise self.raise_on_chain
        if self.queued_chains:
            return self.queued_chains.pop(0)
        key = (pid, ticker, expiry)
        if key in self.chains:
            return self.chains[key]
        return mk_provider_chain(pid, ticker, expiry)


def make_screen(stub_page, service, app_state=None):
    screen = ChainScreen(stub_page, app_state if app_state is not None else SimpleNamespace(), service)
    return screen, screen.build()


def drain(stub_page) -> None:
    """Run every coroutine StubPage parked, in order."""
    while stub_page.pending:
        coro = stub_page.pending.pop(0)
        asyncio.run(coro)


# --------------------------------------------------------------------------- #
# Construction and degraded states
# --------------------------------------------------------------------------- #
def test_construction_defaults_follow_the_spec(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    assert screen.state.ticker == "AAPL"
    assert screen.state.provider_id == "ib"
    assert screen.provider_select.value == "ib"
    assert screen.expiry_select.options == []
    assert screen.expiry_select.disabled is True
    assert screen.loading_ring.visible is False
    assert screen.error_slot.visible is False
    assert by_key(root, "chain-notice") is not None  # placeholder lives in table_slot
    assert screen.state.request_seq == 0


def test_service_missing_renders_notice_and_disables_everything(stub_page, state):
    app_state, page = state
    assert not hasattr(app_state, "chain_service")
    root = build_chain_view(page)
    assert by_key(root, "chain-notice").value == (
        "Options data service is not available in this session."
    )
    assert by_key(root, "chain-provider-select").disabled is True
    assert by_key(root, "chain-load-button").disabled is True
    assert by_key(root, "chain-refresh-button").disabled is True
    assert page.pending == []  # nothing scheduled without a service


def test_no_providers_renders_its_own_notice(stub_page):
    service = StubProviderService(providers=())
    screen, root = make_screen(stub_page, service)
    assert by_key(root, "chain-notice").value == "No options data providers are registered."
    assert screen.provider_select.disabled is True


def test_toolbar_is_wrapping_and_responsive(stub_page):
    _, root = make_screen(stub_page, StubProviderService())
    toolbar = by_key(root, "chain-root").controls[1]
    assert toolbar.wrap is True
    assert toolbar.run_spacing == 8
    body = by_key(root, "chain-table-slot").content
    assert body.expand is True  # table area absorbs the remaining height
    # Spacing stays on the 8/12/16 scale (§12.7); title typography is bold.
    assert by_key(root, "chain-root").spacing == 12
    title = by_key(root, "chain-title")
    assert title.size == 18
    assert title.weight is not None


def test_loading_dims_the_previous_tables_without_blankning_them(stub_page):
    """§12.5 row 4: previous tables stay on screen at opacity 0.5 while loading."""
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())
    holder = by_key(root, "chain-panels-holder")
    assert holder.visible is True
    assert holder.opacity == 1.0

    screen.state.loading = True  # simulate an in-flight refetch of the same chain
    screen.render()
    assert holder.opacity == 0.5
    assert by_key(root, "chain-loading").visible is True
    assert by_key(root, "chain-provider-select").disabled is True
    assert by_key(root, "chain-notice").visible is False  # no alarming notice mid-refetch


# --------------------------------------------------------------------------- #
# The happy path
# --------------------------------------------------------------------------- #
def test_load_fills_expirations_tables_and_source_line(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())

    assert ("exp", "ib", "AAPL") in service.calls
    assert screen.state.expirations == (D1, D2, D3)
    assert screen.expiry_select.value == D1.isoformat()  # nearest first
    assert [opt.key for opt in screen.expiry_select.options] == [
        D1.isoformat(), D2.isoformat(), D3.isoformat()
    ]
    assert screen.state.loading is False
    assert screen.state.error is None

    calls_table = by_key(root, "calls-table")
    puts_table = by_key(root, "puts-table")
    assert calls_table is not None and puts_table is not None
    assert len(calls_table.rows) == 1 and len(puts_table.rows) == 1
    rendered = joined_text(root)
    assert "231.50" in rendered  # the IB-distinctive strike
    assert "41.7%" in rendered

    assert by_key(root, "chain-source-line").value == (
        f"Interactive Brokers · {D1.isoformat()} · AAPL @ 231.10 · as of 15:04:05 UTC"
    )


def test_auto_load_schedules_on_mount_when_service_present(stub_page, state):
    app_state, page = state
    service = StubProviderService()
    app_state.chain_service = service
    root = build_chain_view(page)
    assert app_state.chain_screen is not None  # exposed for tests/plumbing
    assert len(page.pending) == 1  # load_current parked by the mount hook
    drain(page)
    assert app_state.chain_screen.state.chain is not None
    assert by_key(root, "chain-source-line").visible is True


def test_chosen_expiry_survives_when_still_listed(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())
    screen.state.expiry = D2
    asyncio.run(screen.load_current())
    assert screen.state.expiry == D2
    assert screen.expiry_select.value == D2.isoformat()


def test_expiry_change_refreshes_chain_without_listing_expirations(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())
    exp_calls_after_first = sum(1 for c in service.calls if c[0] == "exp")

    screen.expiry_select.value = D2.isoformat()
    screen.on_expiry_change(None)
    drain(stub_page)

    assert sum(1 for c in service.calls if c[0] == "exp") == exp_calls_after_first
    assert ("chain", "ib", "AAPL", D2) in service.calls
    assert screen.state.expiry == D2


def test_load_button_submit_and_refresh_all_drive_loads(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)

    click(root, "chain-load-button")
    drain(stub_page)
    assert screen.state.chain is not None

    screen.ticker_field.value = "AAPL"
    screen.ticker_field.on_submit(None)
    drain(stub_page)
    assert sum(1 for c in service.calls if c[0] == "chain") == 2

    click(root, "chain-refresh-button")  # full reload: expirations fetched again
    drain(stub_page)
    assert sum(1 for c in service.calls if c[0] == "exp") == 3


# --------------------------------------------------------------------------- #
# Provider switching
# --------------------------------------------------------------------------- #
def test_provider_switch_persists_then_refetches_through_yahoo(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())
    assert "231.50" in joined_text(root)  # IB chain on screen

    screen.on_provider_change("yahoo")
    assert ("set", "yahoo") in service.calls
    assert service.active_id == "yahoo"
    assert screen.state.provider_id == "yahoo"
    assert screen.state.chain is None  # old provider's chain never lingers
    drain(stub_page)  # the scheduled load_current

    assert ("exp", "yahoo", "AAPL") in service.calls
    assert ("chain", "yahoo", "AAPL", D1) in service.calls
    rendered = joined_text(by_key(root, "chain-panels-holder").content)
    assert "185.00" in rendered  # the Yahoo-distinctive strike
    assert by_key(root, "chain-source-line").value.startswith("Yahoo Finance · ")


def test_provider_switch_failure_reverts_the_selector(stub_page):
    class RejectingService(StubProviderService):
        def set_active_provider(self, provider_id: str):
            self.calls.append(("set", provider_id))
            raise ViewError("Unknown options data provider.", code="PROVIDER_UNKNOWN_ID")

    service = RejectingService()
    screen, root = make_screen(stub_page, service)
    screen.on_provider_change("binance")  # unregistered id
    assert screen.provider_select.value == "ib"  # reverted
    assert screen.state.provider_id == "ib"
    assert screen.state.error is not None
    assert by_key(root, "chain-error-slot").visible is True
    assert stub_page.pending == []  # no load was scheduled


# --------------------------------------------------------------------------- #
# Error rendering (§12.5) — nothing ever escapes as a traceback
# --------------------------------------------------------------------------- #
def test_unknown_ticker_renders_the_user_message(stub_page):
    service = StubProviderService()
    service.raise_on_exp = ViewError(
        "Ticker not found — it may be unknown or delisted.",
        code="PROVIDER_UNKNOWN_TICKER",
        provider_id="ib",
    )
    screen, root = make_screen(stub_page, service)
    screen.ticker_field.value = "ZZZ9"
    asyncio.run(screen.load_current())  # must not raise

    error = by_key(root, "chain-error")
    assert by_key(root, "chain-error-slot").visible is True
    assert error.value == service.raise_on_exp.user_message
    assert screen.state.loading is False
    assert screen.state.error is service.raise_on_exp
    assert by_key(root, "chain-notice").value == "No chain to display."
    # Controls are usable again so the user can pick another ticker/provider.
    assert screen.load_button.disabled is False


def test_invalid_ticker_is_caught_locally_before_any_call(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    screen.ticker_field.value = "bad input"
    asyncio.run(screen.load_current())  # validation error, not a crash

    assert service.calls == []  # never reached the provider
    assert by_key(root, "chain-error-slot").visible is True
    assert screen.state.error.code == "PROVIDER_INVALID_TICKER"


def test_unexpected_exception_is_wrapped_as_protocol(stub_page):
    service = StubProviderService()
    service.raise_on_exp = RuntimeError("boom from a broken provider")
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())

    error = screen.state.error
    assert error is not None
    assert error.code == "PROVIDER_PROTOCOL"
    assert error.detail == "RuntimeError"
    assert by_key(root, "chain-error").value == error.user_message
    assert "boom" not in by_key(root, "chain-error").value  # raw text never rendered


def test_stale_error_renders_the_cached_chain_dimmed(stub_page):
    stale = mk_provider_chain("yahoo", expiry=D1, flags=("STALE",))
    service = StubProviderService()
    service.raise_on_exp = ViewError(
        "Network error reaching the data source.",
        code="PROVIDER_NETWORK",
        provider_id="yahoo",
        retryable=True,
        stale=stale,
    )
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())

    holder = by_key(root, "chain-panels-holder")
    assert holder.visible is True
    assert holder.opacity == 0.5  # dimmed stale fallback
    assert "185.00" in joined_text(holder.content)
    error_value = by_key(root, "chain-error").value
    assert error_value.endswith("Showing the last cached chain.")
    assert "STALE" in by_key(root, "chain-source-line").value


def test_severity_palette_follows_the_code_table(stub_page):
    service = StubProviderService()
    screen, root = make_screen(stub_page, service)
    seen = {}
    for code in (
        "PROVIDER_UNKNOWN_TICKER",
        "PROVIDER_NETWORK",
        "PROVIDER_NOT_AUTHENTICATED",
        "PROVIDER_UNAVAILABLE",
    ):
        service.raise_on_exp = ViewError("x", code=code)
        asyncio.run(screen.load_current())
        seen[code] = by_key(root, "chain-error-slot").bgcolor
    assert len(set(seen.values())) == 4  # error / warning / auth / unavailable distinct


def test_empty_expirations_and_empty_chain_notices(stub_page):
    service = StubProviderService()
    service.expirations["ib"] = ()
    screen, root = make_screen(stub_page, service)
    asyncio.run(screen.load_current())
    assert by_key(root, "chain-notice").value == f"No expirations listed for {screen.state.ticker}."
    assert screen.expiry_select.disabled is True

    service2 = StubProviderService()
    service2.chains[("ib", "AAPL", D1)] = mk_chain(calls=[], puts=[])
    screen2, root2 = make_screen(stub_page, service2)
    asyncio.run(screen2.load_current())
    assert by_key(root2, "chain-notice").value == "No contracts for this expiry."


# --------------------------------------------------------------------------- #
# Out-of-order guard (§12.2 — mandatory)
# --------------------------------------------------------------------------- #
def test_slow_response_cannot_overwrite_a_faster_newer_one(stub_page):
    service = StubProviderService()
    msft_chain = mk_provider_chain("ib", ticker="MSFT", underlying_price=200.0)
    service.chains[("ib", "MSFT", D1)] = msft_chain
    service.first_exp_slow = True
    screen, root = make_screen(stub_page, service)

    async def drive():
        screen.ticker_field.value = "AAPL"
        task_a = asyncio.ensure_future(screen.load_current())  # slow expirations
        await asyncio.sleep(0.005)
        screen.ticker_field.value = "MSFT"
        task_b = asyncio.ensure_future(screen.load_current())  # fast, newer
        await asyncio.gather(task_a, task_b)

    asyncio.run(drive())
    assert screen.state.request_seq == 2
    # B (MSFT) finished; A's late AAPL response was discarded at the seq guard —
    # it never even reached get_chain.
    assert screen.state.chain is msft_chain
    assert ("exp", "ib", "AAPL") in service.calls
    assert ("chain", "ib", "AAPL", D1) not in service.calls
    assert screen.state.loading is False


# --------------------------------------------------------------------------- #
# Route contract (§12.1 / §13.2 app.py assertions)
# --------------------------------------------------------------------------- #
def test_chain_route_is_appended_at_the_end_of_routes():
    assert ROUTES[-1] == "/chain"
    assert ROUTES[:4] == ("/", "/strategies", "/summary", "/ledger")  # indices 0–3 frozen


def test_rail_index_four_renders_the_chain_screen(app_session):
    state, page, root = app_session
    nav = by_key(root, "main-nav")
    assert len(nav.destinations) == 5
    assert nav.destinations[4].label == "Chain"

    nav.selected_index = 4
    nav.on_change(SimpleNamespace(control=nav))
    rendered = texts(root)
    assert TITLE in rendered  # "Options Chain"
    # No ChainService is wired in the widget-test world: the honest notice shows.
    assert by_key(root, "chain-notice").value == (
        "Options data service is not available in this session."
    )
    assert page.pending == []  # nothing scheduled without a service


def test_existing_rail_indices_keep_their_meaning(app_session):
    """The frozen rail walk from architecture §10.1 must survive the new stop."""
    state, page, root = app_session
    nav = by_key(root, "main-nav")
    for index, marker in ((1, "Strategy Builder"), (2, "Portfolio Summary"),
                          (3, "Monthly Realized P/L"), (0, "OTP PORFOLIO TRACKER - OPEN TRADES")):
        nav.selected_index = index
        nav.on_change(SimpleNamespace(control=nav))
        assert marker in texts(root), f"route {index}"