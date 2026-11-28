"""Offline adapters: fixture mode for demos/tests and a null adapter for ``off``.

Fixture mode performs **no** network I/O.  It replays recorded-shape responses
and can animate marks through an optional ``advance`` map, one step per tick,
which is what makes ``IB_MODE=fixture`` show moving P/L in the UI.
"""

from __future__ import annotations

import json
import logging
import time
from pathlib import Path
from typing import Any, Mapping, Sequence

from .. import symbology
from .config import IbConfig
from .errors import IbContractUnresolved, IbProtocolError
from .port import AuthStatus, ContractRef, RawPosition, RawQuote

__all__ = ["FixtureAdapter", "NullAdapter", "load_fixture_file"]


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


def load_fixture_file(path: str | Path) -> dict[str, Any]:
    fixture = Path(path).expanduser()
    try:
        payload = json.loads(fixture.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise IbProtocolError(f"IB fixture file not found: {fixture}") from exc
    except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
        raise IbProtocolError(
            f"IB fixture file is unreadable ({exc.__class__.__name__}): {fixture}"
        ) from exc
    if not isinstance(payload, dict):
        raise IbProtocolError(f"IB fixture file must contain an object: {fixture}")
    return payload


class FixtureAdapter:
    """Deterministic stand-in for :class:`IbRestAdapter`."""

    source_name = "fixture"

    def __init__(
        self,
        config: IbConfig,
        *,
        clock: Any = time.time,
        data: Mapping[str, Any] | None = None,
        path: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        self.config = config
        self.log = logger or logging.getLogger(__name__)
        self._clock = clock
        payload = dict(data) if data is not None else load_fixture_file(path or config.fixture_path)
        auth = payload.get("auth") or {}
        self._auth = {
            "authenticated": bool(auth.get("authenticated", True)),
            "connected": bool(auth.get("connected", True)),
            "established": auth.get("established", True),
            "competing": bool(auth.get("competing", False)),
            "message": auth.get("message"),
        }
        self._contracts = payload.get("contracts") or {}
        self._underlyings = payload.get("underlyings") or {}
        self._snapshots = payload.get("snapshots") or {}
        self._advance = payload.get("advance") or {}
        self._positions = payload.get("positions") or {}
        self._accounts = [str(a) for a in payload.get("accounts") or ["DU1234567"]]
        self._tick = 0
        #: Per-conid advance cursor, so requesting an underlying does not consume
        #: an option contract's animation step (one step per tick, per conid).
        self._steps: dict[str, int] = {}

    # ------------------------------------------------------------------- auth
    def auth_status(self) -> AuthStatus:
        return AuthStatus(
            authenticated=self._auth["authenticated"],
            connected=self._auth["connected"],
            established=self._auth["established"],
            competing=self._auth["competing"],
            message=self._auth["message"],
        )

    def init_brokerage_session(self) -> AuthStatus:
        return self.auth_status()

    def keepalive(self) -> None:
        return None

    # --------------------------------------------------------------- accounts
    def accounts(self) -> list[str]:
        return list(self._accounts)

    def positions(self, account_id: str) -> list[RawPosition]:
        rows = self._positions.get(account_id or self._accounts[0], [])
        result: list[RawPosition] = []
        for row in rows:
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
                    sec_type=str(row.get("secType") or "OPT"),
                    currency=str(row.get("currency") or "USD"),
                )
            )
        return result

    # -------------------------------------------------------------- contracts
    def resolve_option(self, osi: str) -> ContractRef:
        entry = self._contracts.get(osi)
        if not isinstance(entry, Mapping):
            raise IbContractUnresolved(f"fixture has no contract for {osi}")
        conid = _to_int(entry.get("conid"))
        if conid is None:
            raise IbContractUnresolved(f"fixture contract {osi} has no conid")
        root = ""
        try:
            parsed = symbology.parse(osi)
            root = parsed.root if parsed else ""
        except symbology.SymbolParseError:
            pass
        return ContractRef(
            osi=osi,
            conid=conid,
            multiplier=_to_int(entry.get("multiplier")) or 100,
            underlying_conid=_to_int(entry.get("underlying_conid")),
            root=root,
            source="fixture",
        )

    def resolve_underlying(self, ticker: str) -> ContractRef:
        symbol = (ticker or "").upper()
        entry = self._underlyings.get(symbol)
        if not isinstance(entry, Mapping):
            raise IbContractUnresolved(f"fixture has no underlying for {symbol}")
        conid = _to_int(entry.get("conid"))
        if conid is None:
            raise IbContractUnresolved(f"fixture underlying {symbol} has no conid")
        return ContractRef(osi=symbol, conid=conid, multiplier=1, root=symbol, source="fixture")

    # --------------------------------------------------------------- snapshots
    def snapshots(self, conids: Sequence[int], fields: Sequence[str]) -> Mapping[int, RawQuote]:
        self._tick += 1
        now_ms = int(self._clock() * 1000)
        quotes: dict[int, RawQuote] = {}
        for conid in conids:
            key = str(conid)
            base = self._snapshots.get(key)
            if not isinstance(base, Mapping):
                continue
            values = {str(field): value for field, value in base.items()}
            self._steps[key] = self._steps.get(key, 0) + 1
            step = self._steps[key]
            for field, sequence in (self._advance.get(key) or {}).items():
                if not isinstance(sequence, (list, tuple)) or not sequence:
                    continue
                index = min(step - 1, len(sequence) - 1)
                values[str(field)] = sequence[index]
            values["_updated"] = now_ms
            quotes[int(conid)] = RawQuote(conid=int(conid), fields=values)
        return quotes


class NullAdapter:
    """``IB_MODE=off``: never touches the network, never resolves a contract."""

    source_name = "off"

    def __init__(self, config: IbConfig | None = None, **_: Any) -> None:
        self.config = config
        self._disabled = AuthStatus(
            authenticated=False,
            connected=False,
            established=False,
            message="Live IB data is disabled (IB_MODE=off)",
        )

    def auth_status(self) -> AuthStatus:
        return self._disabled

    def init_brokerage_session(self) -> AuthStatus:
        return self._disabled

    def keepalive(self) -> None:
        return None

    def accounts(self) -> list[str]:
        return []

    def positions(self, account_id: str) -> list[RawPosition]:
        return []

    def resolve_option(self, osi: str) -> ContractRef:
        raise IbContractUnresolved("Live IB data is disabled")

    def resolve_underlying(self, ticker: str) -> ContractRef:
        raise IbContractUnresolved("Live IB data is disabled")

    def snapshots(self, conids: Sequence[int], fields: Sequence[str]) -> Mapping[int, RawQuote]:
        return {}
