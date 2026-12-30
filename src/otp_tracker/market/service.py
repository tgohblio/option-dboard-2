"""The live-data refresh loop.

One asyncio task started from ``main.py``; every blocking adapter call is pushed
to a worker thread.  Per tick (architecture spec §8.2):

1. rate-limit / cooldown gate,
2. session check (``/iserver/auth/status`` at most every 60 s) + ``ssodh/init``
   when the gateway reports the brokerage session is not established,
3. ``/tickle`` keepalive on its own cadence,
4. resolve at most five new contracts (and twenty per rolling minute),
5. one batched snapshot call (chunked inside the adapter) for up to 100 conids,
6. decode -> ``MarketState`` -> sink, then a single status update.

Errors never escape the loop; they become a :class:`ConnectionStatus` so the UI
can show a banner while keeping cached values on screen.
"""

from __future__ import annotations

import asyncio
import logging
import random
import time
from collections import deque
from contextlib import suppress
from dataclasses import replace
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Iterable, Mapping, Sequence

from ..models import MarketState
from . import decode
from .errors import (
    CODE_FORBIDDEN,
    CODE_GATEWAY_UNREACHABLE,
    CODE_PARTIAL_BATCH,
    CODE_RATE_LIMITED,
    CODE_SESSION_REQUIRED,
    CODE_STALE_DATA,
    CODE_TLS_ERROR,
    IbConfigError,
    IbError,
    IbForbidden,
    IbGatewayUnreachable,
    IbProtocolError,
    IbRateLimited,
    IbSessionRequired,
    IbTlsError,
)
from .port import (
    ConnectionState,
    ConnectionStatus,
    ContractRef,
    MarketDataPort,
    MarketSink,
    QuoteTarget,
    RefreshResult,
)
from .config import IbConfig

__all__ = [
    "LiveDataService",
    "DEFAULT_FIELDS",
    "UNDERLYING_FIELDS",
    "MAX_LEGS_PER_TICK",
    "RESOLUTION_BUDGET_PER_TICK",
    "RESOLUTION_BUDGET_PER_MINUTE",
]

#: 19 of IB's 50-field snapshot budget.
DEFAULT_FIELDS: tuple[str, ...] = (
    "31",
    "84",
    "85",
    "86",
    "88",
    "7635",
    "7633",
    "7308",
    "7309",
    "7310",
    "7311",
    "7638",
    "82",
    "83",
    "70",
    "71",
    "87",
    "6509",
    "6119",
)
UNDERLYING_FIELDS: tuple[str, ...] = ("31", "6509", "55")

MAX_LEGS_PER_TICK = 100
RESOLUTION_BUDGET_PER_TICK = 5
RESOLUTION_BUDGET_PER_MINUTE = 20
_AUTH_RECHECK_SECONDS = 60.0
_MIN_REFRESH_SECONDS = 5.0
_MAX_REFRESH_SECONDS = 300.0
#: Cadence used while a confirmed strategy is being watched.  The service loop
#: is single-threaded, so this is a scheduling change only — the tick guard and
#: the single-flight lock in ``refresh_once`` still prevent overlap.
_FOCUS_INTERVAL_SECONDS = 1.0
#: §8.7: a quote older than this is "very stale" and drives the stale banner.
_VERY_STALE_SECONDS = 900.0


