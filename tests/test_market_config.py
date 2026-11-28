"""Config precedence, validation and redaction (architecture spec §9, §12.2)."""

from __future__ import annotations

import json

import pytest

from otp_tracker.market.config import IbConfig, load_config, parse_env_file
from otp_tracker.market.errors import CODE_OAUTH_NOT_IMPLEMENTED, IbConfigError


def _write_json(root, payload) -> None:
    path = root / "data" / "ib_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")


def test_defaults() -> None:
    config = load_config(env={})
    assert config.mode == "cpgw"
    assert config.base_url == "https://localhost:5000/v1/api"
    assert config.refresh_seconds == 10.0
    assert config.max_requests_per_sec == 9.0
    assert config.quote_mode == "mark"
    assert config.stale_after == 20.0  # 2 × refresh
    assert config.gateway_login_url == "https://localhost:5000"


def test_precedence_env_over_dotenv_over_json(tmp_path) -> None:
    (tmp_path / ".env").write_text("IB_REFRESH_SECONDS=20\nIB_QUOTE_MODE=midpoint\n", encoding="utf-8")
    _write_json(
        tmp_path,
        {"ib_refresh_seconds": 30, "ib_quote_mode": "last", "ib_mode": "fixture"},
    )

    from_json = load_config(env={}, root=tmp_path)
    assert from_json.refresh_seconds == 20.0  # .env beats JSON
    assert from_json.quote_mode == "midpoint"
    assert from_json.mode == "fixture"  # JSON value survives when env/.env are silent

    from_env = load_config(env={"IB_REFRESH_SECONDS": "45"}, root=tmp_path)
    assert from_env.refresh_seconds == 45.0


def test_clamps_out_of_range_numbers() -> None:
    low = load_config(env={"IB_REFRESH_SECONDS": "1", "IB_TIMEOUT_SECONDS": "0.1"})
    assert low.refresh_seconds == 5.0
    assert low.timeout_seconds == 2.0

    high = load_config(
        env={"IB_REFRESH_SECONDS": "999", "IB_MAX_CONIDS_PER_REQUEST": "500"}
    )
    assert high.refresh_seconds == 300.0
    assert high.max_conids_per_request == 100
    assert high.max_requests_per_sec == 9.0


def test_refresh_seconds_cannot_exceed_ib_rate_limit() -> None:
    config = load_config(env={"IB_MAX_REQUESTS_PER_SEC": "25"})
    assert config.max_requests_per_sec == 10.0


def test_insecure_tls_only_for_loopback() -> None:
    local = load_config(
        env={"IB_ALLOW_INSECURE_LOCALHOST": "true", "IB_BASE_URL": "https://127.0.0.1:5000/v1/api"}
    )
    assert local.allow_insecure_localhost is True
    assert local.tls_mode.startswith("insecure")

    with pytest.raises(IbConfigError):
        load_config(
            env={
                "IB_ALLOW_INSECURE_LOCALHOST": "true",
                "IB_BASE_URL": "https://gateway.example.com/v1/api",
            }
        )


def test_base_url_must_be_https() -> None:
    with pytest.raises(IbConfigError):
        load_config(env={"IB_BASE_URL": "http://localhost:5000/v1/api"})
    with pytest.raises(IbConfigError):
        load_config(env={"IB_BASE_URL": "not-a-url"})


def test_bad_mode_and_quote_mode_raise() -> None:
    with pytest.raises(IbConfigError):
        load_config(env={"IB_MODE": "realtime"})
    with pytest.raises(IbConfigError):
        load_config(env={"IB_QUOTE_MODE": "vwap"})


def test_oauth2_reports_not_implemented() -> None:
    with pytest.raises(IbConfigError) as excinfo:
        load_config(env={"IB_MODE": "oauth2"})
    assert excinfo.value.code == CODE_OAUTH_NOT_IMPLEMENTED


def test_disabled_flag_forces_off_mode() -> None:
    config = load_config(env={"IB_ENABLED": "false", "IB_MODE": "cpgw"})
    assert config.mode == "off"
    assert config.enabled is False


def test_bearer_token_is_redacted_in_repr() -> None:
    config = load_config(env={"IB_BEARER_TOKEN": "super-secret-token"})
    rendered = repr(config)
    assert "super-secret-token" not in rendered
    assert "bearer_token='***'" in rendered
    assert config.bearer_token == "super-secret-token"


def test_ca_cert_path_must_exist(tmp_path) -> None:
    with pytest.raises(IbConfigError):
        load_config(env={"IB_CA_CERT_PATH": "missing.pem"}, root=tmp_path)

    pem = tmp_path / "gateway.pem"
    pem.write_text("-----BEGIN CERTIFICATE-----\n", encoding="utf-8")
    config = load_config(env={"IB_CA_CERT_PATH": "gateway.pem"}, root=tmp_path)
    assert config.ca_cert_path == str(pem)
    assert config.tls_mode == "custom CA"


def test_fixture_path_is_absolute_under_root(tmp_path) -> None:
    config = load_config(env={"IB_MODE": "fixture"}, root=tmp_path)
    assert config.fixture_path == str(tmp_path / "tests" / "fixtures" / "ib" / "demo.json")


def test_parse_env_file_handles_comments_quotes_and_export(tmp_path) -> None:
    path = tmp_path / ".env"
    path.write_text(
        "# comment\n"
        "IB_MODE=fixture\n"
        "export IB_QUOTE_MODE='midpoint'\n"
        '\n'
        'IB_BASE_URL="https://localhost:5000/v1/api"\n'
        "IGNORED_LINE\n",
        encoding="utf-8",
    )
    values = parse_env_file(path)
    assert values == {
        "IB_MODE": "fixture",
        "IB_QUOTE_MODE": "midpoint",
        "IB_BASE_URL": "https://localhost:5000/v1/api",
    }
    assert parse_env_file(tmp_path / "nope.env") == {}


def test_invalid_json_config_raises(tmp_path) -> None:
    path = tmp_path / "data" / "ib_config.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("{not json", encoding="utf-8")
    with pytest.raises(IbConfigError):
        load_config(env={}, root=tmp_path)


def test_masked_account_and_defaults() -> None:
    config = load_config(env={"IB_ACCOUNT_ID": "DU1234567"})
    assert config.masked_account == "…4567"
    assert IbConfig().mode == "cpgw"
