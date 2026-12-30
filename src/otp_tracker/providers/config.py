"""Provider selection config: precedence, clamping and atomic persistence (§10).

Where the active provider lives:

| Layer        | Where                                        | Notes                                   |
|--------------|----------------------------------------------|-----------------------------------------|
| Process env  | ``OPTIONS_PROVIDER``                         | highest precedence; scripts/tests       |
| Config file  | ``data/options_provider.json``               | written by the UI selector; gitignored  |
| Runtime      | :attr:`ChainService.active_id`               | the single source of truth              |
| Default      | ``"ib"``                                     | preserves today's behaviour             |

Precedence: **env > file > "ib"**.  This module never validates the id against
a registry (it has none); :class:`~otp_tracker.providers.service.ChainService`
resolves unknown ids (§10.3).  A corrupt or unwritable file degrades to
defaults/logs — it never prevents startup, mirroring ``market.config``'s
discipline in ``main._load_market_config``.
"""

from __future__ import annotations

import json
import logging
import math
import os
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping

from ..market.config import PROJECT_ROOT

__all__ = [
    "PROVIDER_CONFIG_PATH",
    "ENV_ACTIVE_PROVIDER",
    "DEFAULT_PROVIDER_ID",
    "ProviderConfig",
    "provider_config_path",
    "load_provider_config",
    "save_active_provider",
]

log = logging.getLogger(__name__)

#: Relative to ``PROJECT_ROOT`` (the repository root).
PROVIDER_CONFIG_PATH = Path("data/options_provider.json")
ENV_ACTIVE_PROVIDER = "OPTIONS_PROVIDER"
DEFAULT_PROVIDER_ID = "ib"

#: Numeric clamp ranges (§10.2); a bad type falls back to the field default.
_RANGES: dict[str, tuple[float, float]] = {
    "yahoo_min_interval_seconds": (0.0, 10.0),
    "yahoo_chain_ttl_seconds": (5.0, 3600.0),
    "yahoo_expirations_ttl_seconds": (5.0, 3600.0),
    "ib_chain_ttl_seconds": (5.0, 3600.0),
    "ib_expirations_ttl_seconds": (5.0, 3600.0),
}

_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}


@dataclass(frozen=True)
class ProviderConfig:
    """Immutable provider tuning + persisted selection (JSON keys mirror fields)."""

    active_provider: str = DEFAULT_PROVIDER_ID
    yahoo_enabled: bool = True
    yahoo_min_interval_seconds: float = 1.0      # 0..10
    yahoo_chain_ttl_seconds: float = 60.0        # 5..3600
    yahoo_expirations_ttl_seconds: float = 900.0  # 5..3600
    ib_chain_ttl_seconds: float = 60.0           # 5..3600
    ib_expirations_ttl_seconds: float = 3600.0   # 5..3600


def provider_config_path(root: str | Path | None = None) -> Path:
    """``<root>/data/options_provider.json``; ``root=None`` -> ``PROJECT_ROOT``."""
    root_path = Path(root).expanduser().resolve() if root else PROJECT_ROOT
    return root_path / PROVIDER_CONFIG_PATH


def _read_payload(path: Path) -> dict[str, Any]:
    """JSON object or ``{}`` — missing/corrupt/unreadable warns and yields ``{}``."""
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return {}
    except (OSError, UnicodeDecodeError) as exc:
        log.warning(
            "options provider config unreadable (%s); using defaults", type(exc).__name__
        )
        return {}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError) as exc:
        log.warning(
            "options provider config is not valid JSON (%s); using defaults",
            exc.__class__.__name__,
        )
        return {}
    if not isinstance(data, dict):
        log.warning("options provider config is not a JSON object; using defaults")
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


def _coerce_float(value: Any, default: float, low: float, high: float) -> float:
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)):
        number = float(value)
    elif isinstance(value, str):
        try:
            number = float(value.strip())
        except ValueError:
            return default
    else:
        return default
    if not math.isfinite(number):
        return default
    return min(max(number, low), high)


def _coerce_provider_id(value: Any, default: str) -> str:
    if isinstance(value, str):
        text = value.strip()
        if text:
            return text
    return default


def load_provider_config(
    env: Mapping[str, str] | None = None, root: str | Path | None = None
) -> ProviderConfig:
    """Build the config from env/JSON/defaults. Never raises for bad input.

    ``env`` replaces the process environment when supplied (tests); the JSON
    file supplies the tuning knobs, the env only overrides ``active_provider``.
    """
    payload = _read_payload(provider_config_path(root))
    values: Mapping[str, str] = (
        dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()}
    )

    active = _coerce_provider_id(payload.get("active_provider"), DEFAULT_PROVIDER_ID)
    env_active = values.get(ENV_ACTIVE_PROVIDER)
    if env_active is not None and env_active.strip():
        active = env_active.strip()  # env wins; no registry validation here (§10.2)

    def clamp(name: str, default: float) -> float:
        low, high = _RANGES[name]
        return _coerce_float(payload.get(name), default, low, high)

    return ProviderConfig(
        active_provider=active,
        yahoo_enabled=_coerce_bool(payload.get("yahoo_enabled"), True),
        yahoo_min_interval_seconds=clamp("yahoo_min_interval_seconds", 1.0),
        yahoo_chain_ttl_seconds=clamp("yahoo_chain_ttl_seconds", 60.0),
        yahoo_expirations_ttl_seconds=clamp("yahoo_expirations_ttl_seconds", 900.0),
        ib_chain_ttl_seconds=clamp("ib_chain_ttl_seconds", 60.0),
        ib_expirations_ttl_seconds=clamp("ib_expirations_ttl_seconds", 3600.0),
    )


def save_active_provider(provider_id: str, *, root: str | Path | None = None) -> bool:
    """Persist the selection atomically (``tmp`` + ``os.replace``, mode 0600).

    Unknown JSON keys are preserved (read-modify-write).  Returns ``False``
    (and logs) on any OS error — the UI must not crash because a preference
    could not be written (§10.2).
    """
    if not isinstance(provider_id, str) or not provider_id.strip():
        log.warning("refusing to persist an empty options provider id")
        return False

    path = provider_config_path(root)
    payload = _read_payload(path)
    payload["active_provider"] = provider_id.strip()
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
        with suppress(OSError):
            os.chmod(tmp, 0o600)
        os.replace(tmp, path)
    except OSError as exc:
        log.warning("could not write options provider config (%s)", type(exc).__name__)
        return False
    return True