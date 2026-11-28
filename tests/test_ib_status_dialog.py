"""IB status dialog and the AppState sink bridge (no Flutter client)."""

from __future__ import annotations

import sys
from pathlib import Path

import flet as ft

from otp_tracker.components.ib_status_dialog import (
    build_ib_status_dialog,
    open_ib_status_dialog,
)
from otp_tracker.market.config import IbConfig
from otp_tracker.market.fixtures import FixtureAdapter
from otp_tracker.market.port import ConnectionState, ConnectionStatus
from otp_tracker.market.service import LiveDataService

SRC = Path(__file__).resolve().parents[1] / "src"
if str(SRC) not in sys.path:
    sys.path.insert(0, str(SRC))

from main import AppStateSink  # noqa: E402


def _walk(control, seen=None):
    if control is None or isinstance(control, (str, int, float, bool, bytes)):
        return
    if isinstance(control, (list, tuple, set, frozenset)):
        for item in control:
            yield from _walk(item, seen)
        return
    if not isinstance(control, ft.Control):
        return
    seen = seen if seen is not None else set()
    if id(control) in seen:
        return
    seen.add(id(control))
    yield control
    for name in getattr(control, "__dataclass_fields__", {}) or {}:
        try:
            value = getattr(control, name)
        except Exception:  # noqa: BLE001 - unset Flet properties
            continue
        if isinstance(value, (ft.Control, list, tuple, dict)):
            yield from _walk(value, seen)


def _text(root) -> str:
    return " ".join(
        str(control.value)
        for control in _walk(root)
        if isinstance(control, ft.Text) and control.value is not None
    )


def _by_key(root, key):
    for control in _walk(root):
        if getattr(control, "key", None) == key:
            return control
    raise AssertionError(f"control with key {key!r} not found")


def _service(config: IbConfig | None = None) -> LiveDataService:
    config = config or IbConfig(mode="fixture", account_id="DU1234567")
    return LiveDataService(
        _NullSink(),
        FixtureAdapter(config, data={"auth": {"authenticated": True, "connected": True}}),
        config,
    )


class _NullSink:
    def quote_targets(self):
        return []

    def on_market_update(self, updates):
        return None

    def on_market_status(self, status):
        return None


def test_dialog_shows_redacted_configuration(stub_page) -> None:
    config = IbConfig(
        mode="cpgw",
        account_id="DU1234567",
        bearer_token="tok-secret-999",
        ca_cert_path="",
        allow_insecure_localhost=True,
    )
    service = _service(config)
    dialog = build_ib_status_dialog(stub_page, service)

    rendered = _text(dialog)
    assert "cpgw" in rendered
    assert "localhost" in rendered
    assert "…4567" in rendered
    assert "insecure (localhost only)" in rendered
    assert "10s" in rendered
    assert "tok-secret-999" not in rendered

    for key in (
        "ib-refresh-field",
        "ib-refresh-apply",
        "ib-dialog-login",
        "ib-dialog-refresh",
        "ib-dialog-resolve",
        "ib-dialog-close",
    ):
        assert _by_key(dialog, key) is not None


def test_dialog_close_hides_and_updates(stub_page) -> None:
    dialog = build_ib_status_dialog(stub_page, _service())
    dialog.open = True
    updates_before = stub_page.updates
    _by_key(dialog, "ib-dialog-close").on_click(None)
    assert dialog.open is False
    assert stub_page.updates > updates_before


def test_open_ib_status_dialog_shows_a_dialog(stub_page) -> None:
    dialog = open_ib_status_dialog(stub_page, _service())
    assert stub_page.dialogs == [dialog]
    assert dialog.open is True


def test_dialog_without_a_service_explains_why(stub_page) -> None:
    dialog = build_ib_status_dialog(stub_page, None)
    assert "not available" in _text(dialog)


def test_dialog_apply_sets_the_refresh_interval(stub_page) -> None:
    service = _service()
    dialog = build_ib_status_dialog(stub_page, service)
    field = _by_key(dialog, "ib-refresh-field")
    field.value = "25"
    _by_key(dialog, "ib-refresh-apply").on_click(None)
    assert service.refresh_seconds == 25
    assert field.value == "25"


def test_status_message_is_rendered(stub_page) -> None:
    service = _service()
    service._set_status(
        ConnectionStatus(
            state=ConnectionState.RATE_LIMITED,
            code="IB_RATE_LIMITED",
            message="IB rate limit — retrying in 30s",
            retry_in=30,
        )
    )
    rendered = _text(build_ib_status_dialog(stub_page, service))
    assert "IB_RATE_LIMITED" in rendered
    assert "rate limit" in rendered


# ------------------------------------------------------------- AppState sink
def test_sink_builds_quote_targets_from_the_portfolio(state) -> None:
    app_state, _page = state
    sink = AppStateSink(app_state)
    targets = sink.quote_targets()

    assert len(targets) >= 7  # placeholder/invalid rows are skipped, not guessed
    assert targets[0].leg_id.startswith("row:")
    osis = {target.osi for target in targets}
    assert "AMD220715C00085000" in osis
    assert all(target.osi for target in targets)
    assert all(target.kind == "option" for target in targets)


def test_sink_applies_a_market_update_to_the_real_state(state) -> None:
    from otp_tracker.models import MarketState

    app_state, page = state
    sink = AppStateSink(app_state)
    market = MarketState(
        conid=730679583,
        multiplier=100,
        mark=0.51,
        bid=0.48,
        ask=0.54,
        quality="RpB",
        state="LIVE",
        source="fixture",
        received_at="2026-11-28T05:00:00+00:00",
    )
    updates_before = page.updates
    sink.on_market_update({"row:7": market})

    leg = next(leg for leg in app_state.portfolio.all_legs() if leg.sheet_row == 7)
    assert leg.market.mark == 0.51
    projected = {leg.leg_id: leg for leg in app_state.projected_legs()}
    assert projected["row:7"].mark == 0.51
    assert page.updates > updates_before


def test_sink_mirrors_status_through_app_state(state) -> None:
    app_state, _page = state
    sink = AppStateSink(app_state)
    status = ConnectionStatus(state=ConnectionState.LIVE, message="IB LIVE · updated 05:00:00")
    sink.on_market_status(status)
    assert app_state.market_status is status
    assert app_state.market_loading is False
