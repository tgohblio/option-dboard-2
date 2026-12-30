"""Widget tests for the Settings data-provider dialog (acceptance criteria 1–6).

Covers: labelled control with both providers and the active value on load,
persistence + reload, routing of option requests to the selected backend,
clear non-crashing behaviour when the active provider is unavailable, the
default (IB) regression, and wiring from the Positions toolbar.
"""

from __future__ import annotations

import asyncio
import json
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import flet as ft

from otp_tracker.components.settings_dialog import (
    SETTINGS_TITLE,
    build_settings_dialog,
    open_settings_dialog,
)
from otp_tracker.providers import ChainService
from otp_tracker.providers.config import provider_config_path
from otp_tracker.providers.errors import CODE_UNAVAILABLE, OptionsProviderError
from tests.conftest import by_key, click, joined_text
from tests.provider_fakes import FakeProvider, make_chain, make_chain_service

EXPIRY = date(2022, 7, 15)


def config_path(root: Path) -> Path:
    """Where ChainService persists the selection: <root>/data/options_provider.json."""
    return provider_config_path(root)


class FakeIb(FakeProvider):
    provider_id = "ib"
    display_name = "Interactive Brokers"
    description = "Live option chains through the Client Portal Gateway."


class FakeYahoo(FakeProvider):
    provider_id = "yahoo"
    display_name = "Yahoo Finance"
    description = "Delayed option chains from Yahoo Finance via yfinance."


def build_service(tmp_path: Path, *, ib=None, yahoo=None, active: str | None = "ib"):
    """A real ChainService over in-memory fakes, persisting under ``tmp_path``."""
    ib = ib or FakeIb(
        expirations=(EXPIRY,),
        chains={("TEST", EXPIRY): make_chain(source="ib")},
    )
    yahoo = yahoo or FakeYahoo(
        expirations=(EXPIRY,),
        chains={("TEST", EXPIRY): make_chain(source="yahoo")},
    )
    service = make_chain_service(
        ib,
        yahoo,
        active_id=active,
        persist=True,
        config_root=tmp_path,
    )
    return service, {"ib": ib, "yahoo": yahoo}


def _select(group: ft.RadioGroup, provider_id: str) -> None:
    """Programmatically choose a radio and fire its change handler (Flet 1.0.5)."""
    group.value = provider_id
    group.on_change(SimpleNamespace(control=group))


# --------------------------------------------------------------------------- #
# Control, labels, active value
# --------------------------------------------------------------------------- #
def test_control_labels_and_active_value(tmp_path, stub_page):
    service, _ = build_service(tmp_path, active="ib")
    dialog = build_settings_dialog(stub_page, service)

    rendered = joined_text(dialog)
    assert SETTINGS_TITLE in rendered
    assert "Interactive Brokers" in rendered
    assert "Yahoo Finance" in rendered

    group = by_key(dialog, "settings-provider-group")
    assert group is not None
    assert group.value == "ib"
    assert group.disabled is False

    assert by_key(dialog, "settings-provider-ib").disabled is False
    assert by_key(dialog, "settings-provider-yahoo").disabled is False

    status = by_key(dialog, "settings-provider-status")
    assert status.value == "Active: Interactive Brokers. Changes are saved immediately."


def test_open_settings_dialog_shows_it_on_the_page(stub_page, tmp_path):
    service, _ = build_service(tmp_path, active="yahoo")
    dialog = open_settings_dialog(stub_page, service)
    assert stub_page.dialogs == [dialog]
    assert dialog.open is True
    assert by_key(dialog, "settings-provider-group").value == "yahoo"


# --------------------------------------------------------------------------- #
# Persistence + restore
# --------------------------------------------------------------------------- #
def test_switching_persists_and_a_fresh_session_restores_it(tmp_path, stub_page):
    service, _ = build_service(tmp_path, active="ib")
    dialog = build_settings_dialog(stub_page, service)
    group = by_key(dialog, "settings-provider-group")

    _select(group, "yahoo")

    assert service.active_id == "yahoo"
    payload = json.loads(
        (config_path(tmp_path)).read_text(encoding="utf-8")
    )
    assert payload["active_provider"] == "yahoo"
    assert by_key(dialog, "settings-provider-status").value.startswith(
        "Active: Yahoo Finance"
    )

    # Simulate app restart: a new ChainService with no explicit id reloads the file.
    reloaded = ChainService(
        service.registry, active_id=None, persist=True, config_root=tmp_path
    )
    assert reloaded.active_id == "yahoo"


def test_switching_back_to_ib_is_persisted_too(tmp_path, stub_page):
    service, _ = build_service(tmp_path, active="yahoo")
    dialog = build_settings_dialog(stub_page, service)
    _select(by_key(dialog, "settings-provider-group"), "ib")
    assert service.active_id == "ib"
    payload = json.loads(
        (config_path(tmp_path)).read_text(encoding="utf-8")
    )
    assert payload["active_provider"] == "ib"


