"""IB REST adapter: auth, resolution chain, snapshot pre-flight/chunking (§12.2)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from otp_tracker.market import decode
from otp_tracker.market.config import IbConfig
from otp_tracker.market.contracts import ContractCache
from otp_tracker.market.errors import (
    IbConfigError,
    IbContractUnresolved,
    IbGatewayUnreachable,
    IbProtocolError,
    IbRateLimited,
    IbServerError,
    IbSessionRequired,
)
from otp_tracker.market.ib_adapter import IbRestAdapter

FIXTURES = Path(__file__).parent / "fixtures" / "ib"


def load_fixture(name: str):
    return json.loads((FIXTURES / name).read_text(encoding="utf-8"))


def sequence(*items):
    remaining = list(items)

    def _next(_params=None):
        if not remaining:
            raise AssertionError("route called more times than scripted")
        return remaining.pop(0)

    return _next


def boom(exc):
    def _raise(_params=None):
        raise exc

    return _raise


class FakeTransport:
    def __init__(self, get_routes=None, post_routes=None) -> None:
        self.get_routes = dict(get_routes or {})
        self.post_routes = dict(post_routes or {})
        self.calls: list[tuple[str, str, dict]] = []

    def get(self, path, params=None):
        self.calls.append(("GET", path, dict(params or {})))
        return self._respond(self.get_routes, path, params)

    def post(self, path, body=None):
        self.calls.append(("POST", path, dict(body or {})))
        return self._respond(self.post_routes, path, body)

    def _respond(self, routes, path, payload):
        if path not in routes:
            raise AssertionError(f"unexpected call to {path}")
        entry = routes[path]
        return entry(payload) if callable(entry) else entry

    def count(self, method: str, path: str) -> int:
        return sum(1 for m, p, _ in self.calls if m == method and p == path)


def make_adapter(transport: FakeTransport, **config_overrides) -> IbRestAdapter:
    config = IbConfig(**config_overrides)
    return IbRestAdapter(
        config,
        transport=transport,
        cache=ContractCache(None, clock=lambda: 1_700_000_000.0),
        clock=lambda: 1_700_000_000.0,
        sleeper=lambda _seconds: None,
    )


def resolution_routes() -> dict:
    return {
        "/iserver/secdef/search": load_fixture("search_amd.json"),
        "/iserver/secdef/strikes": load_fixture("strikes_amd_jul22.json"),
        "/iserver/secdef/info": load_fixture("info_amd_jul22_85c.json"),
    }


# --------------------------------------------------------------------- auth
def test_auth_status_reads_gateway_flags() -> None:
    transport = FakeTransport(post_routes={"/iserver/auth/status": load_fixture("status_ok.json")})
    status = make_adapter(transport).auth_status()
    assert status.authenticated and status.connected and status.established
    assert status.ready


def test_auth_status_treats_401_as_logged_out() -> None:
    transport = FakeTransport(
        post_routes={"/iserver/auth/status": boom(IbSessionRequired("nope"))}
    )
    status = make_adapter(transport).auth_status()
    assert status.authenticated is False
    assert status.message == "IB session not authenticated"


def test_init_brokerage_session_sends_publish_and_compete() -> None:
    transport = FakeTransport(
        post_routes={
            "/iserver/auth/ssodh/init": {
                "authenticated": True,
                "connected": True,
                "established": True,
                "competing": False,
            }
        }
    )
    adapter = make_adapter(transport, compete=True)
    status = adapter.init_brokerage_session()
    assert status.established is True
    assert transport.calls == [("POST", "/iserver/auth/ssodh/init", {"publish": True, "compete": True})]


def test_keepalive_posts_tickle() -> None:
    transport = FakeTransport(post_routes={"/tickle": {"session": "abc"}})
    make_adapter(transport).keepalive()
    assert transport.count("POST", "/tickle") == 1


# ----------------------------------------------------------------- accounts
def test_accounts_prefers_configured_account() -> None:
    transport = FakeTransport(get_routes={"/iserver/accounts": load_fixture("accounts.json")})
    adapter = make_adapter(transport, account_id="DU9999999")
    assert adapter.accounts() == ["DU9999999", "DU1234567"]


def test_accounts_selects_first_when_unconfigured() -> None:
    transport = FakeTransport(get_routes={"/iserver/accounts": load_fixture("accounts.json")})
    adapter = make_adapter(transport)
    assert adapter.accounts() == ["DU1234567"]
    assert adapter.account_id == "DU1234567"


# ---------------------------------------------------------------- contracts
def test_full_occ_to_conid_chain_and_cache_hit() -> None:
    transport = FakeTransport(get_routes=resolution_routes())
    adapter = make_adapter(transport)

    ref = adapter.resolve_option("AMD220715C00085000")
    assert ref.conid == 730679583
    assert ref.multiplier == 100
    assert ref.underlying_conid == 4391
    assert [path for _, path, _ in transport.calls] == [
        "/iserver/secdef/search",
        "/iserver/secdef/strikes",
        "/iserver/secdef/info",
    ]

    again = adapter.resolve_option("AMD220715C00085000")
    assert again.conid == ref.conid
    assert len(transport.calls) == 3  # cache hit: no new HTTP


def test_info_chain_disambiguates_monthly_from_weekly() -> None:
    transport = FakeTransport(get_routes=resolution_routes())
    ref = make_adapter(transport).resolve_option("AMD220715C00085000")
    assert ref.conid == 730679583  # 20220715, not the 20220722 weekly

    info_call = [call for call in transport.calls if call[1] == "/iserver/secdef/info"][0]
    assert info_call[2]["month"] == "JUL22"
    assert info_call[2]["right"] == "C"
    assert info_call[2]["strike"] == "85"


def test_unlisted_strike_raises_unresolved() -> None:
    routes = resolution_routes()
    routes["/iserver/secdef/info"] = []
    transport = FakeTransport(get_routes=routes)
    with pytest.raises(IbContractUnresolved):
        make_adapter(transport).resolve_option("AMD220715C00123000")


def test_unknown_underlying_raises_unresolved() -> None:
    transport = FakeTransport(get_routes={"/iserver/secdef/search": []})
    with pytest.raises(IbContractUnresolved):
        make_adapter(transport).resolve_underlying("NOPE")


def test_reverse_lookup_reads_multiplier_from_contract_info() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/contract/730679583/info": {
                "conid": "730679583",
                "local_symbol": "AMD   220715C00085000",
                "right": "C",
                "strike": 85,
                "multiplier": "10",
                "underlying_con_id": 4391,
            }
        }
    )
    ref = make_adapter(transport).resolver.describe_contract(730679583)
    assert ref.osi == "AMD220715C00085000"
    assert ref.multiplier == 10
    assert ref.underlying_conid == 4391


# ---------------------------------------------------------------- snapshots
def snapshot_routes() -> dict:
    return {
        "/iserver/accounts": load_fixture("accounts.json"),
        "/iserver/marketdata/snapshot": sequence(
            load_fixture("snapshot_preflight.json"),
            load_fixture("snapshot_data.json"),
            load_fixture("snapshot_data.json"),
            load_fixture("snapshot_data.json"),
        )
    }


def test_snapshot_preflight_is_discarded_then_polled() -> None:
    transport = FakeTransport(get_routes=snapshot_routes())
    adapter = make_adapter(transport)

    quotes = adapter.snapshots([730679583, 733773440], ["31", "7635"])
    assert set(quotes) == {730679583, 733773440}
    assert quotes[730679583].get("7635") == "0.51"
    assert transport.count("GET", "/iserver/accounts") == 1  # accounts pre-flight
    assert transport.count("GET", "/iserver/marketdata/snapshot") == 2

    adapter.snapshots([730679583, 733773440], ["31", "7635"])
    assert transport.count("GET", "/iserver/marketdata/snapshot") == 3  # no repeat pre-flight


def test_snapshot_chunks_at_one_hundred_conids() -> None:
    transport = FakeTransport(get_routes=snapshot_routes())
    adapter = make_adapter(transport)
    conids = list(range(1, 151))

    adapter.snapshots(conids, ["31"])
    calls = [call for call in transport.calls if call[1] == "/iserver/marketdata/snapshot"]
    assert len(calls) == 4  # 2 pre-flights + 2 data calls
    assert [len(call[2]["conids"]) for call in calls] == [100, 100, 50, 50]


def test_more_than_fifty_fields_is_a_config_error() -> None:
    transport = FakeTransport()
    adapter = make_adapter(transport)
    with pytest.raises(IbConfigError):
        adapter.snapshots([1], [str(i) for i in range(51)])


def test_snapshot_error_object_is_a_protocol_error() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/accounts": load_fixture("accounts.json"),
            "/iserver/marketdata/snapshot": {"error": "no bridge"},
        }
    )
    with pytest.raises(IbProtocolError):
        make_adapter(transport).snapshots([1], ["31"])


def test_invalidate_contracts_forces_a_new_chain() -> None:
    transport = FakeTransport(get_routes=resolution_routes())
    adapter = make_adapter(transport)
    adapter.resolve_option("AMD220715C00085000")
    assert len(transport.calls) == 3

    adapter.invalidate_contracts()
    adapter.resolve_option("AMD220715C00085000")
    assert len(transport.calls) == 6  # cache cleared -> chain repeated


# ---------------------------------------------------------------- positions
def test_positions_map_signed_shares() -> None:
    transport = FakeTransport(
        get_routes={"/portfolio/DU1234567/positions/0": load_fixture("positions_du1234567.json")["DU1234567"]}
    )
    positions = make_adapter(transport).positions("DU1234567")
    assert len(positions) == 2
    short = positions[0]
    assert short.conid == 730679583
    assert short.position == -100  # shares, not contracts
    assert short.avg_price == 1.02
    assert short.mark_price == 0.51


# ------------------------------------------------- mocked responses that are not errors


def test_snapshot_normalises_the_full_field_set_into_one_quote_per_conid() -> None:
    transport = FakeTransport(get_routes=snapshot_routes())
    adapter = make_adapter(transport)

    quotes = adapter.snapshots(
        [730679583, 733773440],
        ["31", "7635", "6509", "_updated", "7633", "7638", "84", "86", "85", "88"],
    )

    first, second = quotes[730679583], quotes[733773440]
    assert first.conid == 730679583
    assert first.updated_ms == 1795842000000
    assert first.get("7635") == "0.51"
    assert first.get("31") == "C0.50"  # IB prefix stripped by the decoder, not the adapter
    assert first.get("84") == "0.48"
    assert first.get("86") == "0.54"
    assert first.get("85") == "410"
    assert first.get("88") == "1,300"
    assert first.get("7633") == "41.7%"
    assert first.get("7638") == "1,234"
    assert first.get("6509") == "RpB"

    assert second.conid == 733773440
    assert second.updated_ms == 1795842000000
    assert second.get("7635") == "2.46"
    assert second.get("31") == "2.46"
    assert second.get("6509") == "RpB"


def test_snapshot_skips_rows_that_carry_no_numeric_conid() -> None:
    routes = {
        "/iserver/accounts": load_fixture("accounts.json"),
        "/iserver/marketdata/snapshot": sequence(
            [{"conid": 730679583}],
            [{"conid": "bogus", "7635": "9.99"}, {"conid": 730679583, "7635": "0.51"}],
        ),
    }
    transport = FakeTransport(get_routes=routes)
    adapter = make_adapter(transport)

    quotes = adapter.snapshots([730679583], ["7635"])

    assert set(quotes) == {730679583}
    assert quotes[730679583].get("7635") == "0.51"


# ------------------------------------------------------------------- empty paths
def test_accounts_with_an_empty_account_list_returns_no_accounts() -> None:
    transport = FakeTransport(get_routes={"/iserver/accounts": {"accounts": [], "selectedAccount": None}})
    adapter = make_adapter(transport)

    assert adapter.accounts() == []
    assert adapter.account_id == ""


def test_snapshot_with_an_empty_payload_returns_no_quotes() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/accounts": load_fixture("accounts.json"),
            "/iserver/marketdata/snapshot": [],
        }
    )
    adapter = make_adapter(transport)

    assert adapter.snapshots([730679583], ["31"]) == {}


def test_secdef_search_with_an_empty_payload_reports_unresolved() -> None:
    transport = FakeTransport(get_routes={"/iserver/secdef/search": []})
    with pytest.raises(IbContractUnresolved):
        make_adapter(transport).resolve_option("AMD220715C00085000")


def test_positions_with_an_empty_payload_returns_no_positions() -> None:
    transport = FakeTransport(get_routes={"/portfolio/DU1234567/positions/0": []})
    assert make_adapter(transport).positions("DU1234567") == []


# ------------------------------------------- unauthenticated / session failures
def test_auth_status_surfaces_an_unauthenticated_gateway() -> None:
    transport = FakeTransport(post_routes={"/iserver/auth/status": load_fixture("status_anon.json")})
    status = make_adapter(transport).auth_status()

    assert status.authenticated is False
    assert status.connected is False
    assert status.established is None
    assert status.ready is False


def test_snapshot_propagates_a_session_required_error() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/accounts": load_fixture("accounts.json"),
            "/iserver/marketdata/snapshot": boom(IbSessionRequired("session expired")),
        }
    )
    adapter = make_adapter(transport)

    with pytest.raises(IbSessionRequired):
        adapter.snapshots([730679583], ["31"])


# ------------------------------------------------ rate-limit / server / transport errors
def test_snapshot_propagates_the_rate_limit_error_with_retry_hint() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/accounts": load_fixture("accounts.json"),
            "/iserver/marketdata/snapshot": boom(IbRateLimited("IB rate limit hit", retry_after=30.0)),
        }
    )
    adapter = make_adapter(transport)

    with pytest.raises(IbRateLimited) as excinfo:
        adapter.snapshots([730679583], ["31"])

    assert excinfo.value.code == "IB_RATE_LIMITED"
    assert excinfo.value.retry_after == pytest.approx(30.0)


def test_snapshot_propagates_the_server_error_after_retry() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/accounts": load_fixture("accounts.json"),
            "/iserver/marketdata/snapshot": boom(IbServerError("IB server error (HTTP 502)")),
        }
    )
    adapter = make_adapter(transport)

    with pytest.raises(IbServerError) as excinfo:
        adapter.snapshots([730679583], ["31"])

    assert excinfo.value.code == "IB_SERVER_ERROR"


def test_snapshot_propagates_gateway_unreachable() -> None:
    transport = FakeTransport(
        get_routes={
            "/iserver/accounts": load_fixture("accounts.json"),
            "/iserver/marketdata/snapshot": boom(IbGatewayUnreachable("gateway refused the connection")),
        }
    )
    adapter = make_adapter(transport)

    with pytest.raises(IbGatewayUnreachable):
        adapter.snapshots([730679583], ["31"])


# --------------------------------------------------------------------- stale paths
def test_snapshot_with_a_stale_epoch_decodes_into_a_stale_market_state() -> None:
    from datetime import datetime, timezone

    routes = {
        "/iserver/accounts": load_fixture("accounts.json"),
        "/iserver/marketdata/snapshot": sequence(
            [{"conid": 730679583}],
            [{"conid": 730679583, "_updated": 1795842000000 - 7_200_000, "6509": "R", "7635": "0.51"}],
        ),
    }
    transport = FakeTransport(get_routes=routes)
    adapter = make_adapter(transport)

    quotes = adapter.snapshots([730679583], ["7635", "_updated"])
    market = decode.decode_market_state(
        quotes[730679583],
        multiplier=100,
        source="ib",
        received_at=datetime(2026, 11, 28, 5, 30, tzinfo=timezone.utc),
    )

    assert market.mark == pytest.approx(0.51)
    assert market.state == "LIVE"
    assert (
        decode.is_stale(
            market.as_of,
            market.received_at,
            900.0,
            now=datetime(2026, 11, 28, 8, 0, tzinfo=timezone.utc),
        )
        is True
    )


def test_snapshot_with_a_fresh_epoch_decodes_into_a_fresh_market_state() -> None:
    from datetime import datetime, timezone

    routes = {
        "/iserver/accounts": load_fixture("accounts.json"),
        "/iserver/marketdata/snapshot": sequence(
            [{"conid": 730679583}],
            [{"conid": 730679583, "_updated": 1795842000000 + 60_000, "6509": "R", "7635": "0.51"}],
        ),
    }
    transport = FakeTransport(get_routes=routes)
    adapter = make_adapter(transport)

    quotes = adapter.snapshots([730679583], ["7635", "_updated"])
    market = decode.decode_market_state(
        quotes[730679583],
        multiplier=100,
        source="ib",
        received_at=datetime(2026, 11, 28, 5, 10, 30, tzinfo=timezone.utc),
    )

    assert market.mark == pytest.approx(0.51)
    assert (
        decode.is_stale(
            market.as_of,
            market.received_at,
            900.0,
            now=datetime(2026, 11, 28, 5, 10, 40, tzinfo=timezone.utc),
        )
        is False
    )
