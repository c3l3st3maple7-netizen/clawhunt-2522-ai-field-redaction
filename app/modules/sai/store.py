"""Server-side placeholder mapping.

The mapping never leaves the server: ``redact()`` returns only the redacted
payload (with its ``redacted`` flag), while original values live in a
``MappingStore`` keyed by ``task_id`` with a 24 hour TTL.

Two implementations share the interface:

* :class:`InMemoryMappingStore` - default for tests and single-worker runs.
* :class:`app.store_redis.RedisMappingStore` - production; selected
  automatically when ``REDIS_URL`` (or ``REDACTION_REDIS_URL``) is set.

``next_index`` never hands out a number twice while the task lives, so a
placeholder that appears in an older model output still restores to the value
it was issued for even after individual entries expire at different times.
"""

from __future__ import annotations

import os
import threading
import time
from dataclasses import dataclass
from typing import Protocol

TTL_SECONDS = 24 * 3600


class MappingStore(Protocol):
    ttl_s: int

    def next_index(self, task_id: str, kind: str) -> int: ...

    def put(self, task_id: str, original: str, placeholder: str) -> None: ...

    def get_original(self, task_id: str, placeholder: str) -> str | None: ...

    def has(self, task_id: str, original: str) -> str | None: ...

    def all_originals(self, task_id: str) -> list[str]: ...


@dataclass
class _Entry:
    original: str
    expires_at: float


class InMemoryMappingStore:
    """Redis-shaped double: per-task mapping + monotonic counters, TTL bounded."""

    def __init__(self, ttl_s: int = TTL_SECONDS, clock: float | None = None) -> None:
        self.ttl_s = ttl_s
        self._data: dict[str, dict[str, _Entry]] = {}
        self._counters: dict[str, dict[str, _Entry]] = {}
        self._clock = clock
        self._lock = threading.Lock()

    # -- time -------------------------------------------------------------
    def now(self) -> float:
        return time.time() if self._clock is None else self._clock

    def set_clock(self, value: float | None) -> None:
        self._clock = value

    # -- internals --------------------------------------------------------
    def _alive(self, bucket: dict[str, _Entry]) -> dict[str, _Entry]:
        now = self.now()
        return {k: v for k, v in bucket.items() if v.expires_at > now}

    def _bucket(self, task_id: str) -> dict[str, _Entry]:
        with self._lock:
            alive = self._alive(self._data.get(task_id, {}))
            self._data[task_id] = alive
            return alive

    def _counter_bucket(self, task_id: str) -> dict[str, _Entry]:
        with self._lock:
            alive = self._alive(self._counters.get(task_id, {}))
            self._counters[task_id] = alive
            return alive

    # -- MappingStore -----------------------------------------------------
    def next_index(self, task_id: str, kind: str) -> int:
        with self._lock:
            bucket = self._alive(self._counters.get(task_id, {}))
            self._counters[task_id] = bucket
            entry = bucket.get(kind)
            current = int(float(entry.original)) if entry else 0
            nxt = current + 1
            bucket[kind] = _Entry(original=str(nxt), expires_at=self.now() + self.ttl_s)
            return nxt

    def put(self, task_id: str, original: str, placeholder: str) -> None:
        with self._lock:
            bucket = self._alive(self._data.get(task_id, {}))
            self._data[task_id] = bucket
            bucket[placeholder] = _Entry(original=original, expires_at=self.now() + self.ttl_s)

    def get_original(self, task_id: str, placeholder: str) -> str | None:
        entry = self._alive(self._data.get(task_id, {})).get(placeholder)
        return entry.original if entry else None

    def has(self, task_id: str, original: str) -> str | None:
        for placeholder, entry in self._alive(self._data.get(task_id, {})).items():
            if entry.original == original:
                return placeholder
        return None

    def all_originals(self, task_id: str) -> list[str]:
        return [entry.original for entry in self._alive(self._data.get(task_id, {})).values()]


def get_default_store() -> MappingStore:
    """Redis in production (REDIS_URL), in-process mapping otherwise."""
    global _default_store
    if _default_store is None:
        with _store_lock:
            if _default_store is None:
                url = os.environ.get("REDACTION_REDIS_URL") or os.environ.get("REDIS_URL")
                if url:
                    from app.modules.sai.store_redis import RedisMappingStore, redis_client_from_url

                    _default_store = RedisMappingStore(redis_client_from_url(url))
                else:
                    _default_store = InMemoryMappingStore()
    return _default_store


def reset_default_store(store: MappingStore | None = None) -> None:
    """Test hook: force a specific store (or the env-selected one next call)."""
    global _default_store
    with _store_lock:
        _default_store = store


_default_store: MappingStore | None = None
_store_lock = threading.Lock()
