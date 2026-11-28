"""IBKR connection configuration: precedence, validation and redaction.

Precedence (architecture spec §9.1): process environment > ``.env`` at the
project root > ``data/ib_config.json`` > built-in defaults.  ``load_config``
never prints or returns a secret in a log line; validation failures raise
:class:`~otp_tracker.market.errors.IbConfigError` so ``main.py`` can start the
app in ``mode='off'`` while showing the reason in the IB dialog.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping
from urllib.parse import urlsplit

from .errors import CODE_OAUTH_NOT_IMPLEMENTED, IbConfigError

__all__ = ["IbConfig", "load_config", "parse_env_file", "PROJECT_ROOT"]

#: Repository root (``.../option-dboard-2``); ``config.py`` lives in ``src/otp_tracker/market``.
PROJECT_ROOT = Path(__file__).resolve().parents[3]

_MODES = ("cpgw", "fixture", "off", "oauth2")
_QUOTE_MODES = ("mark", "midpoint", "last")
_TRUE = {"1", "true", "yes", "on"}
_FALSE = {"0", "false", "no", "off", ""}

#: Dataclass field -> environment variable name (JSON config uses the lower-case form).
_ENV_NAMES: dict[str, str] = {
    "mode": "IB_MODE",
    "base_url": "IB_BASE_URL",
    "account_id": "IB_ACCOUNT_ID",
    "ca_cert_path": "IB_CA_CERT_PATH",
    "allow_insecure_localhost": "IB_ALLOW_INSECURE_LOCALHOST",
    "bearer_token": "IB_BEARER_TOKEN",
    "compete": "IB_COMPETE",
    "refresh_seconds": "IB_REFRESH_SECONDS",
    "tickle_seconds": "IB_TICKLE_SECONDS",
    "timeout_seconds": "IB_TIMEOUT_SECONDS",
    "max_conids_per_request": "IB_MAX_CONIDS_PER_REQUEST",
    "max_requests_per_sec": "IB_MAX_REQUESTS_PER_SEC",
    "quote_mode": "IB_QUOTE_MODE",
    "allow_intrinsic_fallback": "IB_ALLOW_INTRINSIC_FALLBACK",
    "stale_after_seconds": "IB_STALE_AFTER_SECONDS",
    "fixture_path": "IB_FIXTURE_PATH",
    "enabled": "IB_ENABLED",
}

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}


def _strip_quotes(value: str) -> str:
    text = value.strip()
    if len(text) >= 2 and text[0] == text[-1] and text[0] in {"'", '"'}:
        return text[1:-1]
    return text


def parse_env_file(path: Path) -> dict[str, str]:
    """Parse a minimal ``KEY=VALUE`` file.

    Supports ``#`` comments, blank lines, an optional ``export`` prefix and
    single/double quoted values.  No interpolation — values are taken verbatim.
    A missing file yields an empty mapping.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return {}
    except OSError:
        return {}

    values: dict[str, str] = {}
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("export "):
            stripped = stripped[len("export ") :].lstrip()
        key, sep, raw = stripped.partition("=")
        if not sep:
            continue
        key = key.strip()
        if not key:
            continue
        values[key] = _strip_quotes(raw)
    return values


