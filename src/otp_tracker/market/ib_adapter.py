"""IBKR REST adapter: auth, accounts, contract resolution, snapshots, positions.

Synchronous by design (the service runs it in worker threads).  Every hard IB
constraint is encoded here so the service cannot forget one:

* ``/iserver/accounts`` runs before the first snapshot (explicit call, plus the
  adapter remembers the account),
* snapshots are chunked to ``IB_MAX_CONIDS_PER_REQUEST`` (hard cap 100) with
  120 ms spacing, and a first call per ``(conid, field-set)`` is a discarded
  pre-flight,
* more than 50 fields raises :class:`IbConfigError` rather than a 4xx from IB.
"""

from __future__ import annotations

import logging
import time
from pathlib import Path
from typing import Any, Mapping, Sequence
from urllib.parse import quote

from .config import PROJECT_ROOT, IbConfig
from .contracts import ContractCache, ContractResolver
from .errors import IbConfigError, IbProtocolError
from .port import AuthStatus, ContractRef, RawPosition, RawQuote
from .transport import HttpTransport

__all__ = ["IbRestAdapter", "DEFAULT_CACHE_PATH", "MAX_SNAPSHOT_FIELDS"]

DEFAULT_CACHE_PATH = PROJECT_ROOT / "data" / "ib_contract_cache.json"
MAX_SNAPSHOT_FIELDS = 50
CHUNK_SPACING_SECONDS = 0.12


