"""Persistence: the app's live JSON store, serialization, and bootstrap order.

The workbook is an import source / export artifact only — the live database is a
versioned JSON document written atomically (docs/spec.md §10).  This module owns
the dict<->model conversion so the rest of the app only ever sees dataclasses.

Store **v2** (architecture §4.4) adds two things to v1 and nothing else:

* ``leg.market`` — the per-leg :class:`~otp_tracker.models.MarketState` cache with
  its provenance, so a restart can render values before the first refresh;
* ``strategy_groups`` — the top-level list of
  :class:`~otp_tracker.models.StrategyGroup` records.

A v1 payload still loads (``strategy_groups=[]``, every leg gets a default
``MarketState``) and **is never rewritten at boot**; the next user-triggered save
writes v2.
"""

from __future__ import annotations

import copy
import json
import os
import tempfile
from dataclasses import dataclass, field
from datetime import date, datetime
from pathlib import Path
from typing import Any, Iterable, Sequence

from .models import (
    Leg,
    MarketState,
    MonthlyLedger,
    MonthlyMonth,
    MonthlyPnlEntry,
    Portfolio,
    PositionBlock,
    QuoteSnapshot,
    RollLedger,
    RollPair,
    StockLeg,
    StrategyGroup,
    VisibleQuote,
    coerce_float,
)

__all__ = [
    "STORE_VERSION",
    "SUPPORTED_VERSIONS",
    "StoreError",
    "StoreCorruptError",
    "DataSourceError",
    "BootResult",
    "Store",
    "default_store_path",
    "bundled_seed_path",
    "portfolio_to_payload",
    "portfolio_from_payload",
    "groups_to_payload",
    "group_to_payload",
    "stock_to_payload",
    "groups_from_payload",
    "ledger_to_payload",
    "ledger_from_payload",
    "make_payload",
    "bootstrap",
    "load_seed",
    "mark_cached_on_boot",
]

STORE_VERSION = 2
#: Versions this build can read.  Anything else is corrupt/unsupported.
SUPPORTED_VERSIONS = (1, 2)

PROJECT_ROOT = Path(__file__).resolve().parents[2]
DEFAULT_XLSX = Path.home() / "Downloads" / "OTPTracker.xlsx"

_MARKET_FIELDS: tuple[str, ...] = (
    "conid",
    "multiplier",
    "mark",
    "bid",
    "ask",
    "last",
    "bid_size",
    "ask_size",
    "underlying_price",
    "underlying_conid",
    "iv",
    "delta",
    "gamma",
    "theta",
    "vega",
    "open_interest",
    "quality",
    "state",
    "as_of",
    "received_at",
    "source",
    "error",
)


class StoreError(Exception):
    """Base class for persistence errors."""


class StoreCorruptError(StoreError):
    """The store file exists but cannot be parsed as a supported document."""


class DataSourceError(StoreError):
    """No usable data source: no store, no workbook, no bundled seed."""


def default_store_path() -> Path:
    """Store path resolution order (docs/spec.md §10.1)."""
    env_path = os.environ.get("OTP_TRACKER_STORE")
    if env_path:
        return Path(env_path).expanduser()
    bundle_data = os.environ.get("FLET_APP_STORAGE_DATA")
    if bundle_data:
        return Path(bundle_data) / "otp_tracker_store.json"
    return PROJECT_ROOT / "data" / "app_store.json"


def bundled_seed_path() -> Path:
    return Path(__file__).with_name("seed_otp.json")


def _iso(value: date | None) -> str | None:
    return value.isoformat() if value else None


def _date(value: Any) -> date | None:
    if not value:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


# --------------------------------------------------------------------------- #
# dataclass -> dict
# --------------------------------------------------------------------------- #
def _quote_to_payload(quote: QuoteSnapshot) -> dict[str, Any]:
    return {
        "ticker": quote.ticker,
        "info": quote.info,
        "itm": quote.itm,
        "dte": quote.dte,
        "underlying_price": quote.underlying_price,
        "mark_price": quote.mark_price,
        "extrinsic_value": quote.extrinsic_value,
        "price_change": quote.price_change,
        "delta": quote.delta,
        "gamma": quote.gamma,
        "theta": quote.theta,
        "vega": quote.vega,
        "raw": quote.raw,
    }


