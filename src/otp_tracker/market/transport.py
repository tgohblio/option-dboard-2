"""The only module in the market package that opens sockets.

Responsibilities, all testable without a network:

* URL/query building (comma-joined list parameters),
* headers, including ``Authorization`` only when a bearer token exists,
* a process-wide token bucket that keeps us at ``<= 9 req/s`` (IB hard limit 10),
* TLS policy (custom CA file / loopback-only insecure escape hatch),
* one retry for timeouts and 5xx, none for 400/401/403/429,
* 429 bookkeeping: first hit pauses for ``Retry-After`` (min 60s), a repeat hit
  within ten minutes trips a ten-minute cooldown,
* JSON decoding with a :class:`IbProtocolError` on malformed bodies.

``opener`` is injectable: pass any object with ``.open(request, timeout=...)``
(or a plain callable) to make transport tests fully offline.
"""

from __future__ import annotations

import json
import logging
import socket
import ssl
import threading
import time
import urllib.error
import urllib.request
from dataclasses import dataclass
from typing import Any, Callable, Mapping
from urllib.parse import quote, urlsplit

from .errors import (
    IbConfigError,
    IbGatewayUnreachable,
    IbProtocolError,
    IbRateLimited,
    IbTimeout,
    IbTlsError,
)
from .errors import error_from_http

__all__ = ["HttpResponse", "HttpTransport", "build_ssl_context", "encode_query"]

_LOOPBACK_HOSTS = {"localhost", "127.0.0.1", "::1"}
_USER_AGENT = "otp-tracker/1.0 (flet; IBKR Web API)"
_RETRY_DELAY = 0.5
_REPEAT_429_WINDOW = 600.0
_REPEAT_429_COOLDOWN = 600.0


def encode_query(params: Mapping[str, Any] | None) -> str:
    """Encode query parameters; sequences become one comma-joined value."""
    if not params:
        return ""
    parts: list[str] = []
    for key, value in params.items():
        if value is None:
            continue
        if isinstance(value, (list, tuple, set, frozenset)):
            value = ",".join(str(item) for item in value)
        parts.append(f"{quote(str(key), safe='')}={quote(str(value), safe=',:.-_')}")
    return "&".join(parts)


def _is_loopback(host: str | None) -> bool:
    return bool(host) and host.strip("[]").lower() in _LOOPBACK_HOSTS


def build_ssl_context(
    base_url: str,
    ca_cert_path: str = "",
    allow_insecure_localhost: bool = False,
    *,
    context_factory: Callable[..., ssl.SSLContext] | None = None,
) -> ssl.SSLContext:
    """Choose the TLS policy for ``base_url``.

    An unverified context is only ever produced for a loopback host and only
    when explicitly allowed; remote hosts always verify.
    """
    host = urlsplit(base_url).hostname
    if allow_insecure_localhost:
        if not _is_loopback(host):
            raise IbConfigError(
                "Refusing an unverified TLS context for a non-localhost gateway"
            )
        context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
        context.check_hostname = False
        context.verify_mode = ssl.CERT_NONE
        logging.getLogger(__name__).warning(
            "TLS verification disabled for localhost gateway %s", host
        )
        return context
    factory = context_factory or ssl.create_default_context
    if ca_cert_path:
        try:
            return factory(cafile=ca_cert_path)
        except (ssl.SSLError, OSError) as exc:
            raise IbTlsError(f"Could not load IB_CA_CERT_PATH ({exc.__class__.__name__})") from exc
    return factory()


@dataclass(frozen=True)
class HttpResponse:
    """Minimal response object the transport and tests share."""

    status: int
    headers: Mapping[str, str]
    body: bytes

    def json(self) -> Any:
        return json.loads(self.body.decode("utf-8")) if self.body else None

    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")


