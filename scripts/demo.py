"""End-to-end demonstration of the acceptance criteria (no pytest needed).

    python scripts/demo.py

Prints, for the 30 fictional samples, the sensitive-hit count of the actual
gateway request body; then the repeated-phone mapping, the company-name policy
per task type, and the unknown-placeholder error.  Exits 1 if any check fails.
"""

from __future__ import annotations

import json
import logging
import re
import sys
from pathlib import Path
from typing import Any

if sys.version_info < (3, 11):  # noqa: UP036 - runtime guard for a plain `python3` on 3.10
    raise SystemExit("Python 3.11+ is required (tomllib is in the standard library)")

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from app.modules.sai.redaction import redact, restore  # noqa: E402
from app.modules.sai.rules import default_rules  # noqa: E402
from app.modules.sai.store import InMemoryMappingStore  # noqa: E402
from tests.samples import NAMES, samples  # noqa: E402


class _LogCapture(logging.Handler):
    """AC4 without pytest: keep every application log record for one scan."""

    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.messages: list[str] = []

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.messages.append(self.format(record))
        except Exception:  # pragma: no cover
            self.messages.append(str(record.msg))


def sensitive_values() -> set[str]:
    values: set[str] = set()
    for row in samples():
        for key in ("name", "mobile", "email", "id_card", "address", "bank_account", "wechat", "landline"):
            value = row.get(key)
            if isinstance(value, str):
                values.add(value)
    values.add("13912345678")
    return values

SCAN = {
    "phone": re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)"),
    "email": re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
    "id_card": re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)"),
    "bank": re.compile(r"(?<!\d)\d{16,19}(?!\d)"),
}


def request_body(redacted: dict[str, Any], task_type: str) -> str:
    body = {
        "model": "s5-gw-text-default",
        "task_type": task_type,
        "messages": [
            {"role": "system", "content": "你是招商助理。"},
            {"role": "user", "content": json.dumps(redacted, ensure_ascii=False)},
        ],
        "metadata": {"redacted": redacted.get("redacted")},
    }
    return json.dumps(body, ensure_ascii=False)


def main() -> int:
    failures: list[str] = []
    capture = _LogCapture()
    capture.setFormatter(logging.Formatter("%(name)s %(levelname)s %(message)s"))
    root = logging.getLogger()
    previous_level = root.level
    root.setLevel(logging.DEBUG)
    root.addHandler(capture)
    try:
        return _run(failures, capture)
    finally:
        root.removeHandler(capture)
        root.setLevel(previous_level)


def _run(failures: list[str], capture: _LogCapture) -> int:
    store = InMemoryMappingStore()

    print("== 1. 30 条虚构样例：脱敏后扫描模型请求体 ==")
    totals = dict.fromkeys(SCAN, 0)
    for row in samples():
        body = request_body(redact(row, "visit_minutes", store=store, contact_names=NAMES), "visit_minutes")
        for name, pattern in SCAN.items():
            totals[name] += len(pattern.findall(body))
        for value in (row["mobile"], row["email"], row["id_card"], row["name"], row["address"]):
            if value in body:
                failures.append(f"sample {row['task_id']}: {value!r} not fully redacted")
    print(f"   samples={len(samples())} " + " ".join(f"{k}_hits={v}" for k, v in totals.items()))
    for name, hits in totals.items():
        if hits:
            failures.append(f"{name} hits: {hits}")

    first = samples()[0]
    show = redact(first, "visit_minutes", store=store, contact_names=NAMES)
    print("   样例 (task-001) 请求体载荷:")
    print("     before: " + json.dumps({k: first[k] for k in ("name", "mobile", "email", "company_name")},
                                       ensure_ascii=False))
    print("     after : " + json.dumps({k: show[k] for k in ("name", "mobile", "email", "company_name")},
                                       ensure_ascii=False))
    print("     note  : " + str(show["note"]))

    print("== 2. 同一手机号 3 次 -> 同一占位符，回填逐字一致 ==")
    phone = "13912345678"
    note = f"第一次 {phone}，第二次 {phone}，第三次 {phone}。"
    rep_store = InMemoryMappingStore()
    rep = redact(
        {"task_id": "demo-repeat", "mobile": phone, "note": note}, "quote_draft", store=rep_store
    )["note"]
    tokens = sorted(set(re.findall(r"\[PHONE_\d+\]", rep)))
    restored = restore(rep, "demo-repeat", store=rep_store)
    print(f"   redacted: {rep}")
    print(f"   tokens={tokens} restored_verbatim={restored == note} error_code={restored.error_code}")
    if tokens != ["[PHONE_1]"] or restored != note:
        failures.append("repeated phone mapping/restore failed")

    print("== 3. 企业名：visit_minutes 替换 / lead_enrich 保留 ==")
    org_payload = {"task_id": "demo-org", "company_name": "星海创意科技", "note": "拜访星海创意科技"}
    visit = redact(dict(org_payload), "visit_minutes", store=InMemoryMappingStore())
    enrich = redact(dict(org_payload), "lead_enrich", store=InMemoryMappingStore())
    print(f"   visit_minutes: company_name={visit['company_name']} note={visit['note']}")
    print(f"   lead_enrich  : company_name={enrich['company_name']} note={enrich['note']}")
    if visit["company_name"] != "[ORG_1]" or enrich["company_name"] != "星海创意科技":
        failures.append("company-name policy failed")

    print("== 4. 未知占位符 -> error_code=UNKNOWN_PLACEHOLDER ==")
    unknown = restore("确认 [PERSON_7]", "demo-missing", store=InMemoryMappingStore())
    print(f"   output={unknown!r} error_code={unknown.error_code}")
    if unknown.error_code != "UNKNOWN_PLACEHOLDER":
        failures.append("unknown placeholder not reported")

    rules = default_rules()
    print("== 5. 规则表 ==")
    print(f"   rules_version={rules.version} ttl={rules.ttl_seconds}s "
          f"patterns={[p.kind for p in rules.patterns]}")
    print(f"   org_allowed={sorted(rules.org_allowed_task_types)} "
          f"field_keys={len(rules.field_kinds)} suffixes={len(rules.field_suffixes)}")

    print("== 6. 日志捕获（AC4，仅标准库） ==")
    blob = "\n".join(capture.messages)
    leaks = sorted(v for v in sensitive_values() if v and v in blob)
    print(f"   records={len(capture.messages)} leaks={len(leaks)}")
    if not capture.messages:
        failures.append("no log records captured; AC4 check would be vacuous")
    if leaks:
        failures.append(f"original values in logs: {leaks[:3]}")

    if failures:
        print("\nFAILED:")
        for item in failures:
            print(" -", item)
        return 1
    print("\nALL DEMO CHECKS PASSED")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
