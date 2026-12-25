"""Share live-API answers between callers, and limit how many requests go out.

Identical requests within a time-to-live share one response, concurrent identical requests
wait for the first one's answer, and at most max_per_minute requests go out in any 60
seconds. It's all per process: deploy a single instance so the limit holds for everyone.
"""

from __future__ import annotations

import threading
import time
from collections import deque
from typing import Any, Callable


class LiveDataError(RuntimeError):
    """Live data can't be had right now; the message says why, for the rider."""


class SharedCache:
    def __init__(self, max_per_minute: int, name: str):
        self.max_per_minute = max_per_minute
        self.name = name
        self._cache: dict[str, tuple[float, float, Any]] = {}  # key -> (fresh until, usable until, data)
        self._locks: dict[str, threading.Lock] = {}
        self._sent: deque[float] = deque()
        self._lock = threading.Lock()

    def clear(self) -> None:
        with self._lock:
            self._cache.clear()
            self._sent.clear()

    def _take_slot(self) -> None:
        now = time.monotonic()
        with self._lock:
            while self._sent and self._sent[0] <= now - 60:
                self._sent.popleft()
            if len(self._sent) >= self.max_per_minute:
                wait = max(1, round(self._sent[0] + 60 - now))
                raise LiveDataError(
                    f"Live {self.name} data is paused: this server's limit of {self.max_per_minute} requests per "
                    f"minute, shared by all its users, was reached. Try again in about {wait} seconds."
                )
            self._sent.append(now)

    def get(self, key: str, fetch: Callable[[], Any], ttl: float, stale: float = 0) -> Any:
        """fetch(), or its answer from the last ttl seconds. If fetching fails, an answer up
        to `stale` seconds past its ttl is used instead."""
        with self._lock:
            key_lock = self._locks.setdefault(key, threading.Lock())
        with key_lock:
            hit = self._cache.get(key)
            if hit and hit[0] > time.monotonic():
                return hit[2]
            try:
                self._take_slot()
                data = fetch()
            except LiveDataError:
                if hit and hit[1] > time.monotonic():
                    return hit[2]
                raise
            now = time.monotonic()
            with self._lock:
                if len(self._cache) > 500:
                    for k in [k for k, v in self._cache.items() if v[1] <= now]:
                        del self._cache[k]
                self._cache[key] = (now + ttl, now + ttl + stale, data)
            return data