# --------------------------------------------------------------------------- #
# Routing: the selected backend really serves the requests
# --------------------------------------------------------------------------- #
def test_switching_routes_option_requests_to_the_new_provider(tmp_path, stub_page):
    service, fakes = build_service(tmp_path, active="ib")
    dialog = build_settings_dialog(stub_page, service)
    _select(by_key(dialog, "settings-provider-group"), "yahoo")

    chain = asyncio.run(service.get_chain("TEST", EXPIRY))

    assert chain.source == "yahoo"
    assert ("chain", "TEST", EXPIRY) in fakes["yahoo"].calls
    assert not any(call[0] == "chain" for call in fakes["ib"].calls)
    # Expirations also come from the selected provider.
    asyncio.run(service.list_expirations("TEST"))
    assert ("exp", "TEST") in fakes["yahoo"].calls


def test_switching_back_routes_through_ib_again(tmp_path, stub_page):
    service, fakes = build_service(tmp_path, active="yahoo")
    dialog = build_settings_dialog(stub_page, service)
    _select(by_key(dialog, "settings-provider-group"), "ib")

    asyncio.run(service.get_chain("TEST", EXPIRY))

    assert ("chain", "TEST", EXPIRY) in fakes["ib"].calls
    assert not any(call[0] == "chain" for call in fakes["yahoo"].calls)


# --------------------------------------------------------------------------- #
# Unavailable provider: clear message, no crash, no silent empty data
# --------------------------------------------------------------------------- #
def test_unavailable_active_provider_is_disabled_and_explained(tmp_path, stub_page):
    broken_ib = FakeIb(
        expirations=(EXPIRY,),
        chains={("TEST", EXPIRY): make_chain()},
        available=False,
        unavailable_reason="IB_MODE=fixture — the gateway is not configured",
    )
    service, _ = build_service(tmp_path, ib=broken_ib, active="ib")
    dialog = build_settings_dialog(stub_page, service)

    status = by_key(dialog, "settings-provider-status")
    assert "Interactive Brokers is not available" in status.value
    assert "IB_MODE=fixture" in status.value
    assert status.color == ft.Colors.AMBER_800
    assert by_key(dialog, "settings-provider-ib").disabled is True

    # The working alternative stays selectable and switching succeeds.
    _select(by_key(dialog, "settings-provider-group"), "yahoo")
    assert service.active_id == "yahoo"
    assert by_key(dialog, "settings-provider-status").value.startswith(
        "Active: Yahoo Finance"
    )


def test_no_service_shows_honest_notice_and_disables_the_control(stub_page):
    dialog = build_settings_dialog(stub_page, None)
    status = by_key(dialog, "settings-provider-status")
    assert "not available in this session" in status.value
    assert by_key(dialog, "settings-provider-group").disabled is True


def test_refused_switch_reverts_the_control_and_explains(tmp_path, stub_page, monkeypatch):
    service, _ = build_service(tmp_path, active="ib")

    def boom(_provider_id: str) -> None:
        raise OptionsProviderError("refused by test", code=CODE_UNAVAILABLE)

    monkeypatch.setattr(service, "set_active_provider", boom)

    dialog = build_settings_dialog(stub_page, service)
    group = by_key(dialog, "settings-provider-group")
    _select(group, "yahoo")

    assert group.value == "ib"
    assert "Could not switch data provider" in by_key(
        dialog, "settings-provider-status"
    ).value
    assert service.active_id == "ib"
    assert not (config_path(tmp_path)).exists()


# --------------------------------------------------------------------------- #
# Default (no regression) + toolbar wiring
# --------------------------------------------------------------------------- #
def test_default_provider_is_ib_when_nothing_is_persisted(tmp_path, stub_page):
    ib = FakeIb(expirations=(EXPIRY,), chains={("TEST", EXPIRY): make_chain()})
    yahoo = FakeYahoo(expirations=(EXPIRY,), chains={("TEST", EXPIRY): make_chain()})
    service = make_chain_service(
        ib, yahoo, active_id=None, persist=True, config_root=tmp_path
    )
    assert service.active_id == "ib"

    dialog = build_settings_dialog(stub_page, service)
    assert by_key(dialog, "settings-provider-group").value == "ib"
    assert by_key(dialog, "settings-provider-status").value.startswith(
        "Active: Interactive Brokers"
    )


def test_positions_toolbar_opens_the_settings_dialog(state, stub_page, tmp_path):
    from otp_tracker.views.positions_view import build_positions_view

    app_state, _page = state
    service, _ = build_service(tmp_path, active="ib")
    app_state.chain_service = service  # what main() attaches at startup

    root = build_positions_view(stub_page)
    click(root, "settings")

    dialog = stub_page.dialogs[-1]
    assert isinstance(dialog, ft.AlertDialog)
    assert SETTINGS_TITLE in joined_text(dialog)
    assert by_key(dialog, "settings-provider-group").value == "ib"


def test_app_shell_default_route_opens_the_settings_dialog(app_session, tmp_path):
    """The real shell (default Positions route) exposes the control."""
    app_state, page, root = app_session
    service, _ = build_service(tmp_path, active="yahoo")
    app_state.chain_service = service  # main() attaches the real service

    click(root, "settings")
    dialog = page.dialogs[-1]
    assert isinstance(dialog, ft.AlertDialog)
    assert SETTINGS_TITLE in joined_text(dialog)
    # Restored from the service, not hard-coded.
    assert by_key(dialog, "settings-provider-group").value == "yahoo"