"""Thread-safe monotonic TTL cache for provider data (§9.7, frozen).

One lock; injectable clock for tests.  Expired entries are **kept** (returned
as ``(value, False)``) so callers can use them as stale fallbacks until they
are overwritten or :meth:`clear` runs — the "never blank the screen" contract
of §6.2 rule 4.  On-disk caching is deliberately deferred (§17): v1 ships the
memory TTL only.
"""

from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Hashable

__all__ = ["TTLCache"]


@dataclass
class _Entry:
    value: Any
    expires_at: float


class TTLCache:
    """Thread-safe TTL map. One lock; monotonic clock (injectable for tests)."""

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        max_entries: int = 128,
    ) -> None:
        self._clock = clock
        self._max_entries = max(1, int(max_entries))
        self._entries: dict[Hashable, _Entry] = {}
        self._lock = threading.Lock()

    def get(self, key: Any) -> tuple[Any | None, bool]:
        """(value, fresh). Absent -> (None, False). Expired -> (value, False) so the
        caller can use it as a stale fallback."""
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                return None, False
            return entry.value, self._clock() < entry.expires_at

    def put(self, key: Any, value: Any, ttl_seconds: float) -> None:
        try:
            ttl = max(0.0, float(ttl_seconds))
        except (TypeError, ValueError):
            ttl = 0.0
        now = self._clock()
        with self._lock:
            # Assigning an existing key keeps its position: eviction stays
            # oldest-inserted-first even when a key is refreshed.
            self._entries[key] = _Entry(value=value, expires_at=now + ttl)
            while len(self._entries) > self._max_entries:
                oldest = next(iter(self._entries))
                del self._entries[oldest]

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)