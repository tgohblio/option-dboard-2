"""``main()`` wiring: the chain service attaches without disturbing the app (§11.2).

Runs the real ``main(page)`` against ``StubPage`` with only ``bootstrap`` stubbed
— the live-data loop, the shell build and the provider wiring all execute as in
production (offline: no socket is opened by construction alone).
"""

from __future__ import annotations

import pytest

import main as main_mod
from otp_tracker import app_state as app_state_mod
from otp_tracker.market.service import LiveDataService
from otp_tracker.providers import ChainService


@pytest.fixture()
def run_main(monkeypatch, boot, stub_page):
    """Return ``run(**env_overrides)`` -> (state, page, created_live_services)."""

    def run(**env_overrides: str):
        monkeypatch.delenv("OPTIONS_PROVIDER", raising=False)
        for key, value in env_overrides.items():
            monkeypatch.setenv(key, value)

        monkeypatch.setattr(main_mod, "bootstrap", lambda *a, **k: boot)

        created: list = []
        real_service = main_mod.LiveDataService

        class CountingService(real_service):
            def __init__(self, *args, **kwargs):
                super().__init__(*args, **kwargs)
                created.append(self)

        monkeypatch.setattr(main_mod, "LiveDataService", CountingService)

        states: list = []
        real_init_state = main_mod.init_state

        def recording_init_state(result, page):
            state = real_init_state(result, page)
            states.append(state)
            return state

        monkeypatch.setattr(main_mod, "init_state", recording_init_state)

        app_state_mod._STATE = None
        main_mod.main(stub_page)
        assert states, "main() did not build an AppState"
        return states[0], stub_page, created

    yield run
    stub_page.close_pending()
    app_state_mod._STATE = None


def test_main_attaches_a_chain_service(run_main) -> None:
    state, _page, created = run_main()

    service = getattr(state, "chain_service", None)
    assert isinstance(service, ChainService)

    infos = service.list_providers()
    assert tuple(info.id for info in infos) == ("ib", "yahoo")
    assert [info.display_name for info in infos] == [
        "Interactive Brokers",
        "Yahoo Finance",
    ]

    # Exactly one LiveDataService still starts; the chain service adds no task
    # and reuses the same adapter/config (§11.2).
    assert len(created) == 1
    assert isinstance(created[0], LiveDataService)
    assert state.live_service is created[0]
    assert state.market_service is created[0]

    # The default selection preserves today's behaviour.
    assert service.active_id == "ib"
    assert service.warnings == ()


def test_active_id_honours_the_options_provider_env(run_main) -> None:
    state, _page, _created = run_main(OPTIONS_PROVIDER="yahoo")
    service = getattr(state, "chain_service", None)
    assert isinstance(service, ChainService)
    assert service.active_id == "yahoo"
    assert service.warnings == ()


def test_unknown_configured_provider_falls_back_with_a_warning(run_main) -> None:
    state, _page, _created = run_main(OPTIONS_PROVIDER="binance")
    service = getattr(state, "chain_service", None)
    # "ib" stays registered, so the fallback target is "ib" with a warning.
    assert service.active_id == "ib"
    assert len(service.warnings) == 1
    assert "'binance'" in service.warnings[0]


def test_chain_service_survives_a_broken_provider_config(run_main, monkeypatch) -> None:
    """A provider-config blowup must never prevent startup (§11.2)."""

    def explode():
        raise RuntimeError("config on fire")

    monkeypatch.setattr(main_mod, "load_provider_config", explode)
    state, _page, created = run_main()
    # Startup completed; the chain service simply stayed unset.
    assert getattr(state, "chain_service", None) is None
    assert len(created) == 1
    assert state.live_service is created[0]