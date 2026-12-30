"""Provider selection config: precedence, clamping, persistence (§10, §13.1).

Every test runs against a ``tmp_path`` root so the repo's own
``data/options_provider.json`` is never read or written.
"""

from __future__ import annotations

import json
import stat
from pathlib import Path

import pytest

from otp_tracker.market.config import PROJECT_ROOT
from otp_tracker.providers.config import (
    DEFAULT_PROVIDER_ID,
    ENV_ACTIVE_PROVIDER,
    PROVIDER_CONFIG_PATH,
    ProviderConfig,
    load_provider_config,
    provider_config_path,
    save_active_provider,
)


def write_config(root: Path, payload: dict | str) -> Path:
    path = provider_config_path(root)
    path.parent.mkdir(parents=True, exist_ok=True)
    text = payload if isinstance(payload, str) else json.dumps(payload)
    path.write_text(text, encoding="utf-8")
    return path


# --------------------------------------------------------------------- defaults
def test_defaults_without_file_or_env(tmp_path: Path) -> None:
    config = load_provider_config(env={}, root=tmp_path)
    assert config == ProviderConfig()
    assert config.active_provider == DEFAULT_PROVIDER_ID == "ib"
    assert config.yahoo_enabled is True
    assert config.yahoo_min_interval_seconds == 1.0
    assert config.yahoo_chain_ttl_seconds == 60.0
    assert config.yahoo_expirations_ttl_seconds == 900.0
    assert config.ib_chain_ttl_seconds == 60.0
    assert config.ib_expirations_ttl_seconds == 3600.0


def test_provider_config_path_anchors_at_project_root() -> None:
    assert provider_config_path() == PROJECT_ROOT / PROVIDER_CONFIG_PATH
    assert provider_config_path("/somewhere") == Path("/somewhere/data/options_provider.json")


# ------------------------------------------------------------------- file values
def test_file_values_are_loaded_and_typed(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        {
            "active_provider": "yahoo",
            "yahoo_enabled": False,
            "yahoo_min_interval_seconds": 2.5,
            "yahoo_chain_ttl_seconds": "120",
            "ib_chain_ttl_seconds": 30,
        },
    )
    config = load_provider_config(env={}, root=tmp_path)
    assert config.active_provider == "yahoo"
    assert config.yahoo_enabled is False
    assert config.yahoo_min_interval_seconds == 2.5
    assert config.yahoo_chain_ttl_seconds == 120.0  # numeric string accepted
    assert config.ib_chain_ttl_seconds == 30.0
    # Untouched fields keep their defaults.
    assert config.yahoo_expirations_ttl_seconds == 900.0
    assert config.ib_expirations_ttl_seconds == 3600.0


@pytest.mark.parametrize("raw", ["false", "0", "no", "off", ""])
def test_yahoo_enabled_parses_falsey_strings(tmp_path: Path, raw: str) -> None:
    write_config(tmp_path, {"yahoo_enabled": raw})
    assert load_provider_config(env={}, root=tmp_path).yahoo_enabled is False


@pytest.mark.parametrize("raw", ["true", "1", "yes", "on"])
def test_yahoo_enabled_parses_truthy_strings(tmp_path: Path, raw: str) -> None:
    write_config(tmp_path, {"yahoo_enabled": raw})
    assert load_provider_config(env={}, root=tmp_path).yahoo_enabled is True


# ------------------------------------------------------- env beats file > default
def test_env_overrides_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    write_config(tmp_path, {"active_provider": "yahoo"})
    monkeypatch.setenv(ENV_ACTIVE_PROVIDER, "ib")
    config = load_provider_config(root=tmp_path)  # env=None -> process env
    assert config.active_provider == "ib"


def test_explicit_env_mapping_wins_over_file(tmp_path: Path) -> None:
    write_config(tmp_path, {"active_provider": "yahoo"})
    config = load_provider_config(env={ENV_ACTIVE_PROVIDER: " ib "}, root=tmp_path)
    assert config.active_provider == "ib"  # stripped


def test_blank_env_falls_back_to_file(tmp_path: Path) -> None:
    write_config(tmp_path, {"active_provider": "yahoo"})
    config = load_provider_config(env={ENV_ACTIVE_PROVIDER: "   "}, root=tmp_path)
    assert config.active_provider == "yahoo"


def test_file_value_used_when_no_env(tmp_path: Path) -> None:
    write_config(tmp_path, {"active_provider": "yahoo"})
    config = load_provider_config(env={}, root=tmp_path)
    assert config.active_provider == "yahoo"


# ------------------------------------------------------------- corrupt handling
def test_corrupt_json_degrades_to_defaults_without_raising(tmp_path: Path) -> None:
    write_config(tmp_path, "{not json at all")
    config = load_provider_config(env={}, root=tmp_path)
    assert config == ProviderConfig()


def test_non_object_json_degrades_to_defaults(tmp_path: Path) -> None:
    write_config(tmp_path, "[1, 2, 3]")
    assert load_provider_config(env={}, root=tmp_path) == ProviderConfig()