def _read_json_config(path: Path) -> dict[str, Any]:
    try:
        text = path.read_text(encoding="utf-8")
    except (FileNotFoundError, IsADirectoryError, PermissionError):
        return {}
    try:
        data = json.loads(text)
    except (json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise IbConfigError(f"{path.name} is not valid JSON ({exc.__class__.__name__})") from exc
    if not isinstance(data, dict):
        raise IbConfigError(f"{path.name} must contain a JSON object")
    return data


def _collect(root: Path, env: Mapping[str, str] | None) -> dict[str, str]:
    """Merge the three configuration sources into one ``ENV_NAME -> str`` map."""
    merged: dict[str, str] = {}

    json_path = root / "data" / "ib_config.json"
    json_config = _read_json_config(json_path)
    for field_name, env_name in _ENV_NAMES.items():
        key = env_name.lower()
        if key in json_config and json_config[key] is not None:
            merged[env_name] = str(json_config[key])

    merged.update(parse_env_file(root / ".env"))
    merged.update(dict(os.environ) if env is None else {str(k): str(v) for k, v in env.items()})
    return merged


def _raw(values: Mapping[str, str], field_name: str) -> str | None:
    value = values.get(_ENV_NAMES[field_name])
    if value is None:
        return None
    value = value.strip()
    return value if value else None


def _as_bool(values: Mapping[str, str], field_name: str, default: bool) -> bool:
    value = _raw(values, field_name)
    if value is None:
        return default
    lowered = value.lower()
    if lowered in _TRUE:
        return True
    if lowered in _FALSE:
        return False
    raise IbConfigError(f"{_ENV_NAMES[field_name]} must be true/false, got {value!r}")


def _as_float(
    values: Mapping[str, str], field_name: str, default: float, low: float, high: float
) -> float:
    value = _raw(values, field_name)
    if value is None:
        return default
    try:
        number = float(value)
    except ValueError as exc:
        raise IbConfigError(f"{_ENV_NAMES[field_name]} must be a number, got {value!r}") from exc
    return min(max(number, low), high)


def _as_int(
    values: Mapping[str, str], field_name: str, default: int, low: int, high: int
) -> int:
    return int(round(_as_float(values, field_name, float(default), float(low), float(high))))


def _is_loopback(host: str | None) -> bool:
    if not host:
        return False
    host = host.strip("[]").lower()
    return host in _LOOPBACK_HOSTS


@dataclass(frozen=True, repr=False)
class IbConfig:
    """Immutable, validated live-data configuration."""

    mode: str = "cpgw"
    base_url: str = "https://localhost:5000/v1/api"
    account_id: str = ""
    ca_cert_path: str = ""
    allow_insecure_localhost: bool = False
    bearer_token: str = field(default="", repr=False)
    compete: bool = False
    refresh_seconds: float = 10.0
    tickle_seconds: float = 60.0
    timeout_seconds: float = 8.0
    max_conids_per_request: int = 100
    max_requests_per_sec: float = 9.0
    quote_mode: str = "mark"
    allow_intrinsic_fallback: bool = True
    stale_after_seconds: float = 0.0
    fixture_path: str = "tests/fixtures/ib/demo.json"
    enabled: bool = True

    # ------------------------------------------------------------------ views
    @property
    def host(self) -> str:
        return urlsplit(self.base_url).hostname or ""

    @property
    def is_loopback(self) -> bool:
        return _is_loopback(self.host)

    @property
    def gateway_login_url(self) -> str:
        parts = urlsplit(self.base_url)
        return f"{parts.scheme}://{parts.netloc}"

    @property
    def tls_mode(self) -> str:
        if self.allow_insecure_localhost:
            return "insecure (localhost only)"
        if self.ca_cert_path:
            return "custom CA"
        return "system trust"

    @property
    def stale_after(self) -> float:
        """Seconds before a quote is considered stale (0 ⇒ 2 × refresh)."""
        return self.stale_after_seconds if self.stale_after_seconds > 0 else 2.0 * self.refresh_seconds

    @property
    def masked_account(self) -> str:
        if not self.account_id:
            return ""
        tail = self.account_id[-4:]
        return f"…{tail}"

    def __repr__(self) -> str:
        """Redacted repr: the bearer token never appears, even as a prefix."""
        token = "***" if self.bearer_token else ""
        return (
            "IbConfig("
            f"mode={self.mode!r}, base_url={self.base_url!r}, account_id={self.masked_account!r}, "
            f"bearer_token={token!r}, compete={self.compete!r}, refresh_seconds={self.refresh_seconds!r}, "
            f"tickle_seconds={self.tickle_seconds!r}, timeout_seconds={self.timeout_seconds!r}, "
            f"max_conids_per_request={self.max_conids_per_request!r}, "
            f"max_requests_per_sec={self.max_requests_per_sec!r}, quote_mode={self.quote_mode!r}, "
            f"allow_intrinsic_fallback={self.allow_intrinsic_fallback!r}, "
            f"stale_after_seconds={self.stale_after_seconds!r}, fixture_path={self.fixture_path!r}, "
            f"enabled={self.enabled!r}, allow_insecure_localhost={self.allow_insecure_localhost!r})"
        )


def load_config(
    env: Mapping[str, str] | None = None, root: str | Path | None = None
) -> IbConfig:
    """Build and validate an :class:`IbConfig` from env/``.env``/JSON/defaults.

    ``env`` replaces the process environment when supplied (tests).  Raises
    :class:`IbConfigError` on any invalid value; never raises for a merely
    unreachable gateway.
    """
    root_path = Path(root).expanduser().resolve() if root else PROJECT_ROOT
    values = _collect(root_path, env)

    mode = (_raw(values, "mode") or "cpgw").lower()
    if mode not in _MODES:
        raise IbConfigError(f"IB_MODE must be one of {', '.join(_MODES)}; got {mode!r}")
    enabled = _as_bool(values, "enabled", True)

    if mode == "oauth2":
        raise IbConfigError(
            "OAuth 2.0 mode is not implemented yet — use CPGW (IB_MODE=cpgw) or fixture mode",
            code=CODE_OAUTH_NOT_IMPLEMENTED,
        )
    if not enabled:
        mode = "off"

    base_url = (_raw(values, "base_url") or "https://localhost:5000/v1/api").rstrip("/")
    parts = urlsplit(base_url)
    if parts.scheme != "https" or not parts.netloc:
        raise IbConfigError(f"IB_BASE_URL must be an https:// URL, got {base_url!r}")

    allow_insecure = _as_bool(values, "allow_insecure_localhost", False)
    if allow_insecure and not _is_loopback(parts.hostname):
        raise IbConfigError(
            "IB_ALLOW_INSECURE_LOCALHOST is only allowed for localhost/127.0.0.1 gateways"
        )

    quote_mode = (_raw(values, "quote_mode") or "mark").lower()
    if quote_mode not in _QUOTE_MODES:
        raise IbConfigError(
            f"IB_QUOTE_MODE must be one of {', '.join(_QUOTE_MODES)}; got {quote_mode!r}"
        )

    ca_cert_path = _raw(values, "ca_cert_path") or ""
    if ca_cert_path:
        candidate = Path(ca_cert_path).expanduser()
        if not candidate.is_absolute():
            candidate = root_path / candidate
        if not candidate.is_file():
            raise IbConfigError(f"IB_CA_CERT_PATH does not point at a file: {candidate}")
        ca_cert_path = str(candidate)

    fixture_raw = _raw(values, "fixture_path") or "tests/fixtures/ib/demo.json"
    fixture = Path(fixture_raw).expanduser()
    if not fixture.is_absolute():
        fixture = root_path / fixture

    return IbConfig(
        mode=mode,
        base_url=base_url,
        account_id=_raw(values, "account_id") or "",
        ca_cert_path=ca_cert_path,
        allow_insecure_localhost=allow_insecure,
        bearer_token=_raw(values, "bearer_token") or "",
        compete=_as_bool(values, "compete", False),
        refresh_seconds=_as_float(values, "refresh_seconds", 10.0, 5.0, 300.0),
        tickle_seconds=_as_float(values, "tickle_seconds", 60.0, 30.0, 120.0),
        timeout_seconds=_as_float(values, "timeout_seconds", 8.0, 2.0, 30.0),
        max_conids_per_request=_as_int(values, "max_conids_per_request", 100, 1, 100),
        max_requests_per_sec=_as_float(values, "max_requests_per_sec", 9.0, 1.0, 10.0),
        quote_mode=quote_mode,
        allow_intrinsic_fallback=_as_bool(values, "allow_intrinsic_fallback", True),
        stale_after_seconds=_as_float(values, "stale_after_seconds", 0.0, 0.0, 3600.0),
        fixture_path=str(fixture),
        enabled=enabled,
    )
