"""S2-CRM contact dictionary - interface stub for the redaction body layer.

The specification says the person-name dictionary is loaded per org from the
CRM contact table.  S2-CRM is a separate ticket, so this module fixes the
interface (``names_for_org(org_id)``) and ships an in-memory stub; swapping in
the real reader is one class, no change in redaction logic.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol


class ContactDirectory(Protocol):
    """What redaction needs from S2-CRM: the contact names of one org."""

    def names_for_org(self, org_id: str) -> Sequence[str]: ...


@dataclass(frozen=True)
class StubContactDirectory:
    """In-memory stand-in for the CRM contact table, keyed by ``org_id``."""

    by_org: Mapping[str, tuple[str, ...]] = field(default_factory=dict)

    def names_for_org(self, org_id: str) -> tuple[str, ...]:
        return tuple(self.by_org.get(str(org_id), ()))

    @classmethod
    def from_records(cls, records: Iterable[Mapping[str, str]]) -> StubContactDirectory:
        """Build from CRM-shaped rows: ``{"org_id": ..., "name": ...}``."""
        grouped: dict[str, list[str]] = {}
        for row in records:
            org_id = str(row.get("org_id", ""))
            name = row.get("name", "")
            if org_id and name:
                grouped.setdefault(org_id, []).append(name)
        return cls({org: tuple(names) for org, names in grouped.items()})


class StaticContactDirectory:
    """Single-org stub used when the caller already knows the contact list."""

    def __init__(self, names: Sequence[str]) -> None:
        self._names = tuple(names)

    def names_for_org(self, org_id: str) -> Sequence[str]:
        return self._names
