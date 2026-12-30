"""Widget tests for the options-chain tables (§13.2 ``test_chain_table.py``).

Offline by construction: records are built from local doubles mirroring the
frozen §4 dataclasses (the real ``otp_tracker.providers.models`` classes are
used instead when the providers track has landed — field names are identical
either way, so every assertion below holds in both worlds).
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date, datetime, timezone

from otp_tracker.components.chain_table import (
    PANEL_WIDTH,
    _count,
    _iv,
    _price,
    build_chain_tables,
)
from tests.conftest import by_key, joined_text, texts

try:  # pragma: no cover - depends on whether the backend track has landed
    from otp_tracker.providers.models import OptionQuoteRecord, OptionsChain
except ModuleNotFoundError:  # transitional mirror of the frozen §4 model
    @dataclass(frozen=True)
    class OptionQuoteRecord:  # type: ignore[no-redef]
        contract_symbol: str
        underlying: str
        expiry: date
        right: str
        strike: float
        bid: float | None = None
        ask: float | None = None
        last: float | None = None
        mark: float | None = None
        volume: int | None = None
        open_interest: int | None = None
        iv: float | None = None
        in_the_money: bool | None = None
        multiplier: int = 100
        currency: str | None = None
        last_trade_at: datetime | None = None
        quote_state: str = "UNRESOLVED"
        flags: tuple[str, ...] = ()
        source: str = ""

    @dataclass(frozen=True)
    class OptionsChain:  # type: ignore[no-redef]
        underlying: str
        expiry: date
        calls: tuple[OptionQuoteRecord, ...]
        puts: tuple[OptionQuoteRecord, ...]
        underlying_price: float | None = None
        underlying_price_time: datetime | None = None
        as_of: datetime | None = None
        source: str = ""
        flags: tuple[str, ...] = ()

        @property
        def is_empty(self) -> bool:
            return not self.calls and not self.puts


EXPIRY = date(2027, 1, 15)


def mk_record(symbol: str, right: str, strike: float, **kwargs) -> OptionQuoteRecord:
    defaults = dict(underlying="AAPL", expiry=EXPIRY, source="yahoo")
    defaults.update(kwargs)
    return OptionQuoteRecord(contract_symbol=symbol, right=right, strike=strike, **defaults)


QUOTED_CALL = mk_record(
    "AAPL270115C00185000",
    "CALL",
    185.0,
    bid=1.2,
    ask=1.3,
    last=1.25,
    mark=1.25,
    volume=12345,
    open_interest=67890,
    iv=41.7,
    in_the_money=True,
    quote_state="DELAYED",
)
BARE_CALL = mk_record("AAPL270115C00190000", "CALL", 190.0)
QUOTED_PUT = mk_record(
    "AAPL270115P00180000",
    "PUT",
    180.0,
    bid=0.5,
    ask=0.6,
    last=None,
    mark=0.55,
    volume=None,
    open_interest=0,
    iv=None,
    in_the_money=False,
    flags=("NO_QUOTE",),
)
FLAGGED_PUT = mk_record(
    "AAPL270115P00175000",
    "PUT",
    175.0,
    bid=2.0,
    ask=2.1,
    mark=2.05,
    volume=7,
    open_interest=100,
    iv=12.34,
    in_the_money=None,
    flags=("STALE_TRADE", "OI_MISSING"),
)


def mk_chain(calls=(), puts=(), **kwargs) -> OptionsChain:
    defaults = dict(
        underlying="AAPL",
        expiry=EXPIRY,
        underlying_price=187.42,
        as_of=datetime(2026, 12, 30, 15, 4, 5, tzinfo=timezone.utc),
        source="yahoo",
    )
    defaults.update(kwargs)
    return OptionsChain(calls=tuple(calls), puts=tuple(puts), **defaults)


FULL_CHAIN = mk_chain(calls=[QUOTED_CALL, BARE_CALL], puts=[QUOTED_PUT, FLAGGED_PUT])


def table_for(root, key: str):
    control = by_key(root, key)
    assert control is not None, f"{key} not found"
    return control


def cell_texts(table) -> list[list[str]]:
    """Visible text of every cell, row-major."""
    return [[cell.content.value for cell in row.cells] for row in table.rows]


def headers(table) -> list[str]:
    return [col.label.value for col in table.columns]


# --------------------------------------------------------------------------- #
# formatters (§4.2)
# --------------------------------------------------------------------------- #
def test_formatters_match_spec_units():
    assert _price(1234.5) == "1,234.50"
    assert _price(None) == "—"
    assert _count(12345) == "12,345"
    assert _count(0) == "0"
    assert _count(None) == "—"
    # iv is percentage points: 41.7 means 41.7 %, never 4170 %
    assert _iv(41.7) == "41.7%"
    assert _iv(0.0) == "0.0%"
    assert _iv(None) == "—"


# --------------------------------------------------------------------------- #
# structure
# --------------------------------------------------------------------------- #
def test_two_panels_with_frozen_keys_and_tables():
    root = build_chain_tables(FULL_CHAIN)
    assert by_key(root, "calls-panel") is not None
    assert by_key(root, "puts-panel") is not None
    calls = table_for(root, "calls-table")
    puts = table_for(root, "puts-table")
    assert len(calls.rows) == 2
    assert len(puts.rows) == 2


def test_column_order_is_the_frozen_minimum():
    table = table_for(build_chain_tables(FULL_CHAIN), "calls-table")
    assert headers(table) == ["Strike", "Bid", "Ask", "Last", "Mark", "Vol", "OI", "IV", "ITM"]


def test_row_keys_are_stable_per_contract_symbol():
    table = table_for(build_chain_tables(FULL_CHAIN), "calls-table")
    assert [row.key for row in table.rows] == ["row-AAPL270115C00185000", "row-AAPL270115C00190000"]


def test_independent_strike_grids_are_not_merged():
    chain = mk_chain(calls=[QUOTED_CALL], puts=[QUOTED_PUT, FLAGGED_PUT])
    root = build_chain_tables(chain)
    assert len(table_for(root, "calls-table").rows) == 1
    assert len(table_for(root, "puts-table").rows) == 2


# --------------------------------------------------------------------------- #
# cell rendering
# --------------------------------------------------------------------------- #
def test_none_renders_as_em_dash_and_numbers_are_formatted():
    root = build_chain_tables(FULL_CHAIN)
    call_rows = cell_texts(table_for(root, "calls-table"))
    quoted, bare = call_rows
    # Strike · Bid · Ask · Last · Mark · Vol · OI · IV · ITM
    assert quoted == ["185.00", "1.20", "1.30", "1.25", "1.25", "12,345", "67,890", "41.7%", "ITM"]
    assert bare == ["190.00", "—", "—", "—", "—", "—", "—", "—", "—"]
    put_rows = cell_texts(table_for(root, "puts-table"))
    assert put_rows[0][7] == "—"  # iv None on a quoted put
    assert put_rows[0][8] == "OTM"
    assert put_rows[1][8] == "—"  # in_the_money None


def test_iv_is_never_scaled_by_a_hundred():
    root = build_chain_tables(mk_chain(calls=[mk_record("X", "CALL", 1.0, iv=41.7)]))
    rendered = joined_text(root)
    assert "41.7%" in rendered
    assert "4170" not in rendered


def test_no_sign_colouring_on_price_cells():
    """format_cell(..., 'money') would colour numbers; chain cells stay neutral."""
    root = build_chain_tables(FULL_CHAIN)
    for side in ("calls-table", "puts-table"):
        table = table_for(root, side)
        for row in table.rows:
            for cell in row.cells[:8]:  # everything except the ITM badge
                assert cell.content.color is None, f"{side}: {cell.content.value}"


def test_flags_surface_as_tooltip_only():
    root = build_chain_tables(FULL_CHAIN)
    puts = table_for(root, "puts-table")
    strike_cell = puts.rows[0].cells[0].content
    assert strike_cell.tooltip == "NO_QUOTE"
    assert "NO_QUOTE" not in joined_text(root)  # tooltip is not visible text


def test_empty_sides_show_their_own_text():
    root = build_chain_tables(mk_chain(calls=[QUOTED_CALL], puts=[]))
    assert table_for(root, "puts-table").empty.value == "No puts"
    assert table_for(root, "calls-table").empty.value != "No puts"
    empty_root = build_chain_tables(mk_chain())
    assert table_for(empty_root, "calls-table").empty.value == "No calls"
    assert table_for(empty_root, "puts-table").empty.value == "No puts"


# --------------------------------------------------------------------------- #
# responsiveness (§12.6/§12.7)
# --------------------------------------------------------------------------- #
def test_panels_wrap_instead_of_overflowing_narrow_windows():
    root = build_chain_tables(FULL_CHAIN)
    assert root.wrap is True
    assert root.expand is True
    assert root.scroll is not None  # ScrollMode.AUTO
    widths = {by_key(root, "calls-panel").width, by_key(root, "puts-panel").width}
    assert widths == {PANEL_WIDTH}
    assert 500 <= PANEL_WIDTH <= 650  # the spec's "≈ 560"


def test_header_typography_is_bold_and_small():
    table = table_for(build_chain_tables(FULL_CHAIN), "calls-table")
    label = table.columns[0].label
    assert label.size == 11
    assert label.weight is not None