class HttpTransport:
    """Blocking JSON-over-HTTPS client for the Client Portal Gateway."""

    def __init__(
        self,
        base_url: str,
        *,
        timeout: float = 8.0,
        max_requests_per_sec: float = 9.0,
        ca_cert_path: str = "",
        allow_insecure_localhost: bool = False,
        bearer_token: str = "",
        opener: Any | None = None,
        clock: Callable[[], float] = time.monotonic,
        sleeper: Callable[[float], None] = time.sleep,
        context_factory: Callable[..., ssl.SSLContext] | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.timeout = float(timeout)
        self.max_requests_per_sec = max(1.0, min(float(max_requests_per_sec), 10.0))
        self._bearer_token = bearer_token or ""
        self._clock = clock
        self._sleeper = sleeper
        self.log = logger or logging.getLogger(__name__)

        self._min_interval = 1.0 / self.max_requests_per_sec
        self._next_slot = self._clock()
        self._throttle_lock = threading.Lock()

        self._cooldown_until = 0.0
        self._first_429_at: float | None = None

        if opener is not None:
            self._opener = opener
            self._ssl_context: ssl.SSLContext | None = None
        else:
            self._ssl_context = build_ssl_context(
                self.base_url,
                ca_cert_path,
                allow_insecure_localhost,
                context_factory=context_factory,
            )
            self._opener = urllib.request.build_opener(
                urllib.request.HTTPSHandler(context=self._ssl_context)
            )

        parts = urlsplit(self.base_url)
        self._netloc = parts.netloc
        self.host = parts.hostname or ""

    # ------------------------------------------------------------------ public
    @property
    def has_bearer_token(self) -> bool:
        """True when requests will carry an ``Authorization`` header."""
        return bool(self._bearer_token)

    @property
    def cooldown_remaining(self) -> float:
        return max(0.0, self._cooldown_until - self._clock())

    def get(self, path: str, params: Mapping[str, Any] | None = None) -> Any:
        return self.request("GET", path, params=params)

    def post(self, path: str, body: Mapping[str, Any] | None = None) -> Any:
        return self.request("POST", path, body=body)

    def request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None = None,
        body: Mapping[str, Any] | None = None,
    ) -> Any:
        """Perform one logical request, applying the retry/cooldown policy."""
        remaining = self.cooldown_remaining
        if remaining > 0:
            raise IbRateLimited(
                f"IB rate limit cooldown — retry in {remaining:.0f}s", retry_after=remaining
            )

        last_error: Exception | None = None
        for attempt in (0, 1):
            try:
                response = self._execute(method, path, params, body)
            except IbTimeout as exc:
                last_error = exc
                if attempt == 0:
                    self._sleeper(_RETRY_DELAY)
                    continue
                raise
            if response.status >= 500 and attempt == 0:
                last_error = error_from_http(
                    response.status, response.text(), secrets=(self._bearer_token,)
                )
                self._sleeper(_RETRY_DELAY)
                continue
            return self._decode_response(response)
        assert last_error is not None
        raise last_error

    # ------------------------------------------------------------- internals
    def _throttle(self) -> None:
        """Token bucket with capacity one, shared by every caller in-process."""
        with self._throttle_lock:
            now = self._clock()
            wait = self._next_slot - now
            if wait > 0:
                self._sleeper(wait)
                now = self._next_slot
            self._next_slot = max(now, self._next_slot) + self._min_interval

    def _headers(self, *, has_body: bool, body_len: int) -> dict[str, str]:
        headers = {
            "Accept": "application/json",
            "User-Agent": _USER_AGENT,
            "Host": self._netloc,
        }
        if has_body:
            headers["Content-Type"] = "application/json"
            headers["Content-Length"] = str(body_len)
        if self._bearer_token:
            headers["Authorization"] = f"Bearer {self._bearer_token}"
        return headers

    def _build_request(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        body: Mapping[str, Any] | None,
    ) -> urllib.request.Request:
        url = self.base_url + "/" + str(path).lstrip("/")
        query = encode_query(params)
        if query:
            url = f"{url}?{query}"
        payload: bytes | None = None
        if body is not None:
            payload = json.dumps(body).encode("utf-8")
        headers = self._headers(has_body=payload is not None, body_len=len(payload or b""))
        return urllib.request.Request(url, data=payload, headers=headers, method=method.upper())

    def _open(self, request: urllib.request.Request) -> Any:
        opener = self._opener
        if hasattr(opener, "open"):
            return opener.open(request, timeout=self.timeout)
        return opener(request, timeout=self.timeout)

    def _execute(
        self,
        method: str,
        path: str,
        params: Mapping[str, Any] | None,
        body: Mapping[str, Any] | None,
    ) -> HttpResponse:
        request = self._build_request(method, path, params, body)
        self._throttle()
        try:
            response = self._open(request)
        except urllib.error.HTTPError as exc:
            raw = b""
            try:
                raw = exc.read()
            except Exception:  # noqa: BLE001 - body may already be consumed
                raw = b""
            return HttpResponse(int(exc.code), dict(exc.headers or {}), raw)
        except urllib.error.URLError as exc:
            raise self._map_url_error(exc) from exc
        except (TimeoutError, socket.timeout) as exc:
            raise IbTimeout("IB request timed out") from exc
        except ssl.SSLError as exc:
            raise IbTlsError(
                "TLS handshake failed — is the gateway certificate trusted? (IB_CA_CERT_PATH)"
            ) from exc
        except OSError as exc:
            raise IbGatewayUnreachable(f"IB gateway unreachable ({exc.__class__.__name__})") from exc

        status = getattr(response, "status", None) or getattr(response, "code", None) or 200
        headers = dict(getattr(response, "headers", {}) or {})
        try:
            raw = response.read()
        finally:
            close = getattr(response, "close", None)
            if callable(close):
                try:
                    close()
                except Exception:  # noqa: BLE001 - close must never mask a result
                    pass
        return HttpResponse(int(status), headers, raw or b"")

    def _map_url_error(self, exc: urllib.error.URLError) -> Exception:
        reason = getattr(exc, "reason", exc)
        if isinstance(reason, ssl.SSLError) or isinstance(reason, ssl.CertificateError):
            return IbTlsError(
                "TLS verification failed — trust the gateway CA via IB_CA_CERT_PATH "
                "(IB_ALLOW_INSECURE_LOCALHOST=true is a localhost-only last resort)"
            )
        if isinstance(reason, (TimeoutError, socket.timeout)):
            return IbTimeout("IB request timed out")
        return IbGatewayUnreachable(f"IB gateway unreachable at {self.host or 'gateway'}")

    def _decode_response(self, response: HttpResponse) -> Any:
        if 200 <= response.status < 300:
            if not response.body:
                return None
            try:
                return json.loads(response.body.decode("utf-8"))
            except (json.JSONDecodeError, UnicodeDecodeError) as exc:
                raise IbProtocolError(
                    "IB returned a non-JSON response",
                    detail=response.text()[:240],
                ) from exc

        retry_after = self._parse_retry_after(response.headers)
        if response.status == 429:
            self._note_rate_limit(retry_after)
        raise error_from_http(
            response.status,
            response.text(),
            retry_after=retry_after,
            secrets=(self._bearer_token,),
        )

    @staticmethod
    def _parse_retry_after(headers: Mapping[str, str]) -> float | None:
        for key, value in headers.items():
            if str(key).lower() == "retry-after":
                try:
                    return max(0.0, float(str(value).strip()))
                except (TypeError, ValueError):
                    return None
        return None

    def _note_rate_limit(self, retry_after: float | None) -> None:
        now = self._clock()
        if self._first_429_at is None or now - self._first_429_at > _REPEAT_429_WINDOW:
            self._first_429_at = now
            wait = retry_after if retry_after and retry_after > 0 else 60.0
        else:
            # Second 429 inside the window: IB's documented ten-minute penalty box.
            wait = _REPEAT_429_COOLDOWN
        self._cooldown_until = max(self._cooldown_until, now + wait)
        self.log.warning("IB rate limit hit; cooling down for %.0fs", wait)
