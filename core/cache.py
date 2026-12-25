import asyncio
import inspect
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from concurrent.futures import Future
from threading import RLock
from typing import cast

_MISSING = object()
_RETRY = object()
_SINGLE_FLIGHT_WAIT_TIMEOUT = 30.0
_CACHE_PRUNE_INTERVAL_SECONDS = 1.0


class TimeCache[T]:
    """Thread-safe TTL storage with separate single-flight loads for workers and the bot loop."""

    def __init__(self, default_ttl: float = 60.0, *, max_entries: int | None = None) -> None:
        if max_entries is not None and max_entries < 1:
            raise ValueError("max_entries must be positive")
        self.default_ttl = float(default_ttl)
        self._max_entries = max_entries
        self._store: OrderedDict[str, tuple[T, float]] = OrderedDict()
        self._lock = RLock()
        self._inflight: dict[str, Future[T]] = {}
        self._async_inflight: dict[str, asyncio.Future[object]] = {}
        self._next_prune_at = 0.0

    def __len__(self) -> int:
        with self._lock:
            self._prune_expired_locked(time.monotonic())
            return len(self._store)

    def prune(self) -> dict[str, tuple[T, float]]:
        with self._lock:
            self._prune_expired_locked(time.monotonic())
            return dict(self._store)

    def _prune_expired_locked(self, now: float) -> None:
        expired_keys = [key for key, (_, expires_at) in self._store.items() if expires_at <= now]
        for key in expired_keys:
            del self._store[key]
        self._next_prune_at = now + _CACHE_PRUNE_INTERVAL_SECONDS

    def _invalidate_locked(self, key: str) -> None:
        # Existing callers can finish, but a read started before a write must
        # never repopulate the cache with the old database snapshot.
        self._inflight.pop(key, None)
        self._async_inflight.pop(key, None)

    def set(self, key: str, value: T, ttl: float | None = None) -> None:
        with self._lock:
            now = time.monotonic()
            if now >= self._next_prune_at:
                self._prune_expired_locked(now)
            self._invalidate_locked(key)
            expires = now + (self.default_ttl if ttl is None else float(ttl))
            if expires <= now:
                self._store.pop(key, None)
                return
            self._store[key] = (value, expires)
            if self._max_entries is not None:
                self._store.move_to_end(key)
                if len(self._store) > self._max_entries:
                    self._store.popitem(last=False)

    def _get_locked(self, key: str, default: object) -> T | object:
        item = self._store.get(key)
        if item is None:
            return default
        value, expires_at = item
        if expires_at <= time.monotonic():
            del self._store[key]
            return default
        if self._max_entries is not None:
            self._store.move_to_end(key)
        return value

    def get(self, key: str, default: object = None) -> T | object:
        with self._lock:
            return self._get_locked(key, default)

    def has(self, key: str) -> bool:
        return self.get(key, _MISSING) is not _MISSING

    def delete(self, key: str) -> None:
        with self._lock:
            self._invalidate_locked(key)
            self._store.pop(key, None)

    def clear(self) -> None:
        with self._lock:
            self._store.clear()
            self._inflight.clear()
            self._async_inflight.clear()
            self._next_prune_at = 0.0

    def get_or_set(self, key: str, factory: Callable[[], T], ttl: float | None = None) -> T:
        with self._lock:
            cached = self._get_locked(key, _MISSING)
            if cached is not _MISSING:
                return cast("T", cached)
            flight = self._inflight.get(key)
            owner = flight is None
            if flight is None:
                flight = self._inflight[key] = Future()

        if not owner:
            return flight.result(timeout=_SINGLE_FLIGHT_WAIT_TIMEOUT)

        try:
            value = factory()
            if inspect.isawaitable(value):
                if inspect.iscoroutine(value):
                    value.close()
                raise TypeError("factory returned awaitable; use get_or_set_async")
            with self._lock:
                if self._inflight.get(key) is flight:
                    self.set(key, value, ttl)
            flight.set_result(value)
            return value
        except BaseException as exc:
            flight.set_exception(exc)
            raise
        finally:
            with self._lock:
                if self._inflight.get(key) is flight:
                    del self._inflight[key]

    async def get_or_set_async(
        self,
        key: str,
        factory: Callable[[], T | Awaitable[T]],
        ttl: float | None = None,
        *,
        cache_if: Callable[[T], bool] | None = None,
    ) -> T:
        """Share even transient results with current waiters. Later calls can retry immediately."""
        while True:
            with self._lock:
                cached = self._get_locked(key, _MISSING)
                if cached is not _MISSING:
                    return cast("T", cached)
                flight = self._async_inflight.get(key)
                if flight is None:
                    flight = self._async_inflight[key] = asyncio.get_running_loop().create_future()
                    break

            result = await asyncio.shield(flight)
            if result is not _RETRY:
                return cast("T", result)

        try:
            pending = factory()
            value = await pending if inspect.isawaitable(pending) else pending
            if cache_if is None or cache_if(value):
                with self._lock:
                    if self._async_inflight.get(key) is flight:
                        self.set(key, value, ttl)
            flight.set_result(value)
            return value
        except asyncio.CancelledError:
            # Let one of the remaining callers take over the cancelled load.
            flight.set_result(_RETRY)
            raise
        except BaseException as exc:
            flight.set_exception(exc)
            flight.exception()  # Mark observed even if all waiters have left.
            raise
        finally:
            with self._lock:
                if self._async_inflight.get(key) is flight:
                    del self._async_inflight[key]


cache: TimeCache[object] = TimeCache(max_entries=4096)
