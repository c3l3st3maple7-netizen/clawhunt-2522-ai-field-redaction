"""Shared fixtures: whole-suite log capture and a clean default store.

AC4 asserts that, after *all* tests have run, no original sensitive value ever
appeared in the application log.  Every test registers the values it handles,
the session handler records every log record, and the ``test_ac4_*`` case (moved
to the very end of the run) scans the recorded messages.
"""

from __future__ import annotations

import logging
from collections.abc import Iterator

import pytest

from app.modules.sai.store import InMemoryMappingStore, reset_default_store
from tests.samples import sensitive_values

LOG_MESSAGES: list[str] = []
SENSITIVE_VALUES: set[str] = set(sensitive_values())


def register_sensitive(*values: str | None) -> None:
    """Let the AC4 log scan know about a value used by this test."""
    SENSITIVE_VALUES.update(v for v in values if v)


class _ListHandler(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)

    def emit(self, record: logging.LogRecord) -> None:
        try:
            LOG_MESSAGES.append(self.format(record))
        except Exception:  # pragma: no cover - formatting must never break a run
            LOG_MESSAGES.append(str(record.msg))


@pytest.fixture(scope="session", autouse=True)
def _capture_application_logs() -> Iterator[None]:
    handler = _ListHandler()
    handler.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    previous_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(handler)
    try:
        yield
    finally:
        root.removeHandler(handler)
        root.setLevel(previous_level)


@pytest.fixture(autouse=True)
def _isolated_default_store() -> Iterator[None]:
    """Every test starts with its own default store (no cross-test mapping)."""
    reset_default_store(InMemoryMappingStore())
    yield
    reset_default_store(None)


def pytest_collection_modifyitems(config: pytest.Config, items: list[pytest.Item]) -> None:
    """AC4 reads the log of the whole run, so it must be the last test."""
    last = [item for item in items if item.name.startswith("test_ac4_")]
    rest = [item for item in items if not item.name.startswith("test_ac4_")]
    items[:] = rest + last
