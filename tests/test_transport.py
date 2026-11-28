"""Transport: query/headers, token bucket, error mapping, TLS policy (§12.2)."""

from __future__ import annotations

import json
import socket
import ssl
import urllib.error

import pytest

from otp_tracker.market.errors import (
    IbConfigError,
    IbForbidden,
    IbGatewayUnreachable,
    IbProtocolError,
    IbRateLimited,
    IbServerError,
    IbSessionRequired,
    IbTimeout,
    IbTlsError,
)
from otp_tracker.market.transport import (
    HttpTransport,
    build_ssl_context,
    encode_query,
)

BASE = "https://localhost:5000/v1/api"


class FakeResponse:
    def __init__(self, status: int = 200, body: bytes = b"{}", headers=None) -> None:
        self.status = status
        self.body = body
        self.headers = headers or {}
        self.closed = False

    def read(self) -> bytes:
        return self.body

    def close(self) -> None:
        self.closed = True


class FakeOpener:
    def __init__(self, responses) -> None:
        self.responses = list(responses)
        self.requests: list[urllib.request.Request] = []

    def open(self, request, timeout=None):  # noqa: ANN001 - mimics OpenerDirector
        self.requests.append(request)
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item


class FakeClock:
    def __init__(self, start: float = 1000.0) -> None:
        self.now = start
        self.sleeps: list[float] = []

    def __call__(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def _transport(opener, clock=None, **kwargs) -> HttpTransport:
    clock = clock or FakeClock()
    return HttpTransport(BASE, opener=opener, clock=clock, sleeper=clock.sleep, **kwargs)


def _header(request, name: str) -> str | None:
    for key, value in request.header_items():
        if key.lower() == name.lower():
            return value
    return None


def test_encode_query_joins_sequences_with_commas() -> None:
    query = encode_query({"conids": [1, 2, 3], "fields": ["31", "7635"], "skip": None})
    assert query == "conids=1,2,3&fields=31,7635"


def test_get_builds_query_and_default_headers() -> None:
    opener = FakeOpener([FakeResponse(200, b'[{"conid": 1}]')])
    transport = _transport(opener)
    assert transport.get("/iserver/accounts") == [{"conid": 1}]

    request = opener.requests[0]
    assert request.full_url == f"{BASE}/iserver/accounts"
    assert _header(request, "Host") == "localhost:5000"
    assert _header(request, "User-Agent", )
    assert _header(request, "Authorization") is None
    assert transport.has_bearer_token is False


def test_bearer_token_and_post_body_headers() -> None:
    opener = FakeOpener([FakeResponse(200, b'{"ok": true}')])
    transport = _transport(opener, bearer_token="abc123")
    transport.post("/iserver/auth/ssodh/init", {"publish": True, "compete": False})

    request = opener.requests[0]
    assert _header(request, "Authorization") == "Bearer abc123"
    assert _header(request, "Content-Type") == "application/json"
    assert _header(request, "Content-Length") == str(len(request.data))
    assert json.loads(request.data.decode()) == {"publish": True, "compete": False}


def test_snapshot_query_uses_comma_lists() -> None:
    opener = FakeOpener([FakeResponse(200, b"[]")])
    transport = _transport(opener)
    transport.get(
        "/iserver/marketdata/snapshot",
        {"conids": [730679583, 733773440], "fields": ["31", "84", "7635"]},
    )
    url = opener.requests[0].full_url
    assert "conids=730679583,733773440" in url
    assert "fields=31,84,7635" in url


def test_token_bucket_allows_nine_requests_per_second() -> None:
    clock = FakeClock()
    opener = FakeOpener([FakeResponse(200, b"{}") for _ in range(10)])
    transport = _transport(opener, clock=clock, max_requests_per_sec=9)
    for _ in range(10):
        transport.get("/ping")
    assert len(clock.sleeps) == 9
    assert sum(clock.sleeps) == pytest.approx(9 * (1 / 9), abs=1e-9)


def test_401_maps_to_session_required_without_retry() -> None:
    opener = FakeOpener([FakeResponse(401, b'{"error": "no session"}')])
    transport = _transport(opener)
    with pytest.raises(IbSessionRequired) as excinfo:
        transport.post("/iserver/auth/status")
    assert excinfo.value.http_status == 401
    assert len(opener.requests) == 1


def test_403_maps_to_forbidden_without_retry() -> None:
    opener = FakeOpener([FakeResponse(403, b"forbidden")])
    transport = _transport(opener)
    with pytest.raises(IbForbidden):
        transport.get("/portfolio/DU1/positions/0")
    assert len(opener.requests) == 1


def test_429_sets_cooldown_and_blocks_the_next_call() -> None:
    clock = FakeClock()
    opener = FakeOpener(
        [FakeResponse(429, b"slow down", headers={"Retry-After": "7"})]
    )
    transport = _transport(opener, clock=clock)
    with pytest.raises(IbRateLimited) as excinfo:
        transport.get("/iserver/accounts")
    assert excinfo.value.retry_after == 7
    assert transport.cooldown_remaining == pytest.approx(7)

    with pytest.raises(IbRateLimited):
        transport.get("/iserver/accounts")
    assert len(opener.requests) == 1  # second call never reached the network


def test_second_429_within_ten_minutes_trips_the_penalty_box() -> None:
    clock = FakeClock()
    opener = FakeOpener(
        [
            FakeResponse(429, b"", headers={"Retry-After": "1"}),
            FakeResponse(429, b"", headers={"Retry-After": "1"}),
        ]
    )
    transport = _transport(opener, clock=clock)
    with pytest.raises(IbRateLimited):
        transport.get("/iserver/accounts")
    clock.now += 5  # past the first cooldown, still inside the window
    with pytest.raises(IbRateLimited):
        transport.get("/iserver/accounts")
    assert transport.cooldown_remaining == pytest.approx(600)


def test_5xx_is_retried_once() -> None:
    clock = FakeClock()
    opener = FakeOpener(
        [FakeResponse(503, b"unavailable"), FakeResponse(200, b'{"accounts": []}')]
    )
    transport = _transport(opener, clock=clock)
    assert transport.get("/iserver/accounts") == {"accounts": []}
    assert len(opener.requests) == 2
    assert 0.5 in clock.sleeps


def test_500_twice_raises_server_error() -> None:
    clock = FakeClock()
    opener = FakeOpener([FakeResponse(500, b"boom"), FakeResponse(502, b"bad gateway")])
    transport = _transport(opener, clock=clock)
    with pytest.raises(IbServerError):
        transport.get("/iserver/accounts")
    assert len(opener.requests) == 2


def test_timeout_is_retried_once() -> None:
    clock = FakeClock()
    opener = FakeOpener(
        [
            urllib.error.URLError(socket.timeout("slow")),
            FakeResponse(200, b"[]"),
        ]
    )
    transport = _transport(opener, clock=clock)
    assert transport.get("/iserver/accounts") == []
    assert 0.5 in clock.sleeps


def test_connection_refused_maps_to_gateway_unreachable_without_retry() -> None:
    opener = FakeOpener([urllib.error.URLError(ConnectionRefusedError())])
    transport = _transport(opener)
    with pytest.raises(IbGatewayUnreachable):
        transport.get("/iserver/accounts")
    assert len(opener.requests) == 1


def test_ssl_failure_maps_to_tls_error() -> None:
    opener = FakeOpener([urllib.error.URLError(ssl.SSLError("certificate verify failed"))])
    transport = _transport(opener)
    with pytest.raises(IbTlsError):
        transport.get("/iserver/accounts")


def test_non_json_body_maps_to_protocol_error() -> None:
    opener = FakeOpener([FakeResponse(200, b"<html>login</html>")])
    transport = _transport(opener)
    with pytest.raises(IbProtocolError):
        transport.get("/iserver/accounts")


def test_error_detail_redacts_the_bearer_token() -> None:
    opener = FakeOpener(
        [FakeResponse(403, b'{"error": "Bearer abc123 rejected", "token": "abc123"}')]
    )
    transport = _transport(opener, bearer_token="abc123")
    with pytest.raises(IbForbidden) as excinfo:
        transport.get("/iserver/accounts")
    assert "abc123" not in (excinfo.value.detail or "")


def test_build_ssl_context_uses_the_configured_ca() -> None:
    seen: dict[str, object] = {}
    sentinel = object()

    def factory(**kwargs):
        seen.update(kwargs)
        return sentinel

    assert build_ssl_context(BASE, "gateway.pem", context_factory=factory) is sentinel
    assert seen == {"cafile": "gateway.pem"}


def test_build_ssl_context_default_verifies() -> None:
    sentinel = object()
    assert build_ssl_context(BASE, context_factory=lambda **_: sentinel) is sentinel


def test_build_ssl_context_insecure_localhost_is_explicit() -> None:
    context = build_ssl_context(BASE, allow_insecure_localhost=True)
    assert isinstance(context, ssl.SSLContext)
    assert context.verify_mode == ssl.CERT_NONE
    assert context.check_hostname is False


def test_build_ssl_context_refuses_insecure_remote() -> None:
    with pytest.raises(IbConfigError):
        build_ssl_context(
            "https://gateway.example.com/v1/api", allow_insecure_localhost=True
        )
