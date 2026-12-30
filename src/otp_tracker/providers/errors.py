"""Provider-agnostic error contract for every options-chain data source.

One exception type (:class:`OptionsProviderError`), one stable ``code``
vocabulary (the ``PROVIDER_*`` table below), a ``provider_id`` attribute and a
sanitised ``detail`` for logs only.  Modelled on :mod:`otp_tracker.market.errors`
but deliberately unrelated to it: providers *map* their upstream exceptions
(:class:`~otp_tracker.market.errors.IbError`, yfinance/curl_cffi failures) into
this contract and never let a raw upstream string reach the UI (§6.2).
"""

from __future__ import annotations

from typing import TYPE_CHECKING

from ..market.errors import redact

if TYPE_CHECKING:  # pragma: no cover - typing only
    from .models import OptionsChain

__all__ = [
    "CODE_INVALID_TICKER",
    "CODE_UNKNOWN_TICKER",
    "CODE_NO_OPTIONS",
    "CODE_UNKNOWN_EXPIRY",
    "CODE_EMPTY_CHAIN",
    "CODE_RATE_LIMITED",
    "CODE_NETWORK",
    "CODE_NOT_AUTHENTICATED",
    "CODE_FORBIDDEN",
    "CODE_PROTOCOL",
    "CODE_UNAVAILABLE",
    "CODE_UNSUPPORTED",
    "CODE_UNKNOWN_PROVIDER",
    "USER_MESSAGES",
    "RETRYABLE_CODES",
    "OptionsProviderError",
]

CODE_INVALID_TICKER = "PROVIDER_INVALID_TICKER"
CODE_UNKNOWN_TICKER = "PROVIDER_UNKNOWN_TICKER"
CODE_NO_OPTIONS = "PROVIDER_NO_OPTIONS"
CODE_UNKNOWN_EXPIRY = "PROVIDER_UNKNOWN_EXPIRY"
CODE_EMPTY_CHAIN = "PROVIDER_EMPTY_CHAIN"
CODE_RATE_LIMITED = "PROVIDER_RATE_LIMITED"
CODE_NETWORK = "PROVIDER_NETWORK"
CODE_NOT_AUTHENTICATED = "PROVIDER_NOT_AUTHENTICATED"
CODE_FORBIDDEN = "PROVIDER_FORBIDDEN"
CODE_PROTOCOL = "PROVIDER_PROTOCOL"
CODE_UNAVAILABLE = "PROVIDER_UNAVAILABLE"
CODE_UNSUPPORTED = "PROVIDER_UNSUPPORTED"
CODE_UNKNOWN_PROVIDER = "PROVIDER_UNKNOWN_ID"

#: Codes whose failures are worth retrying (§6.1); applied automatically when
#: the raiser does not pass an explicit ``retryable``.
RETRYABLE_CODES = frozenset(
    {CODE_EMPTY_CHAIN, CODE_RATE_LIMITED, CODE_NETWORK}
)

#: Frozen default user copy — the UI renders ``exc.user_message`` verbatim.
USER_MESSAGES: dict[str, str] = {
    CODE_INVALID_TICKER: "Enter a ticker symbol (letters, digits, '.', '-' or '^').",
    CODE_UNKNOWN_TICKER: "Ticker not found — it may be unknown or delisted.",
    CODE_NO_OPTIONS: "No listed options for this ticker.",
    CODE_UNKNOWN_EXPIRY: "That expiry is no longer listed — reload the expirations.",
    CODE_EMPTY_CHAIN: "The provider returned an empty chain for this expiry.",
    CODE_RATE_LIMITED: "Rate limited by the data source — wait a moment and retry.",
    CODE_NETWORK: "Network error reaching the data source.",
    CODE_NOT_AUTHENTICATED: (
        "Interactive Brokers session is not logged in — log in to the Client Portal Gateway."
    ),
    CODE_FORBIDDEN: "The data source refused the request (entitlement or account problem).",
    CODE_PROTOCOL: "The data source returned an unexpected response.",
    CODE_UNAVAILABLE: "This data provider is not available in the current configuration.",
    CODE_UNSUPPORTED: "This provider does not support that operation.",
    CODE_UNKNOWN_PROVIDER: "Unknown options data provider.",
}


class OptionsProviderError(Exception):
    """The only exception type the providers and ChainService raise."""

    code: str = "PROVIDER_ERROR"
    retryable: bool = False

    def __init__(
        self,
        message: str,
        *,
        code: str | None = None,
        provider_id: str | None = None,
        retryable: bool | None = None,
        retry_after: float | None = None,
        detail: str | None = None,
        stale: "OptionsChain | None" = None,
    ) -> None:
        self.message = str(message)
        if code:
            self.code = code
        self.provider_id = provider_id
        if retryable is not None:
            self.retryable = bool(retryable)
        else:
            # Retryability is a property of the code table, not of the call site.
            self.retryable = self.code in RETRYABLE_CODES
        self.retry_after = retry_after   # seconds, for RATE_LIMITED / NETWORK
        # Sanitised debug excerpt (credentials stripped, capped at 240 chars);
        # logs only — never rendered in the UI.
        self.detail = redact(detail) if detail else None
        self.stale = stale               # last-known-good chain, if any
        super().__init__(self.message)

    @property
    def user_message(self) -> str:
        """The text the UI renders (stable, no upstream stack traces)."""
        return USER_MESSAGES.get(self.code, self.message)

    def __str__(self) -> str:
        return f"{self.code}: {self.message}"