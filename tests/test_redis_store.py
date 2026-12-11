"""Redis mapping store: key shape, TTL and cross-instance restore.

``redis`` itself is optional; a small in-memory fake implements just the
commands the store uses, so the suite stays offline and CI needs no service.
"""

from __future__ import annotations

import fnmatch

import pytest

from app.modules.sai.redaction import Redactor
from app.modules.sai.store import InMemoryMappingStore
from app.modules.sai.store_redis import RedisMappingStore


class FakeRedis:
    def __init__(self) -> None:
        self.strings: dict[str, str] = {}
        self.hashes: dict[str, dict[str, str]] = {}
        self.expires: dict[str, int] = {}

    def set(self, name: str, value: str, ex: int | None = None) -> bool:
        self.strings[name] = str(value)
        if ex is not None:
            self.expires[name] = ex
        return True

    def get(self, name: str) -> str | None:
        return self.strings.get(name)

    def hset(self, name: str, field: str, value: str) -> int:
        self.hashes.setdefault(name, {})[field] = str(value)
        return 1

    def hget(self, name: str, field: str) -> str | None:
        return self.hashes.get(name, {}).get(field)

    def hkeys(self, name: str) -> list[str]:
        return list(self.hashes.get(name, {}))

    def incr(self, name: str) -> int:
        value = int(self.strings.get(name, "0")) + 1
        self.strings[name] = str(value)
        return value

    def expire(self, name: str, ttl: int) -> bool:
        self.expires[name] = ttl
        return True

    def scan_iter(self, match: str) -> list[str]:
        keys = set(self.strings) | set(self.hashes)
        return [k for k in keys if fnmatch.fnmatch(k, match)]

    def delete(self, name: str) -> int:
        removed = 0
        for store in (self.strings, self.hashes, self.expires):
            if name in store:
                del store[name]
                removed = 1
        return removed


def test_put_and_lookup_roundtrip() -> None:
    client = FakeRedis()
    store = RedisMappingStore(client, ttl_s=86400)
    store.put("task-1", "13812345678", "[PHONE_1]")
    assert store.get_original("task-1", "[PHONE_1]") == "13812345678"
    assert store.has("task-1", "13812345678") == "[PHONE_1]"
    assert store.all_originals("task-1") == ["13812345678"]
    assert store.get_original("task-2", "[PHONE_1]") is None


def test_keys_contain_the_task_id_and_the_ttl_is_set() -> None:
    client = FakeRedis()
    store = RedisMappingStore(client, ttl_s=86400)
    store.put("task-9", "a@example-fictional.test", "[EMAIL_1]")
    store.next_index("task-9", "EMAIL")
    assert all(str(key).startswith("sai:redact:task-9:") for key in client.strings)
    assert all(str(key).startswith("sai:redact:task-9:") for key in client.hashes)
    assert set(client.expires.values()) == {86400}
    assert any(":ph:[EMAIL_1]" in key for key in client.strings)
    assert any(":seq:EMAIL" in key for key in client.strings)


def test_indexes_are_monotonic_per_task_and_kind() -> None:
    store = RedisMappingStore(FakeRedis())
    assert store.next_index("t", "PHONE") == 1
    assert store.next_index("t", "PHONE") == 2
    assert store.next_index("t", "EMAIL") == 1
    assert store.next_index("other", "PHONE") == 1


def test_a_second_worker_restores_from_shared_redis() -> None:
    client = FakeRedis()
    first = Redactor(RedisMappingStore(client))
    redacted = first.redact(
        {"task_id": "t-shared", "name": "王建国", "note": "王建国 13812345678"}, "visit_minutes"
    )
    second = Redactor(RedisMappingStore(client))
    assert second.restore(redacted["note"], "t-shared") == "王建国 13812345678"


def test_default_store_prefers_redis_when_a_url_is_set(monkeypatch: pytest.MonkeyPatch) -> None:
    from app.modules.sai import store as store_module

    fake = FakeRedis()
    monkeypatch.setenv("REDACTION_REDIS_URL", "redis://127.0.0.1:6379/0")
    monkeypatch.setattr("app.modules.sai.store_redis.redis_client_from_url", lambda url: fake)
    store_module.reset_default_store(None)
    try:
        selected = store_module.get_default_store()
        assert isinstance(selected, RedisMappingStore)
        assert selected.client is fake
    finally:
        store_module.reset_default_store(None)


def test_the_in_memory_store_has_the_same_interface() -> None:
    in_memory = InMemoryMappingStore()
    redis_store = RedisMappingStore(FakeRedis())
    for store in (in_memory, redis_store):
        assert store.next_index("t", "ID") == 1
        store.put("t", "110101199001010001", "[ID_1]")
        assert store.get_original("t", "[ID_1]") == "110101199001010001"
        assert store.has("t", "110101199001010001") == "[ID_1]"


def test_clear_task_removes_only_that_task() -> None:
    client = FakeRedis()
    store = RedisMappingStore(client)
    store.put("task-a", "13812345678", "[PHONE_1]")
    store.put("task-b", "13812345679", "[PHONE_1]")
    removed = store.clear_task("task-a")
    assert removed == 2  # ph key + reverse hash
    assert store.get_original("task-a", "[PHONE_1]") is None
    assert store.get_original("task-b", "[PHONE_1]") == "13812345679"