def _visible_to_payload(visible: VisibleQuote) -> dict[str, Any]:
    return {
        "mark_price": visible.mark_price,
        "underlying_price": visible.underlying_price,
        "price_change": visible.price_change,
        "delta": visible.delta,
        "theta": visible.theta,
        "itm": visible.itm,
        "ev": visible.ev,
        "dte": visible.dte,
    }


def market_to_payload(market: MarketState | None) -> dict[str, Any] | None:
    """Serialize a market cache; a pristine default is written as ``null``."""
    if market is None or market == MarketState():
        return None
    return {name: getattr(market, name) for name in _MARKET_FIELDS}


def _leg_to_payload(leg: Leg) -> dict[str, Any]:
    return {
        "sheet_row": leg.sheet_row,
        "symbol": leg.symbol,
        "entry_date": _iso(leg.entry_date),
        "qty": leg.qty,
        "entry_price": leg.entry_price,
        "action_note": leg.action_note,
        "quote": _quote_to_payload(leg.quote),
        "visible": _visible_to_payload(leg.visible),
        "market": market_to_payload(getattr(leg, "market", None)),
        "has_ev_column": leg.has_ev_column,
        "purple_cells": list(leg.purple_cells),
        "extra_cells": dict(leg.extra_cells),
    }


def _roll_to_payload(roll: RollLedger) -> dict[str, Any]:
    return {
        "pairs": [{"new_px": pair.new_px, "closed_px": pair.closed_px} for pair in roll.pairs],
        "credits": list(roll.credits),
        "literal_zero": roll.literal_zero,
    }


def stock_to_payload(stock: StockLeg | None) -> dict[str, Any] | None:
    if stock is None:
        return None
    return {
        "symbol": stock.symbol,
        "shares": stock.shares,
        "entry_price": stock.entry_price,
        "mark": stock.mark,
        "conid": stock.conid,
    }


def group_to_payload(group: StrategyGroup) -> dict[str, Any]:
    """The persisted ``StrategyGroup`` shape (architecture §4.4)."""
    return {
        "id": group.id,
        "name": group.name,
        "template_id": group.template_id,
        "leg_ids": list(group.leg_ids),
        "stock_leg": stock_to_payload(group.stock_leg),
        "realized_pl": group.realized_pl,
        "notes": group.notes,
        "created_at": group.created_at,
        "updated_at": group.updated_at,
    }


def groups_to_payload(groups: Sequence[StrategyGroup] | None) -> list[dict[str, Any]]:
    return [group_to_payload(group) for group in (groups or ())]


def portfolio_to_payload(
    portfolio: Portfolio, groups: Sequence[StrategyGroup] | None = None
) -> dict[str, Any]:
    return {
        "version": STORE_VERSION,
        "source": None,
        "as_of_date": _iso(portfolio.as_of_date),
        "blocks": [
            {
                "row_start": block.row_start,
                "row_end": block.row_end,
                "strategy": block.strategy,
                "capital": block.capital,
                "net_divisor": block.net_divisor,
                "roll": _roll_to_payload(block.roll),
                "legs": [_leg_to_payload(leg) for leg in block.legs],
            }
            for block in portfolio.blocks
        ],
        "strategy_groups": groups_to_payload(groups),
    }


def ledger_to_payload(ledger: MonthlyLedger) -> dict[str, Any]:
    return {
        "months": [
            {
                "month": _iso(month.month),
                "entries": [
                    {"ticker": entry.ticker, "pnl": entry.pnl, "extra": entry.extra}
                    for entry in month.entries
                ],
            }
            for month in ledger.months
        ]
    }


