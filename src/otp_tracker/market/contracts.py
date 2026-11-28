"""OCC/OSI -> conid resolution with a persistent, TTL'd JSON cache.

IBKR has no direct symbol->conid lookup for options, so the resolver walks the
three documented calls (``secdef/search`` -> ``secdef/strikes`` ->
``secdef/info``), validating strike, right and exact maturity at every step and
refusing to guess on a mismatch.  Results are cached on disk for 30 days
(architecture spec §8.4), which is what makes a 100-leg portfolio practical at
9 requests/second.
"""

from __future__ import annotations

import json
import logging
import os
import re
import time
from contextlib import suppress
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping

from .. import symbology
from .errors import IbContractUnresolved, IbProtocolError
from .port import ContractRef

__all__ = ["ContractCache", "ContractResolver", "normalise_maturity"]

_MONTH_RE = re.compile(r"[A-Z]{3}\d{2}")
_DIGITS_RE = re.compile(r"\D+")


def normalise_maturity(value: Any) -> str:
    """``"2022-07-15"`` / ``"07/15/2022"`` / ``20220715`` -> ``"20220715"``."""
    if value is None:
        return ""
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(int(value))
    return _DIGITS_RE.sub("", str(value))[:8]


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


def _parse_timestamp(value: Any) -> datetime | None:
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _month_token(expiry: datetime) -> str:
    return f"{expiry:%b}{expiry:%y}".upper()


def _section_months(item: Mapping[str, Any]) -> set[str]:
    """Collect ``MMMYY`` tokens advertised by an ``secdef/search`` result."""
    found: set[str] = set()
    for section in item.get("sections") or []:
        if not isinstance(section, Mapping):
            continue
        if str(section.get("secType", "")).upper() != "OPT":
            continue
        months = section.get("months") or section.get("month") or ""
        if isinstance(months, (list, tuple)):
            tokens: Iterable[str] = (str(m) for m in months)
        else:
            tokens = re.split(r"[;,|]", str(months))
        for token in tokens:
            token = token.strip().upper()
            if _MONTH_RE.fullmatch(token):
                found.add(token)
    return found


class ContractCache:
    """On-disk cache of resolved contracts; ``path=None`` keeps it in memory."""

    def __init__(
        self,
        path: str | Path | None,
        *,
        ttl_days: float = 30.0,
        clock: Any = time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.path = Path(path) if path else None
        self.ttl_seconds = float(ttl_days) * 86_400.0
        self._clock = clock
        self.log = logger or logging.getLogger(__name__)
        self._contracts: dict[str, dict[str, Any]] = {}
        self._underlyings: dict[str, dict[str, Any]] = {}
        self._load()

    # ------------------------------------------------------------------ disk
    def _load(self) -> None:
        if self.path is None or not self.path.is_file():
            return
        try:
            payload = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeDecodeError) as exc:
            self.log.warning("IB contract cache unreadable (%s); starting empty", type(exc).__name__)
            return
        if not isinstance(payload, Mapping):
            self.log.warning("IB contract cache is not an object; starting empty")
            return
        contracts = payload.get("contracts")
        underlyings = payload.get("underlyings")
        if isinstance(contracts, Mapping):
            self._contracts = {str(k): dict(v) for k, v in contracts.items() if isinstance(v, Mapping)}
        if isinstance(underlyings, Mapping):
            self._underlyings = {
                str(k): dict(v) for k, v in underlyings.items() if isinstance(v, Mapping)
            }

    def save(self) -> None:
        """Atomically persist the cache (``0600``); a failure only warns."""
        if self.path is None:
            return
        payload = {
            "version": 1,
            "contracts": self._contracts,
            "underlyings": self._underlyings,
        }
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.path.with_name(self.path.name + ".tmp")
            tmp.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding="utf-8")
            with suppress(OSError):
                os.chmod(tmp, 0o600)
            os.replace(tmp, self.path)
        except OSError as exc:
            self.log.warning("could not write IB contract cache (%s)", type(exc).__name__)

    # ----------------------------------------------------------------- lookup
    def _fresh(self, entry: Mapping[str, Any] | None) -> bool:
        if not entry:
            return False
        resolved = _parse_timestamp(entry.get("resolved_at"))
        if resolved is None:
            return False
        return (self._clock() - resolved.timestamp()) <= self.ttl_seconds

    def get_option(self, osi: str) -> ContractRef | None:
        entry = self._contracts.get(osi)
        if not self._fresh(entry):
            return None
        conid = _to_int(entry.get("conid"))
        if conid is None:
            return None
        parsed = _safe_parse(osi)
        return ContractRef(
            osi=osi,
            conid=conid,
            multiplier=_to_int(entry.get("multiplier")) or 100,
            underlying_conid=_to_int(entry.get("underlying_conid")),
            root=parsed.root if parsed else "",
            exchange=str(entry.get("exchange") or "SMART"),
            resolved_at=_parse_timestamp(entry.get("resolved_at")),
            source="cache",
        )

    def put_option(self, ref: ContractRef) -> None:
        resolved = ref.resolved_at or datetime.fromtimestamp(self._clock(), tz=timezone.utc)
        self._contracts[ref.osi] = {
            "conid": ref.conid,
            "multiplier": ref.multiplier,
            "underlying_conid": ref.underlying_conid,
            "exchange": ref.exchange,
            "resolved_at": resolved.isoformat(),
        }

    def get_underlying(self, ticker: str) -> ContractRef | None:
        entry = self._underlyings.get(ticker.upper())
        if not self._fresh(entry):
            return None
        conid = _to_int(entry.get("conid"))
        if conid is None:
            return None
        return ContractRef(
            osi=ticker.upper(),
            conid=conid,
            multiplier=1,
            root=ticker.upper(),
            resolved_at=_parse_timestamp(entry.get("resolved_at")),
            source="cache",
        )

    def put_underlying(self, ref: ContractRef) -> None:
        resolved = ref.resolved_at or datetime.fromtimestamp(self._clock(), tz=timezone.utc)
        self._underlyings[ref.root.upper() or ref.osi.upper()] = {
            "conid": ref.conid,
            "resolved_at": resolved.isoformat(),
        }

    def clear(self) -> None:
        self._contracts.clear()
        self._underlyings.clear()