def test_wrong_typed_fields_fall_back_to_defaults(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        {
            "active_provider": 42,
            "yahoo_enabled": 7,
            "yahoo_chain_ttl_seconds": "soon",
            "ib_chain_ttl_seconds": None,
            "yahoo_min_interval_seconds": True,
        },
    )
    config = load_provider_config(env={}, root=tmp_path)
    assert config.active_provider == DEFAULT_PROVIDER_ID
    assert config.yahoo_enabled is True
    assert config.yahoo_chain_ttl_seconds == 60.0
    assert config.ib_chain_ttl_seconds == 60.0
    assert config.yahoo_min_interval_seconds == 1.0  # bool is not a number here


# -------------------------------------------------------------------- clamping
def test_numeric_fields_are_clamped_to_ranges(tmp_path: Path) -> None:
    write_config(
        tmp_path,
        {
            "yahoo_min_interval_seconds": 99.0,
            "yahoo_chain_ttl_seconds": 0.1,
            "yahoo_expirations_ttl_seconds": -5,
            "ib_chain_ttl_seconds": 1e9,
            "ib_expirations_ttl_seconds": 3.0,
        },
    )
    config = load_provider_config(env={}, root=tmp_path)
    assert config.yahoo_min_interval_seconds == 10.0
    assert config.yahoo_chain_ttl_seconds == 5.0
    assert config.yahoo_expirations_ttl_seconds == 5.0
    assert config.ib_chain_ttl_seconds == 3600.0
    assert config.ib_expirations_ttl_seconds == 5.0


def test_nan_and_inf_fall_back_to_defaults(tmp_path: Path) -> None:
    # JSON has no NaN literal; feed Python-side coercion directly instead.
    from otp_tracker.providers import config as config_mod

    assert config_mod._coerce_float(float("nan"), 60.0, 5.0, 3600.0) == 60.0
    assert config_mod._coerce_float(float("inf"), 60.0, 5.0, 3600.0) == 60.0

    path = provider_config_path(tmp_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text('{"ib_chain_ttl_seconds": "nan"}', encoding="utf-8")
    assert load_provider_config(env={}, root=tmp_path).ib_chain_ttl_seconds == 60.0


# ------------------------------------------------------------------- persistence
def test_save_round_trip(tmp_path: Path) -> None:
    assert save_active_provider("yahoo", root=tmp_path) is True
    path = provider_config_path(tmp_path)
    assert path.is_file()
    assert json.loads(path.read_text(encoding="utf-8"))["active_provider"] == "yahoo"
    assert load_provider_config(env={}, root=tmp_path).active_provider == "yahoo"

    assert save_active_provider("ib", root=tmp_path) is True
    assert load_provider_config(env={}, root=tmp_path).active_provider == "ib"


def test_save_preserves_unknown_keys(tmp_path: Path) -> None:
    write_config(tmp_path, {"active_provider": "ib", "future_knob": {"a": 1}})
    assert save_active_provider("yahoo", root=tmp_path) is True
    payload = json.loads(provider_config_path(tmp_path).read_text(encoding="utf-8"))
    assert payload["active_provider"] == "yahoo"
    assert payload["future_knob"] == {"a": 1}


def test_save_is_atomic_and_private(tmp_path: Path) -> None:
    save_active_provider("yahoo", root=tmp_path)
    path = provider_config_path(tmp_path)
    mode = stat.S_IMODE(path.stat().st_mode)
    assert mode & 0o077 == 0  # group/other bits cleared (0600)
    assert not path.with_name(path.name + ".tmp").exists()


def test_save_creates_the_data_directory(tmp_path: Path) -> None:
    nested = tmp_path / "deep" / "root"
    assert save_active_provider("yahoo", root=nested) is True
    assert provider_config_path(nested).is_file()


@pytest.mark.parametrize("bad_id", ["", "   ", None, 42])
def test_save_refuses_bad_ids_without_touching_disk(tmp_path: Path, bad_id) -> None:
    assert save_active_provider(bad_id, root=tmp_path) is False
    assert not provider_config_path(tmp_path).exists()


def test_unwritable_root_returns_false_and_never_raises(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("I am a file, not a directory", encoding="utf-8")
    # <file>/data/... cannot be created under a plain file.
    assert save_active_provider("yahoo", root=blocker) is False


def test_load_survives_unreadable_root(tmp_path: Path) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("x", encoding="utf-8")
    config = load_provider_config(env={}, root=blocker)
    assert config == ProviderConfig()


# ------------------------------------------------------------ registry-free rule
def test_load_does_not_validate_ids_against_any_registry(tmp_path: Path) -> None:
    write_config(tmp_path, {"active_provider": "some-future-provider"})
    config = load_provider_config(env={}, root=tmp_path)
    # Resolution/fallback is ChainService's job (§10.3), not this module's.
    assert config.active_provider == "some-future-provider"