"""``ChainService`` — the async façade the UI talks to (§11, frozen).

Mirrors ``market/service.py``: owns the async boundary (every blocking provider
call runs in ``asyncio.to_thread``), the active selection and the single-flight
map; holds no domain data of its own.  Providers stay synchronous; only this
class is ``async`` (§3.1 layer rules).
"""

from __future__ import annotations

import asyncio
import logging
from datetime import date
from pathlib import Path

from .config import ProviderConfig, load_provider_config, save_active_provider
from .errors import CODE_PROTOCOL, CODE_UNAVAILABLE, CODE_UNKNOWN_PROVIDER, OptionsProviderError
from .models import OptionsChain, ProviderInfo, coerce_expiry
from .registry import ProviderRegistry

__all__ = ["ChainService"]


class ChainService:
    """Selection + threading boundary for options-chain providers."""

    def __init__(
        self,
        registry: ProviderRegistry,
        *,
        active_id: str | None = None,
        config: ProviderConfig | None = None,
        persist: bool = True,
        config_root: str | Path | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        if not registry.ids():
            raise OptionsProviderError(
                "no options providers registered", code=CODE_UNAVAILABLE
            )
        self.registry = registry
        self._persist = bool(persist)
        self._config_root = config_root
        # ``config_root`` anchors both the load and the save of the selection.
        self.config = (
            config if config is not None else load_provider_config(root=config_root)
        )
        self.log = logger or logging.getLogger(__name__)
        self._warnings: list[str] = []
        # Single-flight map: touched only from coroutines on the service's own
        # event loop, so no lock is needed (worker threads never see it).
        self._inflight: dict[tuple, asyncio.Future] = {}

        requested = active_id if active_id is not None else self.config.active_provider
        resolved = self._resolve(str(requested))
        self._active_id = resolved
        if str(requested) != resolved:
            warning = (
                f"Unknown options provider {requested!r} in configuration "
                f"— using {resolved!r}."
            )
            self._warnings.append(warning)
            self.log.warning("%s (registry: %s)", warning, ", ".join(registry.ids()))

    # ------------------------------------------------------------------ selection
    def _resolve(self, requested: str) -> str:
        """Requested id -> registered id: itself, else "ib", else the first (§11.1)."""
        if self.registry.has(requested):
            return requested
        if self.registry.has("ib"):
            return "ib"
        return self.registry.ids()[0]

    @property
    def active_id(self) -> str:
        return self._active_id

    @property
    def warnings(self) -> tuple[str, ...]:
        """Configuration fallbacks noticed at construction (UI may surface them)."""
        return tuple(self._warnings)

    def list_providers(self) -> tuple[ProviderInfo, ...]:
        """Sync, no network, never raises (§7)."""
        return self.registry.list_providers()

    def set_active_provider(self, provider_id: str) -> ProviderInfo:
        """Switch the selection and persist it. Unknown id -> CODE_UNKNOWN_PROVIDER."""
        if not self.registry.has(provider_id):
            raise OptionsProviderError(
                f"Unknown options data provider {provider_id!r}",
                code=CODE_UNKNOWN_PROVIDER,
                provider_id=provider_id,
            )
        self._active_id = provider_id
        if self._persist:
            # Failure to write only logs inside providers.config — the UI must
            # not crash because a preference could not be persisted (§10.2).
            save_active_provider(provider_id, root=self._config_root)
        for info in self.list_providers():
            if info.id == provider_id:
                return info
        return ProviderInfo(id=provider_id, display_name=provider_id)

    # ----------------------------------------------------------------------- data
    async def list_expirations(
        self, ticker: str, *, provider_id: str | None = None
    ) -> tuple[date, ...]:
        pid = provider_id or self.active_id
        provider = await self._provider(pid)
        return await self._run(
            ("exp", pid, ticker), provider.list_expirations, ticker, provider_id=pid
        )

    async def get_chain(
        self, ticker: str, expiry: date, *, provider_id: str | None = None
    ) -> OptionsChain:
        pid = provider_id or self.active_id
        provider = await self._provider(pid)
        exp = coerce_expiry(expiry)  # local validation before any worker thread
        return await self._run(
            ("chain", pid, ticker, exp), provider.get_chain, ticker, exp, provider_id=pid
        )

    def clear_cache(self) -> None:
        """Drop every registered provider's cache (errors ignored)."""
        for provider_id in self.registry.ids():
            try:
                self.registry.get(provider_id).clear_cache()
            except Exception:  # noqa: BLE001 - clearing is best-effort
                self.log.debug("could not clear the cache of %r", provider_id, exc_info=True)

    # ------------------------------------------------------------------ internals
    async def _provider(self, provider_id: str):
        """Registry lookup that also wraps factory crashes into the error contract."""
        try:
            return self.registry.get(provider_id)
        except OptionsProviderError:
            raise
        except Exception as exc:  # noqa: BLE001 - wrapped per §6.2 rule 5
            self.log.exception("options provider %r failed to build", provider_id)
            raise OptionsProviderError(
                "Unexpected provider failure",
                code=CODE_PROTOCOL,
                provider_id=provider_id,
                detail=type(exc).__name__,
            ) from exc

    async def _run(self, key: tuple, func, *args, provider_id: str):
        """Single-flight worker-thread call with the §6.2 error wrapping.

        Two concurrent identical requests share one worker call; ``shield``
        keeps a cancelled awaiter from killing the shared task.
        """
        task = self._inflight.get(key)
        if task is None or task.done():
            task = asyncio.ensure_future(asyncio.to_thread(func, *args))

            def _pop(done: asyncio.Future, _key=tuple(key)) -> None:
                if self._inflight.get(_key) is done:
                    self._inflight.pop(_key, None)

            self._inflight[key] = task
            task.add_done_callback(_pop)
        try:
            return await asyncio.shield(task)
        except OptionsProviderError:
            raise  # provider errors propagate unchanged (same object)
        except Exception as exc:  # noqa: BLE001 - §6.2 rule 5
            self.log.exception("options provider %s failed unexpectedly", provider_id)
            raise OptionsProviderError(
                "Unexpected provider failure",
                code=CODE_PROTOCOL,
                provider_id=provider_id,
                detail=type(exc).__name__,
            ) from exc