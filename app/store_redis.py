"""Redis-backed placeholder mapping (production implementation).

Keys (all contain ``task_id``; every key carries the 24 h TTL):

    sai:redact:{task_id}:ph:{PH}   STRING  placeholder -> original     (EX ttl)
    sai:redact:{task_id}:rev       HASH    original    -> placeholder  (EX ttl)
    sai:redact:{task_id}:seq:{KIND} STRING  monotonic counter          (EX ttl)

``INCR`` keeps placeholder numbers unique per task even with several workers,
and the counter is never reset while the task lives, so an output produced
earlier still restores correctly after individual entries expire.

``redis`` is an optional dependency of this module only: the in-memory store is
the default so the test suite and the CI job need no external service.
"""

from __future__ import annotations

from typing import Any

DEFAULT_PREFIX = "sai:redact"


def redis_client_from_url(url: str) -> Any:
    """Create a sync redis client, with a clear message when redis is absent."""
    try:
        import redis
    except ModuleNotFoundError as exc:  # pragma: no cover - depends on install
        raise RuntimeError("install 'redis' to use REDIS_URL mapping store") from exc
    return redis.Redis.from_url(url, decode_responses=True)


class RedisMappingStore:
    """Same interface as :class:`app.store.InMemoryMappingStore`."""

    def __init__(self, client: Any, ttl_s: int = 24 * 3600, prefix: str = DEFAULT_PREFIX) -> None:
        self.client = client
        self.ttl_s = ttl_s
        self.prefix = prefix

    # -- keys -------------------------------------------------------------
    def _ph_key(self, task_id: str, placeholder: str) -> str:
        return f"{self.prefix}:{task_id}:ph:{placeholder}"

    def _rev_key(self, task_id: str) -> str:
        return f"{self.prefix}:{task_id}:rev"

    def _seq_key(self, task_id: str, kind: str) -> str:
        return f"{self.prefix}:{task_id}:seq:{kind}"

    # -- MappingStore -----------------------------------------------------
    def next_index(self, task_id: str, kind: str) -> int:
        key = self._seq_key(task_id, kind)
        value = int(self.client.incr(key))
        self.client.expire(key, self.ttl_s)
        return value

    def put(self, task_id: str, original: str, placeholder: str) -> None:
        self.client.set(self._ph_key(task_id, placeholder), original, ex=self.ttl_s)
        rev = self._rev_key(task_id)
        self.client.hset(rev, original, placeholder)
        self.client.expire(rev, self.ttl_s)

    def get_original(self, task_id: str, placeholder: str) -> str | None:
        value = self.client.get(self._ph_key(task_id, placeholder))
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    def has(self, task_id: str, original: str) -> str | None:
        value = self.client.hget(self._rev_key(task_id), original)
        if value is None:
            return None
        return value.decode() if isinstance(value, bytes) else str(value)

    def all_originals(self, task_id: str) -> list[str]:
        keys = self.client.hkeys(self._rev_key(task_id))
        return [k.decode() if isinstance(k, bytes) else str(k) for k in keys]

    def clear_task(self, task_id: str) -> int:
        """Drop every key of one task (used by tests and retention tooling)."""
        pattern = f"{self.prefix}:{task_id}:*"
        removed = 0
        for key in self.client.scan_iter(match=pattern):
            self.client.delete(key)
            removed += 1
        return removed