def make_payload(
    portfolio: Portfolio,
    ledger: MonthlyLedger,
    source: dict[str, Any] | None = None,
    groups: Sequence[StrategyGroup] | None = None,
) -> dict[str, Any]:
    payload = portfolio_to_payload(portfolio, groups)
    payload["source"] = copy.deepcopy(source) if source else None
    payload["ledger"] = ledger_to_payload(ledger)
    return payload


# --------------------------------------------------------------------------- #
# dict -> dataclass
# --------------------------------------------------------------------------- #
def _quote_from_payload(payload: dict[str, Any] | None) -> QuoteSnapshot:
    payload = payload or {}
    return QuoteSnapshot(
        ticker=str(payload.get("ticker", "None")),
        info=str(payload.get("info", "None")),
        itm=bool(payload.get("itm", False)),
        dte=coerce_float(payload.get("dte")),
        underlying_price=coerce_float(payload.get("underlying_price")),
        mark_price=coerce_float(payload.get("mark_price")),
        extrinsic_value=coerce_float(payload.get("extrinsic_value")),
        price_change=coerce_float(payload.get("price_change")),
        delta=coerce_float(payload.get("delta")),
        gamma=coerce_float(payload.get("gamma")),
        theta=coerce_float(payload.get("theta")),
        vega=coerce_float(payload.get("vega")),
        raw=str(payload.get("raw") or ""),
    )


def _visible_from_payload(payload: dict[str, Any] | None) -> VisibleQuote:
    payload = payload or {}
    return VisibleQuote(
        mark_price=coerce_float(payload.get("mark_price")),
        underlying_price=coerce_float(payload.get("underlying_price")),
        price_change=coerce_float(payload.get("price_change")),
        delta=coerce_float(payload.get("delta")),
        theta=coerce_float(payload.get("theta")),
        itm=bool(payload.get("itm", False)),
        ev=coerce_float(payload.get("ev")),
        dte=coerce_float(payload.get("dte")),
    )


def _optional_float(value: Any) -> float | None:
    return None if value is None else coerce_float(value)


def _optional_int(value: Any) -> int | None:
    return None if value is None else int(coerce_float(value))


def market_from_payload(payload: dict[str, Any] | None) -> MarketState:
    """Deserialize a market cache; missing/``null`` yields a pristine default."""
    if not isinstance(payload, dict):
        return MarketState()
    market = MarketState(
        conid=_optional_int(payload.get("conid")),
        multiplier=int(coerce_float(payload.get("multiplier"), 100) or 100),
        mark=_optional_float(payload.get("mark")),
        bid=_optional_float(payload.get("bid")),
        ask=_optional_float(payload.get("ask")),
        last=_optional_float(payload.get("last")),
        bid_size=_optional_float(payload.get("bid_size")),
        ask_size=_optional_float(payload.get("ask_size")),
        underlying_price=_optional_float(payload.get("underlying_price")),
        underlying_conid=_optional_int(payload.get("underlying_conid")),
        iv=_optional_float(payload.get("iv")),
        delta=_optional_float(payload.get("delta")),
        gamma=_optional_float(payload.get("gamma")),
        theta=_optional_float(payload.get("theta")),
        vega=_optional_float(payload.get("vega")),
        open_interest=_optional_float(payload.get("open_interest")),
        quality=None if payload.get("quality") is None else str(payload.get("quality")),
        state=str(payload.get("state") or "ENTRY"),
        as_of=None if payload.get("as_of") is None else str(payload.get("as_of")),
        received_at=None
        if payload.get("received_at") is None
        else str(payload.get("received_at")),
        source=str(payload.get("source") or "cache"),
        error=None if payload.get("error") is None else str(payload.get("error")),
    )
    return market


