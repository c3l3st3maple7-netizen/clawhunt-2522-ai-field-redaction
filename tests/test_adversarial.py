"""Third-party adversarial pass on field-level redaction (#2522).

Each test below is a real leak found by attacking the earlier revision, kept as
a regression test:

pass 2 (2026-12-06)
  * ``redact()`` recursed into dicts and lists of strings but copied a list of
    dicts (``"contacts": [{"mobile": ...}]``) through untouched, so the phone
    number reached the model in clear text.
  * BANK and WECHAT were compiled and named in FIELD_KINDS, yet the body layer
    only applied PHONE/TEL/EMAIL/ID: a card number or WeChat id inside a note
    leaked.

pass 3 (2026-12-11, Gate D)
  * unknown field names (``phone_number2``, ``custom_blob``) bypassed the field
    map and were never scanned -> any key not in the map was a leak.
  * ``restore()`` replaced ``[PHONE_1]`` before ``[PHONE_10]``, corrupting the
    longer token.
  * a list of lists was not descended into.
  * a mobile typed with the +86 prefix or grouped spaces/dashes was missed.
  * a numeric mobile field (JSON number, not string) passed through.
  * a second pass over an already-redacted payload minted ``[PERSON_2]`` for the
    literal ``[PERSON_1]`` (gateway retry would lose the mapping).
  * an address that only appears in free text ("...路 9 号 3 栋 502 室") leaked
    its building/room part.
"""

from __future__ import annotations

import json

from app.modules.sai.redaction import Redactor, redact, restore
from app.modules.sai.store import InMemoryMappingStore
from tests.conftest import register_sensitive


def _redactor() -> Redactor:
    return Redactor(InMemoryMappingStore())


def test_list_of_dicts_is_redacted_not_copied_through() -> None:
    payload = {
        "task_id": "t-list",
        "contacts": [{"contact_name": "王芳", "mobile": "13812345678", "email": "wang@example.com"}],
    }
    register_sensitive("王芳", "13812345678", "wang@example.com")
    out = _redactor().redact(payload, "lead_enrich", "t-list")
    dumped = json.dumps(out, ensure_ascii=False)
    assert "13812345678" not in dumped, dumped
    assert "wang@example.com" not in dumped, dumped
    assert "王芳" not in dumped, dumped


def test_bank_card_in_free_text_is_redacted() -> None:
    payload = {"task_id": "t-bank", "note": "请汇款到 6222021234567890123 谢谢"}
    register_sensitive("6222021234567890123")
    out = _redactor().redact(payload, "lead_enrich", "t-bank")
    assert "6222021234567890123" not in out["note"], out["note"]
    assert "[BANK_1]" in out["note"], out["note"]


def test_wechat_id_in_free_text_is_redacted() -> None:
    payload = {"task_id": "t-wx", "note": "微信: zhangwei88 联系"}
    register_sensitive("zhangwei88")
    out = _redactor().redact(payload, "lead_enrich", "t-wx")
    assert "zhangwei88" not in out["note"], out["note"]
    assert "[WECHAT_1]" in out["note"], out["note"]


def test_restore_roundtrip_covers_the_new_kinds() -> None:
    payload = {
        "task_id": "t-round",
        "contacts": [{"mobile": "13812345678"}],
        "note": "卡号 6222021234567890123 微信: zhangwei88",
    }
    redactor = _redactor()
    out = redactor.redact(payload, "lead_enrich", "t-round")
    restored = redactor.restore(json.dumps(out["contacts"], ensure_ascii=False), "t-round")
    assert restored.error_code is None
    assert "13812345678" in restored.output


def test_list_of_dicts_keeps_non_string_values() -> None:
    payload = {"task_id": "t-mixed", "rows": [{"count": 3, "ok": True, "note": None}]}
    out = _redactor().redact(payload, "lead_enrich", "t-mixed")
    assert out["rows"] == [{"count": 3, "ok": True, "note": None}]


# ------------------------------------------------------------------- pass 3
def test_unknown_field_names_are_scanned() -> None:
    payload = {
        "task_id": "t-key",
        "phone_number2": "13812345678",
        "custom_blob": "邮箱 wang@example-fictional.test",
    }
    register_sensitive("13812345678", "wang@example-fictional.test")
    out = _redactor().redact(payload, "visit_minutes", "t-key")
    dumped = json.dumps(out, ensure_ascii=False)
    assert "13812345678" not in dumped
    assert "wang@example-fictional.test" not in dumped


def test_restore_keeps_two_digit_indexes_intact() -> None:
    phones = [f"1370000{i:04d}" for i in range(1, 12)]
    store = InMemoryMappingStore()
    redacted = redact({"task_id": "t-11", "note": " ".join(phones)}, "visit_minutes", store=store)
    assert "[PHONE_11]" in redacted["note"]
    assert restore(redacted["note"], "t-11", store=store) == " ".join(phones)


def test_list_of_lists_is_descended() -> None:
    payload = {"task_id": "t-deep", "matrix": [[{"mobile": "13812345678"}]]}
    register_sensitive("13812345678")
    out = _redactor().redact(payload, "visit_minutes", "t-deep")
    assert "13812345678" not in json.dumps(out, ensure_ascii=False)
    assert out["matrix"][0][0]["mobile"] == "[PHONE_1]"


def test_plus86_grouped_mobile_is_caught() -> None:
    payload = {"task_id": "t-86", "note": "请拨打 +86 138-1234-5678 联系"}
    register_sensitive("+86 138-1234-5678")
    out = _redactor().redact(payload, "visit_minutes", "t-86")
    assert "138-1234-5678" not in out["note"]
    assert "[PHONE_1]" in out["note"]


def test_numeric_mobile_is_caught() -> None:
    payload = {"task_id": "t-int", "mobile": 13812345678}
    out = _redactor().redact(payload, "visit_minutes", "t-int")
    assert out["mobile"] == "[PHONE_1]"


def test_double_redaction_keeps_the_first_placeholder() -> None:
    store = InMemoryMappingStore()
    once = redact({"task_id": "t-2x", "name": "周文博"}, "visit_minutes", store=store)
    twice = redact(once, "visit_minutes", store=store)
    assert twice["name"] == once["name"] == "[PERSON_1]"
    assert restore(twice["name"], "t-2x", store=store) == "周文博"


def test_address_room_in_free_text_does_not_leak() -> None:
    payload = {"task_id": "t-addr2", "note": "送到虚构市示例区演示路 9 号 3 栋 502 室"}
    register_sensitive("虚构市示例区演示路 9 号")
    out = _redactor().redact(payload, "visit_minutes", "t-addr2")
    assert "演示路" not in out["note"], out["note"]
    assert "502 室" not in out["note"], out["note"]
    assert "[ADDR_1]" in out["note"], out["note"]
