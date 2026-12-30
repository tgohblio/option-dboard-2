"""Options Chain screen (provider design spec §12).

Provider selector + ticker/expiry toolbar + calls/puts panels over the
normalized :class:`OptionsChain` model.  The screen talks *only* to the
``ChainService`` façade shape frozen in §11 (``active_id``,
``list_providers()``, ``set_active_provider()``, async ``list_expirations`` /
``get_chain`` with a ``provider_id=`` pin) — never to a provider directly.

State machine (§12.2): every load bumps ``request_seq``; a response whose seq
no longer matches is discarded, so switching provider or ticker quickly can
never let an older reply overwrite a newer one.  Errors surface exclusively as
``exc.user_message`` inside the ``chain-error`` banner — no traceback ever
reaches the user (§6.2 rule 5 wraps anything unexpected as ``PROVIDER_PROTOCOL``).

The providers package import is guarded exactly like the other pre-declared
hooks in this codebase (see :func:`views.strategy_view._build_group_panel`):
before the backend track lands, transitional shims mirroring the frozen §4/§6
contract keep this module — and its widget tests, driven by a local
``StubProviderService`` — fully functional.  Production without a wired
``ChainService`` renders the honest "service not available" notice instead.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass
from datetime import date
from typing import TYPE_CHECKING, Any, Callable, Sequence

import flet as ft

from ..app_state import get_state
from ..components.chain_table import build_chain_tables
from ..components.provider_selector import build_provider_selector
from ..formatting import EMPTY

if TYPE_CHECKING:  # pragma: no cover - typing only
    from ..providers.models import OptionsChain, ProviderInfo

log = logging.getLogger(__name__)

__all__ = ["TITLE", "ChainScreen", "ChainScreenState", "build_chain_view"]

TITLE = "Options Chain"

#: Default prefilled ticker (§12.7).
DEFAULT_TICKER = "AAPL"

# --------------------------------------------------------------------------- #
# Frozen-contract resolution: real providers package when present, otherwise
# transitional shims mirroring §4/§6 so UI development and widget tests never
# block on the backend track (§14.3).
# --------------------------------------------------------------------------- #
try:
    from ..providers.errors import CODE_PROTOCOL, OptionsProviderError
    from ..providers.models import normalize_ticker
except ModuleNotFoundError as _exc:  # pragma: no cover - depends on track B landing
    if not str(_exc.name or "").startswith("otp_tracker.providers"):
        raise

    class OptionsProviderError(Exception):  # type: ignore[no-redef]
        """Transitional mirror of ``providers.errors.OptionsProviderError`` (§6)."""

        code = "PROVIDER_ERROR"
        retryable = False

        def __init__(
            self,
            message: str,
            *,
            code: str | None = None,
            provider_id: str | None = None,
            retryable: bool | None = None,
            retry_after: float | None = None,
            detail: str | None = None,
            stale: Any = None,
        ) -> None:
            super().__init__(str(message))
            self.message = str(message)
            if code:
                self.code = code
            self.provider_id = provider_id
            if retryable is not None:
                self.retryable = bool(retryable)
            self.retry_after = retry_after
            self.detail = detail
            self.stale = stale

        @property
        def user_message(self) -> str:
            return self.message

        def __str__(self) -> str:
            return f"{self.code}: {self.message}"

    _TICKER_RE = re.compile(r"^[A-Z0-9^][A-Z0-9.\-^]{0,11}$")

    def normalize_ticker(raw: Any) -> str:  # type: ignore[no-redef]
        """Frozen §4 rule: strip + upper-case, else ``CODE_INVALID_TICKER``."""
        text = str(raw or "").strip().upper()
        if not _TICKER_RE.match(text):
            raise OptionsProviderError(
                "Enter a ticker symbol (letters, digits, '.', '-' or '^').",
                code="PROVIDER_INVALID_TICKER",
            )
        return text

    CODE_PROTOCOL = "PROVIDER_PROTOCOL"  # type: ignore[assignment]


# --------------------------------------------------------------------------- #
# Severity palette (UI-owned; codes mapped per §6.1, colours match the app's
# single banner palette in views/strategy_view.py).
# --------------------------------------------------------------------------- #
_SEVERITY = {
    "error": ("#FDECEA", "#B71C1C", ft.Icons.ERROR_OUTLINE),
    "warning": ("#FFF8E1", "#8A6D00", ft.Icons.WARNING_AMBER_OUTLINED),
    "auth": ("#FFF4E5", "#8A5300", ft.Icons.LOCK_OUTLINE),
    "unavailable": ("#EEF3FB", "#1A3E6F", ft.Icons.INFO_OUTLINE),
}

_SEVERITY_BY_CODE = {
    "PROVIDER_INVALID_TICKER": "error",
    "PROVIDER_UNKNOWN_TICKER": "error",
    "PROVIDER_NO_OPTIONS": "error",
    "PROVIDER_UNKNOWN_EXPIRY": "error",
    "PROVIDER_EMPTY_CHAIN": "warning",
    "PROVIDER_RATE_LIMITED": "warning",
    "PROVIDER_NETWORK": "warning",
    "PROVIDER_NOT_AUTHENTICATED": "auth",
    "PROVIDER_FORBIDDEN": "error",
    "PROVIDER_PROTOCOL": "error",
    "PROVIDER_UNAVAILABLE": "unavailable",
    "PROVIDER_UNSUPPORTED": "unavailable",
    "PROVIDER_UNKNOWN_ID": "error",
}

_STALE_NOTE = " Showing the last cached chain."


def _severity_for(code: str) -> tuple[str, str, ft.Icons]:
    return _SEVERITY.get(_SEVERITY_BY_CODE.get(code, "error"), _SEVERITY["error"])


def _expiry_label(expiry: date) -> str:
    """``"2027-01-15 · 16d"`` — DTE appended only for future dates (§12.2)."""
    days = (expiry - date.today()).days
    iso = expiry.isoformat()
    return f"{iso} · {days}d" if days >= 0 else iso


# --------------------------------------------------------------------------- #
# Screen state (§12.2 — attribute names frozen for tests)
# --------------------------------------------------------------------------- #
@dataclass
class ChainScreenState:
    ticker: str = DEFAULT_TICKER
    provider_id: str = ""
    expirations: "tuple[date, ...]" = ()
    expiry: "date | None" = None
    chain: "OptionsChain | None" = None
    loading: bool = False
    error: "OptionsProviderError | None" = None
    request_seq: int = 0


class ChainScreen:
    """Owns the controls and the §12.2 state machine for one mount of /chain."""

    def __init__(self, page: ft.Page, state: Any, service: Any) -> None:
        self.page = page
        self.app_state = state
        self.service = service
        self.state = ChainScreenState()

        self.providers: "tuple[ProviderInfo, ...]" = (
            tuple(service.list_providers()) if service is not None else ()
        )
        self._display_names = {p.id: p.display_name for p in self.providers}

        self.state.provider_id = service.active_id if service is not None else ""

        # Controls (frozen keys, §12.3).
        self.provider_select = build_provider_selector(
            self.providers, self.state.provider_id, self.on_provider_change
        )
        self.ticker_field = ft.TextField(
            key="chain-ticker-field",
            label="Ticker",
            value=self.state.ticker,
            width=120,
            dense=True,
            on_submit=self.on_load_click,
        )
        self.load_button = ft.FilledButton(
            "Load chain", key="chain-load-button", icon=ft.Icons.SEARCH, on_click=self.on_load_click
        )
        self.expiry_select = ft.Dropdown(
            key="chain-expiry-select",
            label="Expiry",
            width=210,
            dense=True,
            disabled=True,
            options=[],
            on_select=self.on_expiry_change,
        )
        self.refresh_button = ft.Button(
            "Refresh", key="chain-refresh-button", icon=ft.Icons.REFRESH, on_click=self.on_refresh_click
        )
        self.loading_ring = ft.ProgressRing(
            key="chain-loading", width=16, height=16, stroke_width=2, visible=False
        )

        self.source_line = ft.Text("", key="chain-source-line", size=12, color=ft.Colors.GREY_800, visible=False)

        self.error_icon = ft.Icon(ft.Icons.ERROR_OUTLINE, size=15)
        self.error_text = ft.Text("", key="chain-error", size=12, expand=True)
        self.error_slot = ft.Container(
            key="chain-error-slot",
            visible=False,
            border_radius=4,
            padding=ft.Padding.symmetric(horizontal=8, vertical=5),
            content=ft.Row(spacing=8, controls=[self.error_icon, self.error_text]),
        )

        self.notice_text = ft.Text("", key="chain-notice", size=12, color=ft.Colors.GREY_700, visible=False)
        self.panels_holder = ft.Container(key="chain-panels-holder", visible=False)
        self.table_slot = ft.Container(
            key="chain-table-slot",
            expand=True,
            content=ft.Column(
                key="chain-body",
                expand=True,
                spacing=8,
                scroll=ft.ScrollMode.AUTO,
                controls=[self.notice_text, self.panels_holder],
            ),
        )

        self.toolbar = ft.Row(
            wrap=True,
            spacing=8,
            run_spacing=8,
            controls=[
                self.provider_select,
                self.ticker_field,
                self.load_button,
                ft.VerticalDivider(width=1),
                self.expiry_select,
                self.refresh_button,
                self.loading_ring,
            ],
        )

        self.root = ft.Column(
            key="chain-root",
            expand=True,
            spacing=12,
            controls=[
                ft.Text(TITLE, key="chain-title", size=18, weight=ft.FontWeight.BOLD),
                self.toolbar,
                self.source_line,
                self.error_slot,
                self.table_slot,
            ],
        )
        self.render()

    # ------------------------------------------------------------------ build
    def build(self) -> ft.Control:
        return self.root

    # ------------------------------------------------------------- operations
    async def load_current(self) -> None:
        """Full load: expirations for the field's ticker, then the nearest chain."""
        await self._perform(full=True)

    async def refresh_chain(self) -> None:
        """Re-fetch the displayed expiry only (skips ``list_expirations``)."""
        await self._perform(full=False)

    async def _perform(self, *, full: bool) -> None:
        if self.service is None:
            self.render()
            self.page.update()
            return

        self.state.request_seq += 1
        seq = self.state.request_seq
        try:
            provider_id = self.provider_select.value or self.state.provider_id
            ticker = normalize_ticker(self.ticker_field.value)
            self.ticker_field.value = ticker
            self.state.ticker = ticker

            self.state.loading = True
            self.state.error = None
            self.render()
            self.page.update()

            expiry = self.state.expiry
            if full:
                expirations = tuple(await self.service.list_expirations(ticker, provider_id=provider_id))
                if seq != self.state.request_seq:
                    return  # superseded by a newer request — discard silently
                self.state.expirations = expirations
                chosen = (
                    self.state.expiry
                    if self.state.expiry in expirations
                    else (expirations[0] if expirations else None)
                )
                self.state.expiry = chosen
                self._rebuild_expiry_options(chosen)
                self.render()
                self.page.update()
                if chosen is None:
                    self.state.loading = False
                    self.render()
                    self.page.update()
                    return
                expiry = chosen
            else:
                raw = self.expiry_select.value
                if raw:
                    try:
                        expiry = date.fromisoformat(str(raw))
                        self.state.expiry = expiry  # keep state aligned with the dropdown
                    except ValueError:
                        pass  # keep the state expiry; keys are always ISO dates

            if expiry is None:
                # Nothing selected (defensive): fall back to a full load.
                await self.load_current()
                return

            chain = await self.service.get_chain(ticker, expiry, provider_id=provider_id)
            if seq != self.state.request_seq:
                return
            self.state.chain = chain
            self.state.loading = False
            self.state.error = None
        except OptionsProviderError as exc:
            self._handle_error(exc, seq)
            return
        except Exception as exc:  # noqa: BLE001 - §6.2 rule 5: wrap, never traceback
            log.exception("Unexpected options-chain failure")
            self._handle_error(
                OptionsProviderError(
                    "Unexpected provider failure",
                    code=CODE_PROTOCOL,
                    provider_id=self.state.provider_id or None,
                    detail=type(exc).__name__,
                ),
                seq,
            )
            return
        self.render()
        self.page.update()

    def _handle_error(self, exc: OptionsProviderError, seq: int) -> None:
        if seq != self.state.request_seq:
            return  # a newer request owns the screen now
        self.state.loading = False
        self.state.error = exc
        self.render()
        self.page.update()

    def on_provider_change(self, new_id: str) -> None:
        """Selector callback (§12.2): swap provider, persist, re-fetch."""
        if self.service is None or not new_id:
            return
        previous = self.state.provider_id
        self.state.provider_id = new_id
        # Keep the control aligned with the state: the framework sets ``value``
        # before ``on_select`` in real usage, but programmatic switches (tests,
        # future deep links) must not read a stale pin in ``load_current``.
        self.provider_select.value = new_id
        self.state.chain = None  # never show the old provider's chain under the new name
        self.state.error = None
        try:
            self.service.set_active_provider(new_id)
        except OptionsProviderError as exc:
            self.state.provider_id = previous
            self.provider_select.value = previous
            self.state.error = exc
            self.state.loading = False
            self.render()
            self.page.update()
            return
        self.page.run_task(self.load_current)

    def on_expiry_change(self, _event: Any = None) -> None:
        if self.service is None:
            return
        self.page.run_task(self.refresh_chain)

    def on_load_click(self, _event: Any = None) -> None:
        if self.service is None:
            return
        self.page.run_task(self.load_current)

    def on_refresh_click(self, _event: Any = None) -> None:
        self.on_load_click()

    # ----------------------------------------------------------------- render
    def _rebuild_expiry_options(self, chosen: "date | None") -> None:
        self.expiry_select.options = [
            ft.DropdownOption(key=d.isoformat(), text=_expiry_label(d))
            for d in self.state.expirations
        ]
        self.expiry_select.value = chosen.isoformat() if chosen is not None else None

    def _displayed_chain(self) -> "tuple[Any, bool]":
        """ ``(chain_or_None, dimmed)`` per the §12.5 rendering matrix."""
        st = self.state
        stale = getattr(st.error, "stale", None) if st.error is not None else None
        if stale is not None:
            return stale, True  # stale fallback renders dimmed next to the message
        if st.error is not None or st.chain is None:
            return None, False
        if st.chain.is_empty:
            return None, False
        return st.chain, st.loading  # previous tables stay at opacity 0.5 while loading

    def _source_line(self, chain: Any) -> str:
        flags = tuple(getattr(chain, "flags", ()) or ())
        pid = str(getattr(chain, "source", "") or "")
        name = self._display_names.get(pid) or pid or "Unknown source"
        parts = [name]
        expiry = getattr(chain, "expiry", None)
        if expiry is not None:
            parts.append(expiry.isoformat())
        price = getattr(chain, "underlying_price", None)
        price_text = f"{price:,.2f}" if isinstance(price, (int, float)) else EMPTY
        parts.append(f"{getattr(chain, 'underlying', '') or ''} @ {price_text}")
        as_of = getattr(chain, "as_of", None)
        if as_of is not None:
            parts.append(f"as of {as_of:%H:%M:%S} UTC")
        line = " · ".join(parts)
        for flag in ("CACHED", "STALE", "PARTIAL"):
            if flag in flags:
                line += f" · {flag}"
        return line

    def render(self) -> None:
        """Idempotent render driven purely by :class:`ChainScreenState` (§12.5)."""
        st = self.state
        service_missing = self.service is None
        no_providers = not service_missing and not self.providers
        controls_disabled = service_missing or no_providers or st.loading

        self.provider_select.disabled = controls_disabled
        self.ticker_field.disabled = controls_disabled
        self.load_button.disabled = controls_disabled
        self.refresh_button.disabled = controls_disabled
        self.expiry_select.disabled = controls_disabled or not st.expirations
        self.loading_ring.visible = st.loading

        # Error banner -------------------------------------------------------
        error = st.error
        if error is not None:
            bgcolor, fgcolor, icon = _severity_for(str(getattr(error, "code", "")))
            self.error_slot.bgcolor = bgcolor
            self.error_icon.name = icon
            self.error_icon.color = fgcolor
            self.error_text.color = fgcolor
            stale = getattr(error, "stale", None)
            suffix = _STALE_NOTE if stale is not None else ""
            self.error_text.value = f"{error.user_message}{suffix}"
            self.error_slot.visible = True
        else:
            self.error_slot.visible = False

        # Tables / notices ----------------------------------------------------
        displayed, dimmed = self._displayed_chain()
        if displayed is not None:
            self.panels_holder.content = build_chain_tables(displayed)
            self.panels_holder.opacity = 0.5 if dimmed else 1.0
            self.panels_holder.visible = True
            self.notice_text.visible = False
            self.source_line.value = self._source_line(displayed)
            self.source_line.visible = True
        else:
            self.panels_holder.visible = False
            self.source_line.visible = False
            if service_missing:
                message = "Options data service is not available in this session."
            elif no_providers:
                message = "No options data providers are registered."
            elif error is not None:
                message = "No chain to display."
            elif st.loading and st.chain is None:
                message = "Loading…"
            elif st.chain is not None and st.chain.is_empty:
                message = "No contracts for this expiry."
            elif not st.expirations and st.request_seq > 0:
                # Only claim "no expirations" once a load actually ran — the
                # pre-mount idle frame must stay silent, not alarming.
                message = f"No expirations listed for {st.ticker}."
            else:
                message = ""
            self.notice_text.value = message
            self.notice_text.visible = bool(message)


def build_chain_view(page: ft.Page) -> ft.Control:
    """Shell entry point for ``/chain`` (§12.1): build, expose, auto-load.

    Mirrors the Strategies view: the screen instance is published on
    ``state.chain_screen`` (dynamic attribute, same pattern as
    ``state.live_service`` / ``state.contract_table``) so widget tests and the
    IB-status plumbing can reach it.  Auto-load schedules ``load_current()``
    whenever a :class:`ChainService` is attached (§12.2 mount row).
    """
    state = get_state()
    service = getattr(state, "chain_service", None)
    screen = ChainScreen(page, state, service)
    state.chain_screen = screen
    control = screen.build()
    if service is not None:
        page.run_task(screen.load_current)
    return control