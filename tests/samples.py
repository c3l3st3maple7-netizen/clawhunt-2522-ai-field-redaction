"""30 fictional 招商 samples used by the acceptance tests.

All values are invented: names, mobile numbers, e-mail addresses, national ids,
bank accounts, WeChat ids and addresses are made up for this repository only.
The JSON file is the single copy of the fixture data.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

DATA_PATH = Path(__file__).with_name("data") / "fictional_samples.json"
_DATA: dict[str, Any] = json.loads(DATA_PATH.read_text(encoding="utf-8"))

NAMES: list[str] = list(_DATA["names"])
ORGS: list[str] = list(_DATA["orgs"])


def samples() -> list[dict[str, Any]]:
    """Fresh copies, so a test that mutates a payload cannot poison another."""
    return [dict(row) for row in _DATA["samples"]]


def sensitive_values() -> list[str]:
    """Every original sensitive value in the fixture set (for log assertions)."""
    values: list[str] = []
    for row in _DATA["samples"]:
        for key in ("name", "mobile", "email", "id_card", "address", "bank_account", "wechat", "landline"):
            value = row.get(key)
            if isinstance(value, str):
                values.append(value)
    return values