def _leg_from_payload(payload: dict[str, Any]) -> Leg:
    symbol = payload.get("symbol")
    entry_price = payload.get("entry_price")
    return Leg(
        sheet_row=int(payload["sheet_row"]),
        symbol=str(symbol) if symbol not in (None, "") else None,
        entry_date=_date(payload.get("entry_date")),
        qty=coerce_float(payload.get("qty")),
        entry_price=None if entry_price is None else coerce_float(entry_price),
        action_note=payload.get("action_note") or None,
        quote=_quote_from_payload(payload.get("quote")),
        visible=_visible_from_payload(payload.get("visible")),
        market=market_from_payload(payload.get("market")),
        has_ev_column=bool(payload.get("has_ev_column", False)),
        purple_cells=[str(col) for col in payload.get("purple_cells", [])],
        extra_cells=dict(payload.get("extra_cells") or {}),
    )


def _roll_from_payload(payload: dict[str, Any] | None) -> RollLedger:
    payload = payload or {}
    pairs = [
        RollPair(
            new_px=coerce_float(pair.get("new_px")),
            closed_px=coerce_float(pair.get("closed_px")),
        )
        for pair in payload.get("pairs", [])
    ]
    credits = [coerce_float(credit) for credit in payload.get("credits", [])]
    return RollLedger(
        pairs=pairs, credits=credits, literal_zero=bool(payload.get("literal_zero", False))
    )


def portfolio_from_payload(payload: dict[str, Any]) -> Portfolio:
    portfolio = Portfolio(as_of_date=_date(payload.get("as_of_date")))
    for block_payload in payload.get("blocks", []):
        block = PositionBlock(
            row_start=int(block_payload["row_start"]),
            row_end=int(block_payload["row_end"]),
            strategy=block_payload.get("strategy") or None,
            capital=None
            if block_payload.get("capital") is None
            else coerce_float(block_payload.get("capital")),
            net_divisor=None
            if block_payload.get("net_divisor") is None
            else coerce_float(block_payload.get("net_divisor")),
            roll=_roll_from_payload(block_payload.get("roll")),
        )
        block.legs = [_leg_from_payload(leg) for leg in block_payload.get("legs", [])]
        portfolio.blocks.append(block)
    source = payload.get("source") or {}
    portfolio.source_checksum = source.get("sha256")
    return portfolio


def stock_from_payload(payload: dict[str, Any] | None) -> StockLeg | None:
    if not isinstance(payload, dict):
        return None
    symbol = str(payload.get("symbol") or "").strip()
    if not symbol:
        return None
    return StockLeg(
        symbol=symbol,
        shares=coerce_float(payload.get("shares")),
        entry_price=coerce_float(payload.get("entry_price")),
        mark=_optional_float(payload.get("mark")),
        conid=_optional_int(payload.get("conid")),
    )


def group_from_payload(payload: Any) -> StrategyGroup | None:
    """Deserialize one group; structurally unusable records are skipped."""
    if not isinstance(payload, dict):
        return None
    group_id = str(payload.get("id") or "").strip()
    name = str(payload.get("name") or "").strip()
    if not group_id or not name:
        return None
    leg_ids = [str(leg_id) for leg_id in payload.get("leg_ids") or [] if str(leg_id).strip()]
    return StrategyGroup(
        id=group_id,
        name=name,
        template_id=str(payload.get("template_id") or "custom"),
        leg_ids=leg_ids,
        stock_leg=stock_from_payload(payload.get("stock_leg")),
        realized_pl=coerce_float(payload.get("realized_pl")),
        notes=str(payload.get("notes") or ""),
        created_at=None if payload.get("created_at") is None else str(payload.get("created_at")),
        updated_at=None if payload.get("updated_at") is None else str(payload.get("updated_at")),
    )


def groups_from_payload(
    payload: Any, valid_leg_ids: Iterable[str] | None = None
) -> tuple[list[StrategyGroup], list[str]]:
    """Deserialize ``strategy_groups`` and drop groups referencing missing legs.

    Returns ``(groups, warnings)``; a dropped group yields a ``GROUP_PRUNED``
    warning for ``BootResult.warnings`` (architecture §4.4 rule 3).
    """
    warnings: list[str] = []
    if payload is None:
        return [], warnings
    if not isinstance(payload, list):
        return [], ["Store 'strategy_groups' is not a list — groups were ignored."]
    valid = None if valid_leg_ids is None else {str(leg_id) for leg_id in valid_leg_ids}
    groups: list[StrategyGroup] = []
    for raw in payload:
        group = group_from_payload(raw)
        if group is None:
            warnings.append("GROUP_PRUNED: ignored a malformed strategy group record.")
            continue
        if valid is not None:
            missing = [leg_id for leg_id in group.leg_ids if leg_id not in valid]
            if missing:
                warnings.append(
                    f"GROUP_PRUNED: group “{group.name}” referenced {len(missing)} missing leg(s)."
                )
                continue
        groups.append(group)
    return groups, warnings