def _safe_parse(osi: str):
    try:
        return symbology.parse(osi)
    except symbology.SymbolParseError:
        return None


class ContractResolver:
    """Resolve option OCC symbols and underlying tickers to IBKR conids."""

    def __init__(
        self,
        transport: Any,
        cache: ContractCache | None = None,
        *,
        clock: Any = time.time,
        logger: logging.Logger | None = None,
    ) -> None:
        self.transport = transport
        self.cache = cache or ContractCache(None, clock=clock, logger=logger)
        self._clock = clock
        self.log = logger or logging.getLogger(__name__)

    # ----------------------------------------------------------------- public
    def resolve_option(self, osi: str) -> ContractRef:
        parsed = _safe_parse(osi)
        if parsed is None:
            raise IbContractUnresolved(f"Cannot parse option symbol {osi!r}")

        cached = self.cache.get_option(parsed.osi)
        if cached is not None:
            return cached

        underlying = self.resolve_underlying(parsed.root)
        month = _month_token(parsed.expiry)
        right_code = "C" if parsed.right == "CALL" else "P"
        maturity = f"{parsed.expiry:%Y%m%d}"

        strikes = self.transport.get(
            "/iserver/secdef/strikes",
            {
                "conid": underlying.conid,
                "secType": "OPT",
                "month": month,
                "exchange": "SMART",
            },
        )
        if not isinstance(strikes, Mapping):
            raise IbProtocolError("secdef/strikes returned an unexpected shape")
        side_key = "call" if right_code == "C" else "put"
        advertised = strikes.get(side_key) or []
        if not any(self._same_strike(parsed.strike, _to_float(k)) for k in advertised):
            raise IbContractUnresolved(
                f"Strike {parsed.strike:g} is not listed for {parsed.root} {month} {side_key}s"
            )

        infos = self.transport.get(
            "/iserver/secdef/info",
            {
                "conid": underlying.conid,
                "secType": "OPT",
                "month": month,
                "strike": f"{parsed.strike:g}",
                "right": right_code,
                "exchange": "SMART",
            },
        )
        if not isinstance(infos, list):
            raise IbProtocolError("secdef/info returned an unexpected shape")

        matches = [
            info
            for info in infos
            if isinstance(info, Mapping)
            and normalise_maturity(info.get("maturityDate")) == maturity
            and str(info.get("right", right_code)).upper().startswith(right_code)
            and self._same_strike(parsed.strike, _to_float(info.get("strike")))
        ]
        if not matches:
            raise IbContractUnresolved(
                f"No contract matches {parsed.osi} (maturity {maturity})"
            )
        if len(matches) > 1:
            self.log.warning(
                "Multiple IB contracts match %s; using conid %s",
                parsed.osi,
                matches[0].get("conid"),
            )

        chosen = matches[0]
        conid = _to_int(chosen.get("conid"))
        if conid is None:
            raise IbContractUnresolved(f"IB returned no conid for {parsed.osi}")
        ref = ContractRef(
            osi=parsed.osi,
            conid=conid,
            multiplier=_to_int(chosen.get("multiplier")) or parsed_multiplier(chosen),
            underlying_conid=underlying.conid,
            root=parsed.root,
            exchange=str(chosen.get("exchange") or "SMART"),
            resolved_at=datetime.fromtimestamp(self._clock(), tz=timezone.utc),
            source="ib",
        )
        self.cache.put_option(ref)
        self.cache.save()
        return ref

    def resolve_underlying(self, ticker: str) -> ContractRef:
        symbol = (ticker or "").strip().upper()
        if not symbol:
            raise IbContractUnresolved("Underlying ticker is empty")
        cached = self.cache.get_underlying(symbol)
        if cached is not None:
            return cached

        results = self.transport.get(
            "/iserver/secdef/search", {"symbol": symbol, "secType": "STK"}
        )
        if not isinstance(results, list):
            raise IbProtocolError("secdef/search returned an unexpected shape")
        stock = self._pick_stock(results, symbol)
        if stock is None:
            raise IbContractUnresolved(f"IB knows no stock contract for {symbol!r}")

        conid = _to_int(stock.get("conid"))
        if conid is None:
            raise IbContractUnresolved(f"IB returned no conid for underlying {symbol!r}")
        ref = ContractRef(
            osi=symbol,
            conid=conid,
            multiplier=1,
            root=symbol,
            resolved_at=datetime.fromtimestamp(self._clock(), tz=timezone.utc),
            source="ib",
        )
        self.cache.put_underlying(ref)
        self.cache.save()
        return ref

    def describe_contract(self, conid: int) -> ContractRef:
        """Reverse lookup: conid -> metadata (validates a cached conid)."""
        info = self.transport.get(f"/iserver/contract/{int(conid)}/info")
        if not isinstance(info, Mapping):
            raise IbProtocolError("contract info returned an unexpected shape")
        local = str(info.get("local_symbol") or "").replace(" ", "").replace(".", "")
        parsed = _safe_parse(local[:21])
        if parsed is None:
            raise IbContractUnresolved(f"IB contract {conid} has an unusable local_symbol")
        return ContractRef(
            osi=parsed.osi,
            conid=_to_int(info.get("conid")) or int(conid),
            multiplier=_to_int(info.get("multiplier")) or 100,
            underlying_conid=_to_int(info.get("underlying_con_id")),
            root=parsed.root,
            resolved_at=datetime.fromtimestamp(self._clock(), tz=timezone.utc),
            source="ib",
        )

    def invalidate(self) -> None:
        """Drop the cache (the IB dialog's "Resolve contracts" action)."""
        self.cache.clear()
        self.cache.save()

    # -------------------------------------------------------------- internals
    @staticmethod
    def _same_strike(expected: float, candidate: float | None) -> bool:
        return candidate is not None and abs(candidate - expected) < 1e-6

    def _pick_stock(self, results: Iterable[Any], symbol: str) -> Mapping[str, Any] | None:
        candidates = [item for item in results if isinstance(item, Mapping)]
        exact = [
            item
            for item in candidates
            if str(item.get("symbol") or "").strip().upper() == symbol
        ]
        for item in exact or candidates:
            conid = _to_int(item.get("conid"))
            if conid is None:
                continue
            months = _section_months(item)
            if months:
                # Informational only: the month list can lag the gateway's data.
                self.log.debug("IB advertises option months %s for %s", sorted(months), symbol)
            return item
        return None


def parsed_multiplier(info: Mapping[str, Any]) -> int:
    """Multiplier fallback chain: ``multiplier`` -> ``multiplier_`` -> 100."""
    for key in ("multiplier", "multiplier_", "m"):
        value = _to_int(info.get(key))
        if value:
            return value
    return 100
