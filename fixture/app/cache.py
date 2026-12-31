from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Awaitable, Callable

from .config import default_clock


@dataclass
class _CacheEntry:
    value: Any
    expires_at: float


class AsyncTTLCache:
    """In-process async TTL cache for auth lookups and endpoint configs."""

    def __init__(
        self,
        default_ttl: float = 60.0,
        clock: Callable[[], float] = default_clock,
    ) -> None:
        self.default_ttl = default_ttl
        self._clock = clock
        self._store: dict[str, _CacheEntry] = {}
        self.hits = 0
        self.misses = 0

    async def get(self, key: str) -> Any | None:
        entry = self._store.get(key)
        if entry is None:
            self.misses += 1
            return None
        if self._clock() >= entry.expires_at:
            self._store.pop(key, None)
            self.misses += 1
            return None
        self.hits += 1
        return entry.value

    async def set(self, key: str, value: Any, ttl: float | None = None) -> None:
        effective_ttl = self.default_ttl if ttl is None else ttl
        if effective_ttl <= 0:
            self._store.pop(key, None)
            return
        self._store[key] = _CacheEntry(
            value=value,
            expires_at=self._clock() + effective_ttl,
        )

    async def get_or_load(
        self,
        key: str,
        loader: Callable[[], Awaitable[Any]],
        ttl: float | None = None,
    ) -> Any:
        cached = await self.get(key)
        if cached is not None:
            return cached
        value = await loader()
        if value is not None:
            await self.set(key, value, ttl=ttl)
        return value

    async def invalidate(self, key: str) -> None:
        self._store.pop(key, None)

    async def invalidate_prefix(self, prefix: str) -> int:
        keys = [k for k in self._store if k.startswith(prefix)]
        for k in keys:
            self._store.pop(k, None)
        return len(keys)

    async def clear(self) -> None:
        self._store.clear()

    def stats(self) -> dict[str, int]:
        return {"hits": self.hits, "misses": self.misses, "size": len(self._store)}