def ledger_from_payload(payload: dict[str, Any] | None) -> MonthlyLedger:
    ledger = MonthlyLedger()
    for month_payload in (payload or {}).get("months", []):
        month = _date(month_payload.get("month"))
        if month is None:
            continue
        entries = [
            MonthlyPnlEntry(
                ticker=str(entry.get("ticker", "")),
                pnl=coerce_float(entry.get("pnl")),
                extra=None if entry.get("extra") is None else coerce_float(entry.get("extra")),
            )
            for entry in month_payload.get("entries", [])
        ]
        ledger.months.append(
            MonthlyMonth(month=date(month.year, month.month, 1), entries=entries)
        )
    ledger.sort()
    return ledger


def validate_payload(payload: Any) -> dict[str, Any]:
    if not isinstance(payload, dict):
        raise StoreCorruptError("Store root must be a JSON object")
    version = payload.get("version")
    if version not in SUPPORTED_VERSIONS:
        raise StoreCorruptError(
            f"Unsupported store version {version!r} (supported: "
            f"{', '.join(str(item) for item in SUPPORTED_VERSIONS)})"
        )
    if not isinstance(payload.get("blocks"), list):
        raise StoreCorruptError("Store is missing the 'blocks' list")
    groups = payload.get("strategy_groups")
    if version == 2 and groups is not None and not isinstance(groups, list):
        raise StoreCorruptError("Store 'strategy_groups' must be a list")
    return payload


def mark_cached_on_boot(portfolio: Portfolio) -> None:
    """Relabel persisted live-ish market states as ``CACHED`` (architecture §4.2).

    Called only from the boot paths, never from pure deserialization: a value that
    was ``LIVE`` when the app last closed is not live now, and the UI must not
    present it as such until the first successful refresh.
    """
    for leg in portfolio.all_legs():
        market = getattr(leg, "market", None)
        if market is not None and market.state in {"LIVE", "DELAYED"}:
            market.state = "CACHED"


# --------------------------------------------------------------------------- #
# Store
# --------------------------------------------------------------------------- #
@dataclass
class Store:
    """Atomic JSON store for one portfolio + the monthly ledger."""

    path: Path = field(default_factory=default_store_path)

    def exists(self) -> bool:
        return self.path.is_file()

    def load_payload(self) -> dict[str, Any] | None:
        """Return the payload, ``None`` when absent, StoreCorruptError when bad."""
        if not self.exists():
            return None
        try:
            with self.path.open("r", encoding="utf-8") as handle:
                payload = json.load(handle)
        except (json.JSONDecodeError, UnicodeDecodeError, OSError) as exc:
            raise StoreCorruptError(f"Cannot read {self.path}: {exc}") from exc
        return validate_payload(payload)

    def save_payload(self, payload: dict[str, Any]) -> None:
        """Write atomically (temp file in the same directory + ``os.replace``)."""
        self.path.parent.mkdir(parents=True, exist_ok=True)
        handle = tempfile.NamedTemporaryFile(
            "w",
            encoding="utf-8",
            dir=str(self.path.parent),
            prefix=f".{self.path.name}.",
            suffix=".tmp",
            delete=False,
        )
        temp_path = Path(handle.name)
        try:
            with handle:
                json.dump(payload, handle, indent=2, ensure_ascii=False)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temp_path, self.path)
        except OSError:
            temp_path.unlink(missing_ok=True)
            raise

    def backup_corrupt(self) -> Path | None:
        if not self.exists():
            return None
        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        backup = self.path.with_name(f"{self.path.name}.bak-{stamp}")
        try:
            os.replace(self.path, backup)
        except OSError:
            return None
        return backup


