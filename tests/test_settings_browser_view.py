"""Tests for the Settings → Run in browser view preference.

Covers the persisted setting (missing/corrupt files, env override, atomic
write), the dialog control (default, toggle persistence, revert on write
failure, restart affordance) and the launcher's view mapping.
"""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace

import flet as ft
import pytest

from otp_tracker.components.settings_dialog import build_settings_dialog
from otp_tracker.settings import (
    AppSettings,
    launch_view,
    load_settings,
    save_settings,
    settings_path,
)
from tests.conftest import StubPage, by_key


def _toggle(switch: ft.Switch, value: bool) -> None:
    switch.value = value
    switch.on_change(SimpleNamespace(control=switch))


def test_default_is_desktop_and_missing_file_is_ignored(tmp_path: Path) -> None:
    settings = load_settings(tmp_path)
    assert settings.browser_view is False
    assert not settings_path(tmp_path).exists()


def test_round_trip_preserves_unknown_keys_and_uses_0600(tmp_path: Path) -> None:
    path = settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text('{"browser_view": false, "future": 1}', encoding="utf-8")

    assert save_settings(AppSettings(browser_view=True), root=tmp_path)
    payload = json.loads(path.read_text(encoding="utf-8"))
    assert payload == {"browser_view": True, "future": 1}
    assert load_settings(tmp_path).browser_view is True
    assert path.stat().st_mode & 0o777 == 0o600


@pytest.mark.parametrize("contents", ["{not json", "[]", "null", '""'])
def test_corrupt_or_non_object_falls_back_to_default(
    tmp_path: Path, contents: str
) -> None:
    path = settings_path(tmp_path)
    path.parent.mkdir(parents=True)
    path.write_text(contents, encoding="utf-8")
    assert load_settings(tmp_path).browser_view is False


def test_env_override_wins(tmp_path: Path) -> None:
    assert (
        load_settings(tmp_path, env={"OTP_TRACKER_BROWSER_VIEW": "true"}).browser_view
        is True
    )
    assert (
        load_settings(tmp_path, env={"OTP_TRACKER_BROWSER_VIEW": "off"}).browser_view
        is False
    )


def test_launch_view_maps_preference() -> None:
    assert launch_view(AppSettings(browser_view=True)) is ft.AppView.WEB_BROWSER
    assert launch_view(AppSettings(browser_view=False)) is ft.AppView.FLET_APP


def test_dialog_shows_preference_and_persists_toggle(tmp_path: Path) -> None:
    assert save_settings(AppSettings(browser_view=False), root=tmp_path)
    page = StubPage()
    dialog = build_settings_dialog(page, None, settings_root=tmp_path)

    switch = by_key(dialog, "settings-browser-view")
    status = by_key(dialog, "settings-browser-status")
    restart = by_key(dialog, "settings-restart")
    assert switch is not None
    assert switch.value is False
    assert restart is not None and restart.disabled is True
    assert status is not None and status.value == "Active: desktop window."

    _toggle(switch, True)

    payload = json.loads(settings_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["browser_view"] is True
    assert switch.value is True
    assert restart.disabled is False
    assert status.value == "Saved: browser view. Restart the app to apply it."

    # A reopened dialog restores the persisted preference.
    reopened = build_settings_dialog(StubPage(), None, settings_root=tmp_path)
    assert by_key(reopened, "settings-browser-view").value is True
    assert (
        by_key(reopened, "settings-browser-status").value
        == "Saved: browser view. Restart the app to apply it."
    )


def test_dialog_reverts_when_save_fails(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("not a directory", encoding="utf-8")
    dialog = build_settings_dialog(StubPage(), None, settings_root=blocker)

    switch = by_key(dialog, "settings-browser-view")
    status = by_key(dialog, "settings-browser-status")
    assert switch is not None and status is not None
    _toggle(switch, True)

    assert switch.value is False
    assert "Could not save" in (status.value or "")


@pytest.mark.parametrize(
    ("browser", "expected"),
    [(True, ft.AppView.WEB_BROWSER), (False, ft.AppView.FLET_APP)],
)
def test_run_app_honours_preference(
    monkeypatch: pytest.MonkeyPatch,
    browser: bool,
    expected: ft.AppView,
) -> None:
    calls: dict[str, object] = {}
    monkeypatch.setattr(
        "otp_tracker.settings.load_settings",
        lambda: AppSettings(browser_view=browser),
    )
    monkeypatch.setattr(ft, "run", lambda main, **kwargs: calls.update(kwargs))

    from otp_tracker.settings import run_app

    run_app(lambda page: None)

    assert calls["view"] is expected
    assert calls["port"] == 8550