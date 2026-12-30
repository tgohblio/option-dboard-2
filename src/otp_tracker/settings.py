"""Persistent user preferences for OTP Tracker.

The only preference today is the launch view: a desktop window or a browser
(Flet web) view.  It lives in ``data/settings.json`` next to the other runtime
config, is read by the launcher (``run.py`` / ``python src/main.py``) and by the
Settings dialog.

Precedence: environment (``OTP_TRACKER_BROWSER_VIEW``) > file > default
(desktop window).  A missing, corrupt or unwritable file never prevents
startup: the default is used and a warning is logged.
"""

from __future__ import annotations

import json
import logging
import os
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import flet as ft

from .market.config import PROJECT_ROOT

log = logging.getLogger(__name__)

__all__ = [
    "APP_SETTINGS_PATH",
    "DEFAULT_BROWSER_VIEW",
    "ENV_BROWSER_VIEW",
    "AppSettings",
    "launch_view",
    "load_settings",
    "save_settings",
    "settings_path",
]

#: Relative to ``PROJECT_ROOT`` (the repository root).
APP_SETTINGS_PATH = Path("data") / "settings.json"

#: Environment override (same pattern as ``OPTIONS_PROVIDER`` in the provider
#: config); useful for scripts and tests.  The file is the normal source.
ENV_BROWSER_VIEW = "OTP_TRACKER_BROWSER_VIEW"
DEFAULT_BROWSER_VIEW = False

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


@dataclass(frozen=True)
class AppSettings:
    """Immutable user preferences."""

    browser_view: bool = DEFAULT_BROWSER_VIEW


def settings_path(root: str | Path | None = None) -> Path:
    """``<root>/data/settings.json``; ``root=None`` -> ``PROJECT_ROOT``."""
    root_path = Path(root).expanduser().resolve() if root else PROJECT_ROOT
    return root_path / APP_SETTINGS_PATH


def _read_payload(path: Path) -> dict[str, Any]:
    """JSON object or ``{}`` — missing/corrupt/unreadable warns and yields ``{}``."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        log.warning("app settings unreadable (%s); using defaults", type(exc).__name__)
        return {}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        log.warning(
            "app settings are not valid JSON (%s); using defaults",
            exc.__class__.__name__,
        )
        return {}
    if not isinstance(data, dict):
        log.warning("app settings are not a JSON object; using defaults")
        return {}
    return data


def _coerce_bool(value: Any, default: bool) -> bool:
    if isinstance(value, bool):
        return value
    if isinstance(value, str):
        lowered = value.strip().lower()
        if lowered in _TRUE:
            return True
        if lowered in _FALSE:
            return False
    return default


def load_settings(
    root: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> AppSettings:
    """Build settings from env/JSON/defaults.  Never raises for bad input.

    ``env`` replaces the process environment when supplied (tests); the JSON
    file supplies preferences, the env only overrides ``browser_view``.
    """
    payload = _read_payload(settings_path(root))
    browser_view = _coerce_bool(payload.get("browser_view"), DEFAULT_BROWSER_VIEW)
    values = dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
    raw = values.get(ENV_BROWSER_VIEW)
    if raw is not None and raw.strip():
        browser_view = _coerce_bool(raw, browser_view)
    return AppSettings(browser_view=browser_view)


def save_settings(
    settings: AppSettings,
    *,
    root: str | Path | None = None,
) -> bool:
    """Persist settings atomically (``tmp`` + ``os.replace``, mode 0600).

    Unknown JSON keys are preserved (read-modify-write).  Returns ``False``
    (and logs) on any OS error — the UI must not crash because a preference
    could not be written.
    """
    path = settings_path(root)
    payload = _read_payload(path)
    payload["browser_view"] = bool(settings.browser_view)
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("could not write app settings (%s)", type(exc).__name__)
        return False
    return True


def launch_view(settings: AppSettings) -> ft.AppView:
    """Map the preference to the Flet view used by the launcher."""
    return ft.AppView.WEB_BROWSER if settings.browser_view else ft.AppView.FLET_APP


def run_app(
    main: Callable[[ft.Page], None],
    *,
    settings: AppSettings | None = None,
    port: int | None = None,
    host: str | None = None,
) -> None:
    """Run Flet's ``main`` with the launch view selected in Settings.

    The preference only chooses desktop vs browser; ``port``/``host`` default
    to 8550 / loopback and can be overridden for scripts and tests.
    """
    active = settings if settings is not None else load_settings()
    if port is None:
        try:
            port = int(os.environ.get("OTP_TRACKER_PORT", "8550"))
        except ValueError:
            port = 8550
    if host is None:
        host = os.environ.get("OTP_TRACKER_HOST") or None
    ft.run(
        main,
        view=launch_view(active),
        port=port,
        host=host,
    )