class LiveDataService:
    """Async refresh loop driving the dashboard's live marks."""

    def __init__(
        self,
        sink: MarketSink,
        adapter: MarketDataPort,
        config: IbConfig,
        *,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], Awaitable[None]] = asyncio.sleep,
        wall_clock: Callable[[], float] = time.time,
        random_source: Callable[[], float] = random.random,
        logger: logging.Logger | None = None,
    ) -> None:
        self.sink = sink
        self.adapter = adapter
        self.config = config
        self._clock = clock
        self._sleep = sleep
        self._wall_clock = wall_clock
        self._random = random_source
        self.log = logger or logging.getLogger(__name__)

        self._refresh_seconds = float(config.refresh_seconds)
        self._source = getattr(adapter, "source_name", "ib")
        self._status = ConnectionStatus(
            state=ConnectionState.DISABLED
            if config.mode == "off"
            else ConnectionState.CONNECTING,
            message="Live data disabled (IB_MODE=off)"
            if config.mode == "off"
            else "Connecting to IB…",
        )

        self._lock = asyncio.Lock()
        self._task: Any = None
        self._stop_event: asyncio.Event | None = None
        self._running = False

        self._auth: Any = None
        self._next_auth_check = 0.0
        self._last_tickle: float | None = None
        self._cooldown_until = 0.0
        self._resolved: dict[str, ContractRef] = {}
        self._resolution_times: deque[float] = deque()
        self._cursor = 0
        self._last_success: datetime | None = None
        #: Legs watched after a strategy is confirmed.  Empty means "refresh the
        #: whole book on the normal cadence".
        self._focus_ids: set[str] = set()
        self._wake: asyncio.Event | None = None

    # ------------------------------------------------------------------ status
    @property
    def status(self) -> ConnectionStatus:
        return self._status

    @property
    def refresh_seconds(self) -> float:
        return self._refresh_seconds

    @property
    def is_focused(self) -> bool:
        """True while a confirmed strategy is being watched at the fast cadence."""
        return bool(self._focus_ids)

    @property
    def focused_leg_ids(self) -> frozenset[str]:
        return frozenset(self._focus_ids)

    def focus_legs(self, leg_ids: Iterable[str]) -> bool:
        """Watch ``leg_ids`` on a ~1 s cadence until :meth:`clear_focus`.

        Returns False (and leaves the current mode untouched) when the ids are
        empty, live data is disabled, or none of the ids is quotable right now.
        The loop is never started twice: this only retargets the single running
        loop and wakes it for an immediate tick.
        """
        ids = {str(leg_id) for leg_id in leg_ids if leg_id}
        if not ids or self.config.mode == "off":
            return False
        try:
            targets = list(self.sink.quote_targets())
        except Exception:  # noqa: BLE001 - a broken sink must not block confirmation
            self.log.exception("could not read quote targets for live focus")
            return False
        if not any(target.leg_id in ids for target in targets):
            return False
        self._focus_ids = ids
        self._ensure_wake().set()
        return True

    def clear_focus(self) -> bool:
        """Return to the normal cadence/target set.  Returns True if focused."""
        if not self._focus_ids:
            return False
        self._focus_ids = set()
        self._ensure_wake().set()
        return True

    def _ensure_wake(self) -> asyncio.Event:
        if self._wake is None:
            self._wake = asyncio.Event()
        return self._wake

    def set_refresh_seconds(self, seconds: float) -> float:
        """Runtime override from the IB dialog (clamped to 5–300 s)."""
        try:
            value = float(seconds)
        except (TypeError, ValueError):
            value = self.config.refresh_seconds
        self._refresh_seconds = max(_MIN_REFRESH_SECONDS, min(value, _MAX_REFRESH_SECONDS))
        return self._refresh_seconds

    # --------------------------------------------------------------- lifecycle
    def start(self, page: Any) -> None:
        """Schedule :meth:`run` on the Flet page loop; starting twice is a no-op."""
        if self._task is not None:
            return
        self._stop_event = asyncio.Event()
        self._task = page.run_task(self.run)

    async def run(self) -> None:
        if self._running:
            return
        self._running = True
        stop = self._stop_event or asyncio.Event()
        wake = self._ensure_wake()
        wake.clear()
        try:
            while not stop.is_set():
                await self.refresh_once()
                if self.is_focused:
                    delay = _FOCUS_INTERVAL_SECONDS
                else:
                    delay = 60.0 if self.config.mode == "off" else self._next_delay()
                # A focus change (or clear) sets ``wake`` and ticks immediately;
                # otherwise the loop waits out the normal cadence.
                await self._wait(stop, delay, wake)
                wake.clear()
        except asyncio.CancelledError:
            raise
        finally:
            self._running = False

    async def stop(self) -> None:
        """Cancel the loop and await it; safe to call when never started."""
        self.clear_focus()
        if self._stop_event is not None:
            self._stop_event.set()
        task, self._task = self._task, None
        await self._await_background_task(task)
        self._running = False
        self._set_status(
            ConnectionStatus(state=ConnectionState.DISABLED, message="IB refresh stopped")
        )

    async def _await_background_task(self, task: Any) -> None:
        """Await an asyncio task; tolerate Flet's non-asyncio ``run_task`` handles.

        ``page.run_task`` returns an ``asyncio.Future`` on some backends and a
        ``concurrent.futures.Future`` on others; only the former is awaitable.
        For the latter we request cancellation and let ``run()`` notice the stop
        event (it races the sleep), which keeps shutdown non-blocking.
        """
        if task is None:
            return
        if asyncio.iscoroutine(task):
            # A parked, never-awaited coroutine (stub pages): close it cleanly.
            with suppress(Exception):
                task.close()
            return
        if asyncio.isfuture(task):
            if not task.done():
                task.cancel()
                try:
                    await task
                except asyncio.CancelledError:
                    pass
                except Exception:  # noqa: BLE001 - shutdown must never crash the UI
                    self.log.exception("Unhandled error while stopping the IB refresh task")
            return
        cancel = getattr(task, "cancel", None)
        if callable(cancel):
            with suppress(Exception):
                cancel()

    # ------------------------------------------------------------------- ticks
    async def refresh_once(self) -> RefreshResult:
        """Run one iteration; concurrent callers get ``skipped=True``."""
        if self._lock.locked():
            return RefreshResult(skipped=True)
        async with self._lock:
            started = self._clock()
            try:
                fetched, resolved, failed = await self._tick()
            except asyncio.CancelledError:
                raise
            except IbError as exc:
                self._handle_error(exc)
                fetched, resolved, failed = 0, 0, 0
            except Exception:  # noqa: BLE001 - the loop must survive any bug
                self.log.exception("Unexpected error in the IB refresh tick")
                self._handle_error(IbProtocolError("Unexpected error in the IB refresh loop"))
                fetched, resolved, failed = 0, 0, 0
            duration = max(0, int(round((self._clock() - started) * 1000.0)))
            return RefreshResult(
                fetched=fetched, resolved=resolved, failed=failed, duration_ms=duration
            )

    async def _tick(self) -> tuple[int, int, int]:
        if self.config.mode == "off":
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.DISABLED,
                    message="Live data disabled (IB_MODE=off)",
                )
            )
            return 0, 0, 0

        now = self._clock()
        if now < self._cooldown_until:
            remaining = self._cooldown_until - now
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.RATE_LIMITED,
                    code=CODE_RATE_LIMITED,
                    message=f"IB rate limit — retrying in {remaining:.0f}s",
                    retry_in=remaining,
                )
            )
            return 0, 0, 0

        if not await self._ensure_session(now):
            return 0, 0, 0

        if self._last_tickle is None or now - self._last_tickle >= self.config.tickle_seconds:
            try:
                await self._run_blocking(self.adapter.keepalive)
            except IbError as exc:  # a failed keepalive must not stop the quotes
                self.log.warning("IB /tickle failed: %s", exc.code)
            self._last_tickle = now

        targets = list(self.sink.quote_targets())
        if self._focus_ids:
            # Confirmed strategy: only the watched legs are quoted, so a slow
            # response cannot delay or crowd out the rest of the book.
            targets = [target for target in targets if target.leg_id in self._focus_ids]
        received = datetime.fromtimestamp(self._wall_clock(), tz=timezone.utc)
        if not targets:
            self._mark_success(received)
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.LIVE,
                    message="IB connected · no option legs to refresh",
                    updated_at=received.isoformat(),
                    last_success_at=self._last_success.isoformat() if self._last_success else None,
                )
            )
            return 0, 0, 0

        resolved_count, unresolved = await self._resolve_targets(targets, now)
        conid_map, missing_conid = self._group_by_conid(targets, unresolved)
        batch = self._batch(conid_map)

        raw: Mapping[int, Any] = {}
        underlying_prices: dict[int, float] = {}
        if batch:
            raw = await self._run_blocking(self.adapter.snapshots, batch, DEFAULT_FIELDS)
            underlying_ids = self._underlying_ids(conid_map, batch)
            if underlying_ids:
                underlying_raw = await self._run_blocking(
                    self.adapter.snapshots, underlying_ids, UNDERLYING_FIELDS
                )
                for conid, quote in underlying_raw.items():
                    price = decode.decode_underlying_price(quote, self.config.quote_mode)
                    if price is not None:
                        underlying_prices[conid] = price

        updates: dict[str, MarketState] = {}
        fetched = 0
        missing_quotes = 0
        for conid in batch:
            quote = raw.get(conid)
            if quote is None:
                missing_quotes += len(conid_map.get(conid, ()))
                continue
            for target in conid_map.get(conid, ()):
                ref = self._resolved.get(target.osi)
                multiplier = (ref.multiplier if ref else target.multiplier) or 100
                underlying_conid = (
                    ref.underlying_conid if ref and ref.underlying_conid else target.underlying_conid
                )
                market = decode.decode_market_state(
                    quote,
                    multiplier=multiplier,
                    quote_mode=self.config.quote_mode,
                    source=self._source,
                    received_at=received,
                    underlying_conid=underlying_conid,
                )
                price = underlying_prices.get(underlying_conid) if underlying_conid else None
                if price is not None:
                    market = replace(market, underlying_price=price)
                updates[target.leg_id] = market
                fetched += 1

        for target in missing_conid:
            # Preserve a cached mark if the leg already had one; otherwise the
            # row must read UNRESOLVED rather than a fabricated value.
            if target.has_mark:
                continue
            updates[target.leg_id] = MarketState(
                conid=None,
                multiplier=target.multiplier or 100,
                state="UNRESOLVED",
                source=self._source,
                received_at=received.isoformat(),
                error="IB_CONTRACT_UNRESOLVED",
            )

        if updates:
            self._deliver(updates)

        stale = sum(
            1
            for market in updates.values()
            if decode.is_stale(
                market.as_of, market.received_at, self.config.stale_after, now=received
            )
        )
        failed = missing_quotes + len(missing_conid)
        if fetched:
            self._mark_success(received)
        self._set_status(
            self._status_for(
                fetched=fetched,
                failed=failed,
                unresolved=len(missing_conid),
                stale=stale,
                total=len(targets),
                received=received,
                oldest_as_of=self._oldest_as_of(updates),
            )
        )
        return fetched, resolved_count, failed

    # --------------------------------------------------------------- internals
    async def _ensure_session(self, now: float) -> bool:
        """Check the gateway session; initialise the brokerage session if needed."""
        if self._auth is not None and now < self._next_auth_check:
            if self._auth.authenticated and self._auth.connected:
                return True
            if not self._auth.authenticated:
                # Never poll quotes with a known-unauthenticated session (§8.2).
                self._set_status(
                    ConnectionStatus(
                        state=ConnectionState.AUTH_REQUIRED,
                        code=CODE_SESSION_REQUIRED,
                        message="IB session not authenticated — log in to the gateway",
                        detail=getattr(self._auth, "message", None),
                        retry_in=max(0.0, self._next_auth_check - now),
                        last_success_at=self._last_success.isoformat() if self._last_success else None,
                    )
                )
                return False
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.DEGRADED,
                    code=CODE_GATEWAY_UNREACHABLE,
                    message="IB session is not connected",
                    detail=getattr(self._auth, "message", None),
                )
            )
            return False

        auth = await self._run_blocking(self.adapter.auth_status)
        self._auth = auth
        self._next_auth_check = now + _AUTH_RECHECK_SECONDS

        if not auth.authenticated:
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.AUTH_REQUIRED,
                    code=CODE_SESSION_REQUIRED,
                    message="IB session not authenticated — log in to the gateway",
                    detail=getattr(auth, "message", None),
                    retry_in=_AUTH_RECHECK_SECONDS,
                    last_success_at=self._last_success.isoformat() if self._last_success else None,
                )
            )
            return False

        if getattr(auth, "established", None) is False:
            auth = await self._run_blocking(self.adapter.init_brokerage_session)
            self._auth = auth
            if not auth.authenticated or getattr(auth, "established", None) is False:
                self._set_status(
                    ConnectionStatus(
                        state=ConnectionState.AUTH_REQUIRED,
                        code=CODE_SESSION_REQUIRED,
                        message="IB brokerage session could not be established",
                        detail=getattr(auth, "message", None),
                        retry_in=_AUTH_RECHECK_SECONDS,
                    )
                )
                return False

        if not auth.connected:
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.DEGRADED,
                    code=CODE_GATEWAY_UNREACHABLE,
                    message="IB session is not connected",
                    detail=getattr(auth, "message", None),
                )
            )
            return False
        return True

    async def _resolve_targets(
        self, targets: Sequence[QuoteTarget], now: float
    ) -> tuple[int, list[QuoteTarget]]:
        resolved_count = 0
        attempts = 0
        unresolved: list[QuoteTarget] = []
        for target in targets:
            if target.conid is not None:
                continue
            known = self._resolved.get(target.osi)
            if known is not None:
                continue
            if attempts >= RESOLUTION_BUDGET_PER_TICK or not self._minute_budget_ok(now):
                unresolved.append(target)
                continue
            attempts += 1
            try:
                ref = await self._run_blocking(self.adapter.resolve_option, target.osi)
            except IbError as exc:
                self.log.info("IB contract unresolved for %s (%s)", target.osi, exc.code)
                unresolved.append(target)
                continue
            self._resolved[ref.osi] = ref
            self._resolution_times.append(now)
            resolved_count += 1
        return resolved_count, unresolved

    def _minute_budget_ok(self, now: float) -> bool:
        while self._resolution_times and now - self._resolution_times[0] > 60.0:
            self._resolution_times.popleft()
        return len(self._resolution_times) < RESOLUTION_BUDGET_PER_MINUTE

    def _group_by_conid(
        self, targets: Sequence[QuoteTarget], unresolved: Sequence[QuoteTarget]
    ) -> tuple[dict[int, list[QuoteTarget]], list[QuoteTarget]]:
        skipped = {id(target) for target in unresolved}
        conid_map: dict[int, list[QuoteTarget]] = {}
        missing: list[QuoteTarget] = list(unresolved)
        for target in targets:
            if id(target) in skipped:
                continue
            conid = target.conid
            if conid is None:
                ref = self._resolved.get(target.osi)
                conid = ref.conid if ref else None
            if conid is None:
                missing.append(target)
                continue
            conid_map.setdefault(conid, []).append(target)
        return conid_map, missing

    def _batch(self, conid_map: Mapping[int, Any]) -> list[int]:
        """Round-robin at 100 conids/tick so no leg ages more than ceil(n/100) ticks."""
        conids = list(conid_map)
        if len(conids) <= MAX_LEGS_PER_TICK:
            self._cursor = 0
            return conids
        start = self._cursor % len(conids)
        rotated = conids[start:] + conids[:start]
        self._cursor = (start + MAX_LEGS_PER_TICK) % len(conids)
        return rotated[:MAX_LEGS_PER_TICK]

    def _underlying_ids(
        self, conid_map: Mapping[int, Sequence[QuoteTarget]], batch: Sequence[int]
    ) -> list[int]:
        ids: list[int] = []
        for conid in batch:
            for target in conid_map.get(conid, ()):
                ref = self._resolved.get(target.osi)
                underlying = (
                    ref.underlying_conid if ref and ref.underlying_conid else target.underlying_conid
                )
                if underlying and underlying not in ids:
                    ids.append(underlying)
        return ids

    def _deliver(self, updates: Mapping[str, MarketState]) -> None:
        try:
            self.sink.on_market_update(updates)
        except Exception:  # noqa: BLE001 - a UI error must not kill the loop
            self.log.exception("market sink rejected an update")

    def _set_status(self, status: ConnectionStatus) -> None:
        self._status = status
        try:
            self.sink.on_market_status(status)
        except Exception:  # noqa: BLE001
            self.log.exception("market sink rejected a status update")

    def _mark_success(self, received: datetime) -> None:
        self._last_success = received

    def _status_for(
        self,
        *,
        fetched: int,
        failed: int,
        unresolved: int,
        stale: int,
        total: int,
        received: datetime,
        oldest_as_of: datetime | None = None,
    ) -> ConnectionStatus:
        stamp = received.strftime("%H:%M:%S")
        common = {
            "fetched": fetched,
            "failed": failed,
            "unresolved": unresolved,
            "stale": stale,
            "updated_at": received.isoformat(),
            "last_success_at": self._last_success.isoformat() if self._last_success else None,
        }
        very_stale = (
            oldest_as_of is not None
            and (received - oldest_as_of).total_seconds() > _VERY_STALE_SECONDS
        )
        if failed == 0 and stale == 0 and not very_stale:
            prefix = "fixture data (no live IB)" if self._source == "fixture" else "IB LIVE"
            return ConnectionStatus(
                state=ConnectionState.LIVE, message=f"{prefix} · updated {stamp}", **common
            )
        code = CODE_PARTIAL_BATCH if failed else CODE_STALE_DATA
        parts = []
        if very_stale and oldest_as_of is not None:
            parts.append(f"market data stale since {oldest_as_of.strftime('%H:%M:%S')}")
        if failed:
            parts.append(f"{failed} of {total} quote(s) failed")
        if stale:
            parts.append(f"{stale} stale quote(s)")
        if unresolved:
            parts.append(f"{unresolved} contract(s) unresolved")
        return ConnectionStatus(
            state=ConnectionState.DEGRADED, code=code, message=" · ".join(parts), **common
        )

    @staticmethod
    def _oldest_as_of(updates: Mapping[str, MarketState]) -> datetime | None:
        values: list[datetime] = []
        for market in updates.values():
            stamp = getattr(market, "as_of", None)
            if not stamp:
                continue
            try:
                parsed = datetime.fromisoformat(str(stamp))
            except ValueError:
                continue
            values.append(parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc))
        return min(values) if values else None

    def _handle_error(self, exc: IbError) -> None:
        now = self._clock()
        suffix = f" ({exc.code})"
        if isinstance(exc, IbSessionRequired):
            self._next_auth_check = now + _AUTH_RECHECK_SECONDS
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.AUTH_REQUIRED,
                    code=CODE_SESSION_REQUIRED,
                    message="IB session not authenticated — log in to the gateway",
                    retry_in=_AUTH_RECHECK_SECONDS,
                )
            )
        elif isinstance(exc, IbRateLimited):
            wait = exc.retry_after if exc.retry_after and exc.retry_after > 0 else 60.0
            self._cooldown_until = max(self._cooldown_until, now + wait)
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.RATE_LIMITED,
                    code=CODE_RATE_LIMITED,
                    message=f"IB rate limit — retrying in {wait:.0f}s",
                    retry_in=wait,
                )
            )
        elif isinstance(exc, IbTlsError):
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.OFFLINE,
                    code=CODE_TLS_ERROR,
                    message="IB gateway TLS verification failed",
                    detail="Trust the gateway CA via IB_CA_CERT_PATH",
                )
            )
        elif isinstance(exc, IbGatewayUnreachable):
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.OFFLINE,
                    code=CODE_GATEWAY_UNREACHABLE,
                    message=f"IB gateway unreachable{suffix}",
                )
            )
        elif isinstance(exc, IbForbidden):
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.DEGRADED,
                    code=CODE_FORBIDDEN,
                    message=f"IB refused the request{suffix}",
                )
            )
        elif isinstance(exc, IbConfigError):
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.DEGRADED,
                    code=exc.code,
                    message=f"IB configuration problem{suffix}",
                )
            )
        else:
            self._set_status(
                ConnectionStatus(
                    state=ConnectionState.DEGRADED,
                    code=exc.code,
                    message=f"IB request failed{suffix}",
                )
            )
        self.log.warning("IB tick failed: %s", exc)

    async def _run_blocking(self, func: Callable[..., Any], *args: Any) -> Any:
        return await asyncio.to_thread(func, *args)

    def _next_delay(self) -> float:
        jitter = 0.9 + 0.2 * float(self._random())
        return max(_MIN_REFRESH_SECONDS, self._refresh_seconds * jitter)

    async def _wait(
        self,
        stop: asyncio.Event,
        delay: float,
        wake: asyncio.Event | None = None,
    ) -> None:
        """Sleep ``delay`` but wake immediately when ``stop`` or ``wake`` is set."""
        if delay <= 0:
            return
        waiter = asyncio.ensure_future(stop.wait())
        watchers: list[asyncio.Future] = [waiter, asyncio.ensure_future(self._sleep(delay))]
        if wake is not None:
            watchers.append(asyncio.ensure_future(wake.wait()))
        try:
            await asyncio.wait(set(watchers), return_when=asyncio.FIRST_COMPLETED)
        finally:
            for pending in watchers:
                if not pending.done():
                    pending.cancel()
                    try:
                        await pending
                    except asyncio.CancelledError:
                        pass