class IbRestAdapter:
    """``MarketDataPort`` implementation over the Client Portal Gateway."""

    source_name = "ib"

    def __init__(
        self,
        config: IbConfig,
        *,
        transport: Any | None = None,
        resolver: ContractResolver | None = None,
        cache: ContractCache | None = None,
        cache_path: str | Path | None = None,
        clock: Any = time.time,
        sleeper: Any = time.sleep,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.log = logger or logging.getLogger(__name__)
        self._clock = clock
        self._sleeper = sleeper
        self.transport = transport or HttpTransport(
            config.base_url,
            timeout=config.timeout_seconds,
            max_requests_per_sec=config.max_requests_per_sec,
            ca_cert_path=config.ca_cert_path,
            allow_insecure_localhost=config.allow_insecure_localhost,
            bearer_token=config.bearer_token,
            logger=self.log,
        )
        if resolver is None:
            if cache is None:
                path = Path(cache_path) if cache_path else DEFAULT_CACHE_PATH
                cache = ContractCache(path, clock=clock, logger=self.log)
            resolver = ContractResolver(self.transport, cache, clock=clock, logger=self.log)
        self.resolver = resolver
        self._selected_account: str | None = None
        self._accounts_loaded = False
        #: ``(conid, "f1,f2,...")`` pairs whose pre-flight discarded call is done.
        self._preflighted: set[tuple[int, str]] = set()

    # ------------------------------------------------------------------- auth
    def auth_status(self) -> AuthStatus:
        try:
            data = self.transport.post("/iserver/auth/status")
        except Exception as exc:  # noqa: BLE001 - 401 is a normal "not logged in"
            from .errors import IbSessionRequired

            if isinstance(exc, IbSessionRequired):
                return AuthStatus(
                    authenticated=False, connected=False, message="IB session not authenticated"
                )
            raise
        if not isinstance(data, Mapping):
            raise IbProtocolError("auth/status returned an unexpected shape")
        return AuthStatus(
            authenticated=bool(data.get("authenticated")),
            connected=bool(data.get("connected")),
            established=bool(data["established"]) if "established" in data else None,
            competing=bool(data.get("competing")),
            message=str(data.get("message") or data.get("fail") or "") or None,
        )

    def init_brokerage_session(self) -> AuthStatus:
        data = self.transport.post(
            "/iserver/auth/ssodh/init",
            {"publish": True, "compete": bool(self.config.compete)},
        )
        if not isinstance(data, Mapping):
            raise IbProtocolError("ssodh/init returned an unexpected shape")
        return AuthStatus(
            authenticated=bool(data.get("authenticated", True)),
            connected=bool(data.get("connected", True)),
            established=bool(data["established"]) if "established" in data else None,
            competing=bool(data.get("competing")),
            message=str(data.get("message") or data.get("fail") or "") or None,
        )

    def keepalive(self) -> None:
        self.transport.post("/tickle")

    # --------------------------------------------------------------- accounts
    def accounts(self) -> list[str]:
        data = self.transport.get("/iserver/accounts")
        if isinstance(data, Mapping):
            raw = data.get("accounts") or []
            selected = data.get("selectedAccount")
            if selected:
                self._selected_account = str(selected)
        elif isinstance(data, list):  # some gateway builds return a bare list
            raw = data
        else:
            raise IbProtocolError("iserver/accounts returned an unexpected shape")

        accounts = [str(item) for item in raw if item]
        self._accounts_loaded = True
        if not self._selected_account and accounts:
            self._selected_account = accounts[0]
        if self.config.account_id:
            if accounts and self.config.account_id not in accounts:
                self.log.warning(
                    "IB_ACCOUNT_ID %s is not in the gateway account list",
                    self.config.masked_account,
                )
            return [self.config.account_id] + [a for a in accounts if a != self.config.account_id]
        if len(accounts) > 1:
            self.log.warning(
                "Gateway exposes %d accounts; using the selected one (%s)",
                len(accounts),
                self._selected_account,
            )
        return accounts

    @property
    def account_id(self) -> str:
        return self.config.account_id or self._selected_account or ""

    def positions(self, account_id: str) -> list[RawPosition]:
        account = account_id or self.account_id
        if not account:
            raise IbConfigError("An IB account id is required to read positions")
        data = self.transport.get(f"/portfolio/{quote(account, safe='')}/positions/0")
        if not isinstance(data, list):
            raise IbProtocolError("positions returned an unexpected shape")
        result: list[RawPosition] = []
        for row in data:
            if not isinstance(row, Mapping):
                continue
            conid = _to_int(row.get("conid"))
            if conid is None:
                continue
            result.append(
                RawPosition(
                    conid=conid,
                    symbol=str(row.get("contractDesc") or row.get("symbol") or ""),
                    position=_to_float(row.get("position")) or 0.0,
                    avg_price=_to_float(row.get("avgPrice")),
                    mark_price=_to_float(row.get("mktPrice")),
                    sec_type=str(row.get("assetClass") or row.get("secType") or "OPT"),
                    currency=str(row.get("currency") or "USD"),
                )
            )
        return result

    # -------------------------------------------------------------- contracts
    def resolve_option(self, osi: str) -> ContractRef:
        return self.resolver.resolve_option(osi)

    def resolve_underlying(self, ticker: str) -> ContractRef:
        return self.resolver.resolve_underlying(ticker)

    def invalidate_contracts(self) -> None:
        self.resolver.invalidate()
        self._preflighted.clear()

    # --------------------------------------------------------------- snapshots
    def snapshots(
        self, conids: Sequence[int], fields: Sequence[str]
    ) -> Mapping[int, RawQuote]:
        """Fetch quotes for ``conids``, handling pre-flight and chunking."""
        field_list = [str(f) for f in fields]
        if not field_list:
            raise IbConfigError("A snapshot needs at least one field")
        if len(field_list) > MAX_SNAPSHOT_FIELDS:
            raise IbConfigError(
                f"IB allows at most {MAX_SNAPSHOT_FIELDS} snapshot fields; got {len(field_list)}"
            )
        unique = list(dict.fromkeys(int(conid) for conid in conids))
        if not unique:
            return {}

        if not self._accounts_loaded:
            # IB requires /iserver/accounts before the first market-data call.
            self.accounts()

        chunk_size = max(1, min(int(self.config.max_conids_per_request), 100))
        chunks = [unique[i : i + chunk_size] for i in range(0, len(unique), chunk_size)]
        fields_key = ",".join(field_list)
        quotes: dict[int, RawQuote] = {}

        for index, chunk in enumerate(chunks):
            if index:
                self._sleeper(CHUNK_SPACING_SECONDS)
            if any((conid, fields_key) not in self._preflighted for conid in chunk):
                # Pre-flight returns only conids; the payload is unusable.
                self._snapshot_call(chunk, field_list)
                for conid in chunk:
                    self._preflighted.add((conid, fields_key))
            for row in self._snapshot_call(chunk, field_list):
                conid = _to_int(row.get("conid"))
                if conid is None:
                    continue
                quotes[conid] = RawQuote(conid=conid, fields=dict(row))
        return quotes

    def clear_preflight(self) -> None:
        """Force the next snapshot call per conid to pre-flight again."""
        self._preflighted.clear()

    def _snapshot_call(self, chunk: Sequence[int], fields: Sequence[str]) -> list[Mapping[str, Any]]:
        data = self.transport.get(
            "/iserver/marketdata/snapshot",
            {"conids": list(chunk), "fields": list(fields)},
        )
        if isinstance(data, Mapping):
            raise IbProtocolError(
                "marketdata/snapshot returned an error object",
                detail=str(data.get("error") or data)[:240],
            )
        if not isinstance(data, list):
            raise IbProtocolError("marketdata/snapshot returned an unexpected shape")
        return [row for row in data if isinstance(row, Mapping)]


def _to_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> float | None:
    if value is None or value == "":
        return None
    try:
        return float(str(value).replace(",", "").strip())
    except (TypeError, ValueError):
        return None
