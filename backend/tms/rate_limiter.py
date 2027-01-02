"""Shared per-key rolling limit and Retry-After cooldown."""

from __future__ import annotations

import asyncio
import hashlib
import threading
import time
from collections import deque
from collections.abc import Callable


class TokenBucketRateLimiter:
    """A token is returned 60 seconds after it was spent, even after a burst."""

    def __init__(self, max_per_minute: int = 28, *, clock: Callable[[], float] = time.monotonic) -> None:
        self.capacity = min(28, max(1, max_per_minute))
        self._clock = clock
        self._expires: deque[float] = deque()
        self._resume_at = 0.0
        self._lock = threading.Lock()

    @property
    def tokens(self) -> int:
        with self._lock:
            now = self._clock()
            return self.capacity - sum(expiry > now for expiry in self._expires)

    def defer(self, seconds: float) -> None:
        with self._lock:
            self._resume_at = max(self._resume_at, self._clock() + seconds)

    async def acquire(self) -> None:
        while True:
            with self._lock:
                now = self._clock()
                while self._expires and self._expires[0] <= now:
                    self._expires.popleft()
                ready = self._resume_at
                if len(self._expires) >= self.capacity:
                    ready = max(ready, self._expires[0])
                if ready <= now:
                    self._expires.append(now + 60.0)
                    return
            await asyncio.sleep(ready - now)


_SHARED_LIMITERS: dict[str, TokenBucketRateLimiter] = {}
_REGISTRY_LOCK = threading.Lock()


def get_shared_rate_limiter(api_key: str, max_per_minute: int = 28) -> TokenBucketRateLimiter:
    """Share one limiter per API key across requests and event loops in this process."""
    key = hashlib.sha256(api_key.encode()).hexdigest()
    with _REGISTRY_LOCK:
        if key not in _SHARED_LIMITERS:
            _SHARED_LIMITERS[key] = TokenBucketRateLimiter(max_per_minute=max_per_minute)
        return _SHARED_LIMITERS[key]
