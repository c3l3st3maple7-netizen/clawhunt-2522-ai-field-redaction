"""The rules file is the extension point: adding a rule must not touch code."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.modules.sai.redaction import redact, restore
from app.modules.sai.rules import RuleConfigError, default_rules, load_rules, normalize_key
from app.modules.sai.store import InMemoryMappingStore

MINIMAL_RULES = """
version = 2
mapping_ttl_seconds = 3600
placeholder_format = "[{kind}_{n}]"
redacted_flag = "redacted"

[org]
allowed_task_types = []

[field_kinds]
"employee_no" = "EMPLOYEE_NO"

[field_suffixes]

[free_text_fields]
fields = ["note"]

[exempt_fields]
fields = ["order_no"]

[patterns.EMPLOYEE_NO]
regex = '''EMP-\\d{5}'''
"""


def test_default_rules_expose_the_documented_tables() -> None:
    rules = default_rules()
    assert rules.version == 1
    assert rules.ttl_seconds == 24 * 3600
    assert rules.placeholder_format == "[{kind}_{n}]"
    assert rules.org_allowed_task_types == frozenset({"lead_enrich", "lead_dedup"})
    assert [p.kind for p in rules.patterns] == [
        "ID",
        "BANK",
        "PHONE",
        "TEL",
        "EMAIL",
        "WECHAT",
        "ADDR",
    ]
    for kind in ("PERSON", "PHONE", "TEL", "EMAIL", "WECHAT", "ID", "BANK", "ADDR", "ORG"):
        assert kind in rules.placeholder_kinds
    assert rules.is_free_text("note") and rules.is_free_text("transcript")
    assert rules.kind_for_field("mobile_2") == "PHONE"
    assert rules.kind_for_field("companyName") == "ORG"
    assert rules.kind_for_field("联系人姓名") == "PERSON"
    assert rules.kind_for_field("unknown_field_xyz") is None


def test_normalize_key_removes_separators_and_case() -> None:
    assert normalize_key("Contact_Phone 2") == "contactphone"
    assert normalize_key("公司-名称") == "公司名称"


def test_a_new_rule_works_from_the_config_file_alone(tmp_path: Path) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(MINIMAL_RULES, encoding="utf-8")
    rules = load_rules(path)

    payload = {"task_id": "t-cfg", "employee_no": "EMP-00001", "note": "工号 EMP-00002 已入职"}
    store = InMemoryMappingStore()
    redacted = redact(payload, "visit_minutes", store=store, rules=rules)
    assert redacted["employee_no"] == "[EMPLOYEE_NO_1]"
    assert redacted["note"] == "工号 [EMPLOYEE_NO_2] 已入职"
    assert "EMP-00001" not in json.dumps(redacted, ensure_ascii=False)
    assert restore(redacted["employee_no"], "t-cfg", store=store) == "EMP-00001"


def test_exempt_field_is_left_alone(tmp_path: Path) -> None:
    path = tmp_path / "exempt.toml"
    path.write_text(MINIMAL_RULES, encoding="utf-8")
    rules = load_rules(path)
    assert "orderno" in rules.exempt_fields  # normalized key

    payload = {"task_id": "t-exempt", "order_no": "6222021234567890123", "note": "备注"}
    out = redact(payload, "visit_minutes", store=InMemoryMappingStore(), rules=rules)
    assert out["order_no"] == "6222021234567890123"


def test_invalid_regex_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(MINIMAL_RULES.replace("EMP-\\d{5}", "EMP-["), encoding="utf-8")
    with pytest.raises(RuleConfigError, match="does not compile"):
        load_rules(path)


def test_unknown_named_group_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(MINIMAL_RULES + '\ngroup = "nope"\n', encoding="utf-8")
    with pytest.raises(RuleConfigError, match="not a group"):
        load_rules(path)


def test_zero_ttl_is_rejected(tmp_path: Path) -> None:
    path = tmp_path / "rules.toml"
    path.write_text(MINIMAL_RULES.replace("mapping_ttl_seconds = 3600", "mapping_ttl_seconds = 0"),
                    encoding="utf-8")
    with pytest.raises(RuleConfigError, match="must be positive"):
        load_rules(path)


def test_missing_file_is_reported(tmp_path: Path) -> None:
    with pytest.raises(RuleConfigError, match="not found"):
        load_rules(tmp_path / "absent.toml")