@dataclass
class BootResult:
    portfolio: Portfolio
    ledger: MonthlyLedger
    store: Store
    source: dict[str, Any] | None = None
    warnings: list[str] = field(default_factory=list)
    #: where the data came from: "store" | "xlsx" | "seed" (docs/spec.md §10.1)
    origin: str = "store"
    #: strategy groups loaded from the store (empty for v1/seed/import)
    groups: list[StrategyGroup] = field(default_factory=list)

    @property
    def payload(self) -> dict[str, Any]:
        return make_payload(self.portfolio, self.ledger, self.source, self.groups)


def _boot_from_payload(
    payload: dict[str, Any], store: Store, extra_warnings: Sequence[str]
) -> BootResult:
    portfolio = portfolio_from_payload(payload)
    warnings = list(extra_warnings)
    groups, group_warnings = groups_from_payload(
        payload.get("strategy_groups"),
        (f"row:{leg.sheet_row}" for leg in portfolio.all_legs()),
    )
    warnings.extend(group_warnings)
    if payload.get("version") == 1:
        # v1 has no market cache: every leg keeps the pristine default, which the
        # projection reads as ENTRY/CACHED-from-visible. Never rewrite on boot.
        pass
    mark_cached_on_boot(portfolio)
    return BootResult(
        portfolio=portfolio,
        ledger=ledger_from_payload(payload.get("ledger")),
        store=store,
        source=payload.get("source"),
        warnings=warnings,
        origin="store",
        groups=groups,
    )


def load_seed() -> BootResult:
    """Load the committed bundle seed (never touches the user's workbook)."""
    path = bundled_seed_path()
    if not path.is_file():
        raise DataSourceError(f"Bundled seed missing: {path}")
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (json.JSONDecodeError, OSError) as exc:
        raise DataSourceError(f"Bundled seed is corrupt: {exc}") from exc
    payload = validate_payload(payload)
    result = _boot_from_payload(payload, Store(), ())
    result.origin = "seed"
    return result


def bootstrap(store: Store | None = None, xlsx_path: Path | str | None = None) -> BootResult:
    """Resolve data in the documented order: store -> workbook -> seed -> error."""
    store = store or Store()
    warnings: list[str] = []

    try:
        payload = store.load_payload()
    except StoreCorruptError as exc:
        backup = store.backup_corrupt()
        warnings.append(
            f"Store was corrupt ({exc}); "
            + (f"backed up to {backup.name}" if backup else "could not back it up")
        )
        payload = None
    if payload is not None:
        return _boot_from_payload(payload, store, warnings)

    candidate = Path(xlsx_path).expanduser() if xlsx_path else Path(
        os.environ.get("OTP_TRACKER_XLSX", DEFAULT_XLSX)
    ).expanduser()
    if candidate.is_file():
        from . import excel_io  # local import: keeps store importable without openpyxl work

        try:
            imported = excel_io.import_workbook(candidate)
        except Exception as exc:  # noqa: BLE001 - surfaced to the user, never swallowed
            warnings.append(f"Could not import {candidate}: {exc}")
        else:
            warnings.extend(imported.warnings)
            result = BootResult(
                portfolio=imported.portfolio,
                ledger=imported.ledger,
                store=store,
                source=imported.source,
                warnings=warnings,
                origin="xlsx",
                groups=[],
            )
            store.save_payload(result.payload)
            return result

    try:
        seed = load_seed()
    except DataSourceError:
        raise DataSourceError(
            "No data source found. Place OTPTracker.xlsx at ~/Downloads/OTPTracker.xlsx, "
            "set OTP_TRACKER_XLSX, or repair the app bundle."
        ) from None
    seed.store = store
    seed.warnings = [*warnings, *seed.warnings]
    return seed
