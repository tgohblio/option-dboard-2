"""IBKR error taxonomy, redaction helpers and HTTP-status mapping.

Every failure in :mod:`otp_tracker.market` is expressed as an :class:`IbError`
carrying a *stable* ``code`` (documented in the architecture spec §11), a short
human message and optional transport metadata.  Raw IBKR response bodies never
reach the UI: they are sanitised (bearer tokens stripped, length capped) and
kept only in :attr:`IbError.detail` for debug logging.
"""

from __future__ import annotations

import re
from typing import Iterable

__all__ = [
    "CODE_CONFIG_INVALID",
    "CODE_OAUTH_NOT_IMPLEMENTED",
    "CODE_GATEWAY_UNREACHABLE",
    "CODE_TLS_ERROR",
    "CODE_SESSION_REQUIRED",
    "CODE_FORBIDDEN",
    "CODE_RATE_LIMITED",
    "CODE_SERVER_ERROR",
    "CODE_TIMEOUT",
    "CODE_PROTOCOL_ERROR",
    "CODE_CONTRACT_UNRESOLVED",
    "CODE_NO_SUBSCRIPTION",
    "CODE_PARTIAL_BATCH",
    "CODE_STALE_DATA",
    "IbError",
    "IbConfigError",
    "IbGatewayUnreachable",
    "IbTlsError",
    "IbSessionRequired",
    "IbForbidden",
    "IbRateLimited",
    "IbServerError",
    "IbTimeout",
    "IbProtocolError",
    "IbContractUnresolved",
    "redact",
    "error_from_http",
]

CODE_CONFIG_INVALID = "IB_CONFIG_INVALID"
CODE_OAUTH_NOT_IMPLEMENTED = "OAUTH_NOT_IMPLEMENTED"
CODE_GATEWAY_UNREACHABLE = "IB_GATEWAY_UNREACHABLE"
CODE_TLS_ERROR = "IB_TLS_ERROR"
CODE_SESSION_REQUIRED = "IB_SESSION_REQUIRED"
CODE_FORBIDDEN = "IB_FORBIDDEN"
CODE_RATE_LIMITED = "IB_RATE_LIMITED"
CODE_SERVER_ERROR = "IB_SERVER_ERROR"
CODE_TIMEOUT = "IB_TIMEOUT"
CODE_PROTOCOL_ERROR = "IB_PROTOCOL_ERROR"
CODE_CONTRACT_UNRESOLVED = "IB_CONTRACT_UNRESOLVED"
CODE_NO_SUBSCRIPTION = "IB_NO_SUBSCRIPTION"
CODE_PARTIAL_BATCH = "IB_PARTIAL_BATCH"
CODE_STALE_DATA = "IB_STALE_DATA"

#: Body excerpts are for debug logs only; keep them short and reversible-free.
_DETAIL_LIMIT = 240

_BEARER_RE = re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]+")
_TOKEN_FIELD_RE = re.compile(
    r"(?i)\b(access_token|refresh_token|token|password|secret|session)\b\s*[:=]\s*\"?[^\s,\"}]+"
)


def redact(text: str, secrets: Iterable[str] = ()) -> str:
    """Strip credentials from ``text``.

    Applies three passes: caller-supplied secret values, ``Bearer <token>``
    shapes and ``token=...``/``"password": "..."`` key/value shapes.  The
    result is safe for logs, error messages and UI surfaces.
    """
    if not text:
        return ""
    cleaned = str(text)
    for secret in secrets:
        if secret:
            cleaned = cleaned.replace(secret, "***")
    cleaned = _BEARER_RE.sub("Bearer ***", cleaned)
    cleaned = _TOKEN_FIELD_RE.sub(lambda m: f"{m.group(1)}=***", cleaned)
    if len(cleaned) > _DETAIL_LIMIT:
        cleaned = cleaned[:_DETAIL_LIMIT] + "…"
    return cleaned


class IbError(Exception):
    """Base class for every IBKR failure surfaced by this package."""

    code = "IB_ERROR"
    #: Transport-level HTTP status when the failure came from a response.
    http_status: int | None = None
    #: Seconds the caller should wait before retrying (429 / cooldown).
    retry_after: float | None = None

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        http_status: int | None = None,
        retry_after: float | None = None,
        detail: str | None = None,
    ) -> None:
        self.message = str(message)
        if code:
            self.code = code
        self.http_status = http_status
        self.retry_after = retry_after
        #: Sanitised debug excerpt; never contains a token or a credential URL.
        self.detail = detail
        super().__init__(self.message)

    def __str__(self) -> str:  # pragma: no cover - trivial
        return f"{self.code}: {self.message}"

    def __repr__(self) -> str:  # pragma: no cover - trivial
        return f"{type(self).__name__}(code={self.code!r}, message={self.message!r})"


class IbConfigError(IbError):
    """Bad configuration value; the app still starts, in ``mode='off'``."""

    code = CODE_CONFIG_INVALID


class IbGatewayUnreachable(IbError):
    """Connection refused / DNS failure / tunnel down."""

    code = CODE_GATEWAY_UNREACHABLE


class IbTlsError(IbError):
    """TLS handshake or certificate verification failure."""

    code = CODE_TLS_ERROR


class IbSessionRequired(IbError):
    """HTTP 401 or ``authenticated: false`` — the operator must log in."""

    code = CODE_SESSION_REQUIRED


class IbForbidden(IbError):
    """HTTP 403 — account or entitlement problem.  Never retried."""

    code = CODE_FORBIDDEN


class IbRateLimited(IbError):
    """HTTP 429 — the 10 req/s budget was exceeded."""

    code = CODE_RATE_LIMITED


class IbServerError(IbError):
    """HTTP 5xx after the single retry."""

    code = CODE_SERVER_ERROR


class IbTimeout(IbError):
    """Socket timeout on a request."""

    code = CODE_TIMEOUT


class IbProtocolError(IbError):
    """Non-JSON body or an unexpected response shape."""

    code = CODE_PROTOCOL_ERROR


class IbContractUnresolved(IbError):
    """The OCC -> conid chain failed or returned a mismatching contract."""

    code = CODE_CONTRACT_UNRESOLVED


def error_from_http(
    status: int,
    body: object = "",
    *,
    retry_after: float | None = None,
    secrets: Iterable[str] = (),
) -> IbError:
    """Map an HTTP status + body to the correct :class:`IbError` subclass."""
    detail = redact(body if isinstance(body, str) else str(body), secrets) or None
    if status == 401:
        return IbSessionRequired(
            "IB session not authenticated", http_status=status, detail=detail
        )
    if status == 403:
        return IbForbidden(
            "IB refused the request (account or entitlement)", http_status=status, detail=detail
        )
    if status == 429:
        wait = retry_after if retry_after and retry_after > 0 else 60.0
        return IbRateLimited(
            f"IB rate limit hit — retry in {wait:.0f}s",
            http_status=status,
            retry_after=wait,
            detail=detail,
        )
    if status >= 500:
        return IbServerError(
            f"IB server error (HTTP {status})", http_status=status, detail=detail
        )
    return IbProtocolError(
        f"Unexpected IB response (HTTP {status})", http_status=status, detail=detail
    )
