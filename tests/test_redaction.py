"""Acceptance tests for field-level redaction and placeholder restore (#2522).

AC1..AC4 of the task description are implemented here, one test each (AC3 has
one test per task type, as the description requires).  The remaining cases lock
the behaviour that the reviewers and the gateway depend on.
"""

from __future__ import annotations

import json
import re
from typing import Any

import pytest

from app.modules.sai.crm import StubContactDirectory
from app.modules.sai.redaction import Redactor, redact, restore
from app.modules.sai.store import InMemoryMappingStore
from tests.conftest import LOG_MESSAGES, SENSITIVE_VALUES, register_sensitive
from tests.samples import NAMES, ORGS, samples

# Independent scanners: deliberately written here, not imported from app/, so a
# broken rule in app/ cannot make the acceptance scan pass by construction.
SCAN_PHONE = re.compile(r"(?<!\d)(?:\+?86[-\s]?)?1[3-9]\d[-\s]?\d{4}[-\s]?\d{4}(?!\d)")
SCAN_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
SCAN_ID = re.compile(r"(?<!\d)\d{17}[\dXx](?!\d)")
SCAN_BANK = re.compile(r"(?<!\d)\d{16,19}(?!\d)")
SCAN_TOKEN = re.compile(r"\[([A-Z][A-Z0-9_]*)_(\d+)\]")


def model_request_body(redacted_payload: dict[str, Any], task_type: str) -> dict[str, Any]:
    """The S5-GW request shape: the redacted payload is a string in a message."""
    return {
        "model": "s5-gw-text-default",
        "task_type": task_type,
        "messages": [
            {"role": "system", "content": "你是招商助理。"},
            {"role": "user", "content": json.dumps(redacted_payload, ensure_ascii=False)},
        ],
        "metadata": {"redacted": redacted_payload.get("redacted")},
    }


def dump(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False)


# --------------------------------------------------------------------------- AC1
def test_ac1_thirty_fictional_samples_have_zero_sensitive_hits_in_the_request() -> None:
    rows = samples()
    assert len(rows) == 30, "the fixture must carry 30 fictional samples"

    store = InMemoryMappingStore()
    for row in rows:
        redacted = redact(row, "visit_minutes", store=store, contact_names=NAMES)
        body = dump(model_request_body(redacted, "visit_minutes"))

        assert SCAN_PHONE.findall(body) == [], f"phone leaked for {row['task_id']}"
        assert SCAN_EMAIL.findall(body) == [], f"email leaked for {row['task_id']}"
        assert SCAN_ID.findall(body) == [], f"id card leaked for {row['task_id']}"
        assert SCAN_BANK.findall(body) == [], f"bank card leaked for {row['task_id']}"
        assert row["mobile"] not in body
        assert row["email"] not in body
        assert row["id_card"] not in body
        assert row["address"] not in body
        assert row["name"] not in body
        assert row["company_name"] not in body
        for optional in ("bank_account", "wechat", "landline"):
            value = row.get(optional)
            if isinstance(value, str):
                assert value not in body, f"{optional} leaked for {row['task_id']}"

        # masking, not dropping: the model still sees typed placeholders
        assert redacted["redacted"] is True
        assert SCAN_TOKEN.search(body) is not None
        assert redacted["mobile"].startswith("[PHONE_")
        assert redacted["email"].startswith("[EMAIL_")
        assert redacted["id_card"].startswith("[ID_")
        assert redacted["address"].startswith("[ADDR_")
        # the mapping itself never travels with the payload
        assert "contacts" not in redacted
        assert all(not isinstance(v, dict) for v in redacted.values())


# --------------------------------------------------------------------------- AC2
def test_ac2_same_phone_three_times_uses_one_placeholder_and_restores_verbatim() -> None:
    phone = "13912345678"
    register_sensitive(phone)
    note = f"第一次 {phone}，第二次 {phone}，第三次 {phone}。"
    payload = {"task_id": "t-repeat", "name": "孙丽娜", "mobile": phone, "note": note}
    register_sensitive(payload["name"])

    store = InMemoryMappingStore()
    redacted = redact(payload, "quote_draft", store=store, contact_names=["孙丽娜"])

    tokens = set(re.findall(r"\[PHONE_\d+\]", redacted["note"]))
    assert tokens == {"[PHONE_1]"}
    assert redacted["note"].count("[PHONE_1]") == 3
    assert redacted["mobile"] == "[PHONE_1]"
    assert phone not in dump(redacted)

    restored_note = restore(redacted["note"], "t-repeat", store=store)
    assert restored_note.error_code is None
    assert restored_note == note
    assert str(restored_note) == note

    restored_payload = {
        key: restore(value, "t-repeat", store=store) if isinstance(value, str) else value
        for key, value in redacted.items()
        if key != "redacted"
    }
    assert restored_payload == payload


# --------------------------------------------------------------------------- AC3
def test_ac3_visit_minutes_replaces_the_company_name() -> None:
    payload = {
        "task_id": "t-visit",
        "company_name": "星海创意科技",
        "note": "今天拜访星海创意科技，沟通入驻方案。",
    }
    redacted = redact(payload, "visit_minutes", store=InMemoryMappingStore())
    assert redacted["company_name"] == "[ORG_1]"
    assert "星海创意科技" not in redacted["note"]
    assert "[ORG_1]" in redacted["note"]


def test_ac3_lead_enrich_keeps_the_company_name_but_still_masks_people() -> None:
    payload = {
        "task_id": "t-enrich",
        "company_name": "青禾文化传播",
        "name": "林浩然",
        "mobile": "13600001111",
        "note": "青禾文化传播的林浩然，电话 13600001111。",
    }
    register_sensitive(payload["name"], payload["mobile"])
    directory = StubContactDirectory.from_records(
        [{"org_id": "org-07", "name": "林浩然"}]
    )
    redacted = redact(
        {**payload, "org_id": "org-07"}, "lead_enrich",
        store=InMemoryMappingStore(), directory=directory,
    )
    assert redacted["company_name"] == "青禾文化传播"
    assert "青禾文化传播" in redacted["note"]
    assert redacted["name"] == "[PERSON_1]"
    assert redacted["mobile"] == "[PHONE_1]"
    assert "林浩然" not in dump(redacted)
    assert "13600001111" not in dump(redacted)


# -------------------------------------------------------------------------- AC4
# Runs last: conftest moves every test_ac4_* case to the end of the session.
def test_ac4_no_original_sensitive_value_appears_in_the_application_log() -> None:
    assert len(SENSITIVE_VALUES) >= 100, "the log scan must cover the whole fixture set"
    # proof that the capture actually works: the unknown-placeholder test logs a
    # warning and it is in the buffer by now
    assert any("unknown placeholder" in message for message in LOG_MESSAGES)

    blob = "\n".join(LOG_MESSAGES)
    leaked = sorted(value for value in SENSITIVE_VALUES if value and value in blob)
    assert leaked == [], f"original values reached the log: {leaked}"


# --------------------------------------------------------------- field coverage
def test_alias_field_names_are_redacted() -> None:
    payload = {
        "task_id": "t-alias",
        "mobile_2": "13811112222",
        "contactPhone": "13833334444",
        "联系人姓名": "郑海涛",
        "邮箱": "zheng@example-fictional.test",
        "公司名称": "云帆商务咨询",
        "详细地址": "虚构市示例区演示路 3 号",
    }
    register_sensitive("13811112222", "13833334444", "郑海涛", "zheng@example-fictional.test")
    redacted = redact(payload, "proposal_draft", store=InMemoryMappingStore())
    assert redacted["mobile_2"] == "[PHONE_1]"
    assert redacted["contactPhone"] == "[PHONE_2]"
    assert redacted["联系人姓名"] == "[PERSON_1]"
    assert redacted["邮箱"] == "[EMAIL_1]"
    assert redacted["公司名称"] == "[ORG_1]"
    assert redacted["详细地址"] == "[ADDR_1]"


def test_unknown_field_name_is_still_scrubbed() -> None:
    payload = {
        "task_id": "t-unknown-key",
        "custom_blob": "张小明 13812345678 wang@example-fictional.test",
        "another": {"nested_value": "110101199001019876"},
    }
    register_sensitive("13812345678", "wang@example-fictional.test", "110101199001019876", "张小明")
    redacted = redact(payload, "visit_minutes", store=InMemoryMappingStore(), contact_names=["张小明"])
    text = dump(redacted)
    assert "13812345678" not in text
    assert "wang@example-fictional.test" not in text
    assert "110101199001019876" not in text
    assert "张小明" not in text
    assert "[PHONE_1]" in redacted["custom_blob"]


def test_numeric_mobile_field_is_redacted() -> None:
    payload = {"task_id": "t-num", "mobile": 13812345678}
    redacted = redact(payload, "visit_minutes", store=InMemoryMappingStore())
    assert redacted["mobile"] == "[PHONE_1]"
    assert "13812345678" not in dump(redacted)


def test_amounts_and_flags_are_untouched() -> None:
    payload = {"task_id": "t-amount", "amount_cents": 1234567890123, "ok": True, "note": None}
    redacted = redact(payload, "quote_draft", store=InMemoryMappingStore())
    assert redacted["amount_cents"] == 1234567890123
    assert redacted["ok"] is True
    assert redacted["note"] is None


# -------------------------------------------------------------------- mapping
def test_mapping_stays_server_side_and_payload_carries_only_the_flag() -> None:
    store = InMemoryMappingStore()
    payload = {"task_id": "t-map", "name": "郑海涛", "mobile": "13755556666"}
    redacted = redact(payload, "proposal_draft", store=store)
    assert set(redacted) == {"task_id", "name", "mobile", "redacted"}
    assert redacted["redacted"] is True
    assert not any(isinstance(v, dict) for v in redacted.values())
    assert "13755556666" in store.all_originals("t-map")


def test_input_payload_is_not_mutated() -> None:
    payload = {"task_id": "t-pure", "name": "何静怡", "note": "何静怡 13800009999"}
    snapshot = json.loads(dump(payload))
    redact(payload, "visit_minutes", store=InMemoryMappingStore())
    assert payload == snapshot


def test_same_value_in_two_fields_shares_one_placeholder() -> None:
    phone = "13812340000"
    store = InMemoryMappingStore()
    redacted = redact(
        {"task_id": "t-share", "mobile": phone, "tel": phone, "note": f"回电 {phone}"},
        "visit_minutes",
        store=store,
    )
    assert redacted["mobile"] == redacted["tel"] == "[PHONE_1]"
    assert redacted["note"].count("[PHONE_1]") == 1


def test_mapping_expires_after_24_hours() -> None:
    store = InMemoryMappingStore()
    store.set_clock(1_000_000.0)
    redact({"task_id": "t-ttl", "name": "何静怡"}, "visit_minutes", store=store)
    assert store.get_original("t-ttl", "[PERSON_1]") == "何静怡"
    store.set_clock(1_000_000.0 + 24 * 3600 + 1)
    assert store.get_original("t-ttl", "[PERSON_1]") is None


def test_placeholder_numbers_are_not_reused_after_an_entry_expires() -> None:
    store = InMemoryMappingStore(ttl_s=100, clock=1_000.0)
    redact({"task_id": "t-seq", "note": "13800000001"}, "visit_minutes", store=store)
    store.set_clock(1_050.0)
    redact({"task_id": "t-seq", "note": "13800000002"}, "visit_minutes", store=store)
    assert store.get_original("t-seq", "[PHONE_1]") == "13800000001"
    assert store.get_original("t-seq", "[PHONE_2]") == "13800000002"

    # at t=1000+120 the first entry has expired, the second and the counter live on
    store.set_clock(1_120.0)
    latest = redact({"task_id": "t-seq", "note": "13800000003"}, "visit_minutes", store=store)
    assert latest["note"] == "[PHONE_3]"
    assert store.get_original("t-seq", "[PHONE_1]") is None
    assert store.get_original("t-seq", "[PHONE_2]") == "13800000002"


def test_task_ids_are_isolated() -> None:
    store = InMemoryMappingStore()
    a = redact({"task_id": "task-a", "mobile": "13800001111"}, "visit_minutes", store=store)
    b = redact({"task_id": "task-b", "mobile": "13800001111"}, "visit_minutes", store=store)
    assert a["mobile"] == b["mobile"] == "[PHONE_1]"
    assert restore(a["mobile"], "task-a", store=store) == "13800001111"
    assert restore(b["mobile"], "task-b", store=store) == "13800001111"
    missing = restore(b["mobile"], "task-c", store=store)
    assert missing.error_code == "UNKNOWN_PLACEHOLDER"
    assert missing == "[PHONE_1]"


# --------------------------------------------------------------------- restore
def test_restore_does_not_confuse_phone_1_with_phone_10() -> None:
    phones = [f"1390000{i:04d}" for i in range(1, 11)]
    store = InMemoryMappingStore()
    redacted = redact({"task_id": "t-order", "note": "，".join(phones)}, "visit_minutes", store=store)
    assert "[PHONE_10]" in redacted["note"]
    restored = restore(redacted["note"], "t-order", store=store)
    assert restored == "，".join(phones)


def test_restore_handles_adjacent_tokens() -> None:
    phones = [f"1370000{i:04d}" for i in range(1, 12)]
    store = InMemoryMappingStore()
    redacted = redact({"task_id": "t-adj", "note": " ".join(phones)}, "visit_minutes", store=store)
    glued = redacted["note"].replace(" ", "")          # [PHONE_1][PHONE_2]...[PHONE_11]
    assert glued.startswith("[PHONE_1][PHONE_2]")
    assert restore(glued, "t-adj", store=store) == "".join(phones)


def test_restore_does_not_rescan_the_text_it_just_inserted() -> None:
    store = InMemoryMappingStore()
    store.put("t-nest", "[PHONE_2]", "[PERSON_1]")     # original value contains a token literal
    result = restore("[PERSON_1]", "t-nest", store=store)
    assert result == "[PHONE_2]", "single pass: the inserted text must not be re-scanned"
    assert result.error_code is None


def test_unknown_placeholder_keeps_the_output_and_sets_the_error_code() -> None:
    store = InMemoryMappingStore()
    redacted = redact({"task_id": "t-unk", "name": "郑海涛"}, "visit_minutes", store=store)
    mixed = f"确认 {redacted['name']}，另见 [PERSON_9]。"
    result = restore(mixed, "t-unk", store=store)
    assert result.error_code == "UNKNOWN_PLACEHOLDER"
    assert result.unknown_placeholders == ("[PERSON_9]",)
    assert "郑海涛" in result
    assert "[PERSON_9]" in result


def test_restore_returns_a_string() -> None:
    store = InMemoryMappingStore()
    redact({"task_id": "t-str", "mobile": "13800002222"}, "visit_minutes", store=store)
    result = restore("[PHONE_1]", "t-str", store=store)
    assert isinstance(result, str)
    assert result == "13800002222"
    assert result.output == "13800002222"
    assert result.error_code is None


# ------------------------------------------------------------------ structure
def test_nested_lists_and_dicts_are_redacted() -> None:
    payload = {
        "task_id": "t-nested",
        "rows": [[{"mobile": "13812345678", "email": "a@example-fictional.test"}]],
        "names": ["王芳"],
    }
    register_sensitive("13812345678", "a@example-fictional.test", "王芳")
    redacted = redact(payload, "lead_enrich", store=InMemoryMappingStore(), contact_names=["王芳"])
    text = dump(redacted)
    assert "13812345678" not in text
    assert "a@example-fictional.test" not in text
    assert "王芳" not in text
    assert redacted["rows"][0][0]["mobile"] == "[PHONE_1]"
    assert redacted["names"] == ["[PERSON_1]"]


def test_redaction_is_idempotent() -> None:
    store = InMemoryMappingStore()
    once = redact({"task_id": "t-idem", "name": "赵雅琴", "note": "赵雅琴 13800003333"},
                  "visit_minutes", store=store, contact_names=["赵雅琴"])
    twice = redact(once, "visit_minutes", store=store, contact_names=["赵雅琴"])
    assert twice == once


def test_wechat_label_is_kept_while_the_id_is_masked() -> None:
    payload = {"task_id": "t-wx", "note": "请加微信: zhangwei88 联系"}
    register_sensitive("zhangwei88")
    store = InMemoryMappingStore()
    redacted = redact(payload, "visit_minutes", store=store)
    assert redacted["note"] == "请加微信: [WECHAT_1] 联系"
    assert restore(redacted["note"], "t-wx", store=store) == payload["note"]


def test_formatted_mobile_and_landline_with_extension_restore_verbatim() -> None:
    note = "手机 +86 138 1234 5678，固话 010-88886666-123。"
    register_sensitive("+86 138 1234 5678", "010-88886666-123")
    store = InMemoryMappingStore()
    redacted = redact({"task_id": "t-fmt", "note": note}, "visit_minutes", store=store)
    assert "138 1234 5678" not in redacted["note"]
    assert "88886666" not in redacted["note"]
    assert restore(redacted["note"], "t-fmt", store=store) == note


def test_address_in_free_text_is_redacted() -> None:
    note = "寄件地址：虚构市示例区演示路 9 号 3 栋 502 室，收件人另行通知。"
    register_sensitive("虚构市示例区演示路 9 号")
    store = InMemoryMappingStore()
    redacted = redact({"task_id": "t-addr", "note": note}, "visit_minutes", store=store)
    assert "演示路" not in redacted["note"]
    assert "[ADDR_1]" in redacted["note"]
    assert "502 室" not in redacted["note"]


def test_contact_dictionary_is_loaded_per_org_from_the_crm_stub() -> None:
    directory = StubContactDirectory.from_records(
        [
            {"org_id": "org-01", "name": "张小明"},
            {"org_id": "org-02", "name": "李芳华"},
        ]
    )
    payload = {"task_id": "t-org-dict", "org_id": "org-01", "note": "张小明与李芳华来访"}
    register_sensitive("张小明", "李芳华")
    redacted = redact(payload, "visit_minutes", store=InMemoryMappingStore(), directory=directory)
    assert "张小明" not in redacted["note"]
    assert "李芳华" in redacted["note"], "only the org's own contacts are in its dictionary"


def test_longest_contact_name_wins() -> None:
    redactor = Redactor(InMemoryMappingStore(), contact_names=["欧阳娜娜", "欧阳娜"])
    out = redactor.redact({"task_id": "t-long", "note": "欧阳娜娜与欧阳娜是虚构联系人"}, "visit_minutes", "t-long")
    assert "欧阳娜娜" not in out["note"]
    assert out["note"].count("[PERSON_") == 2


def test_single_character_dictionary_entry_is_ignored() -> None:
    # CJK has no \b: a one-character term would match everywhere, so it is skipped.
    redactor = Redactor(InMemoryMappingStore(), contact_names=["王", "王建国"])
    out = redactor.redact({"task_id": "t-1ch", "note": "王建国与王经理"}, "visit_minutes", "t-1ch")
    assert "王建国" not in out["note"]
    assert "王经理" in out["note"]


def test_address_field_is_replaced_whatever_its_format() -> None:
    # field layer is key-based: no street suffix needed
    payload = {"task_id": "t-addr-field", "address": "三层东侧洽谈区"}
    out = redact(payload, "visit_minutes", store=InMemoryMappingStore())
    assert out["address"] == "[ADDR_1]"


def test_placeholder_never_contains_the_original_value() -> None:
    phone = "13987654321"
    redacted = redact({"task_id": "t-token", "mobile": phone}, "visit_minutes", store=InMemoryMappingStore())
    token = redacted["mobile"]
    assert token == "[PHONE_1]"
    assert phone not in token and phone[-4:] not in token


def test_placeholders_are_numbered_per_kind() -> None:
    payload = {
        "task_id": "t-kinds",
        "name": "吴晓燕",
        "mobile": "13800004444",
        "email": "wu@example-fictional.test",
    }
    redacted = redact(payload, "visit_minutes", store=InMemoryMappingStore())
    assert redacted["name"] == "[PERSON_1]"
    assert redacted["mobile"] == "[PHONE_1]"
    assert redacted["email"] == "[EMAIL_1]"


def test_payload_must_be_a_mapping() -> None:
    with pytest.raises(TypeError):
        redact(["not", "a", "mapping"], "visit_minutes")  # type: ignore[arg-type]


def test_org_list_is_redacted_when_the_task_does_not_allow_it() -> None:
    payload = {"task_id": "t-orgs", "note": "分别对接星海创意科技与云帆商务咨询。"}
    redacted = redact(payload, "visit_minutes", store=InMemoryMappingStore(), org_names=ORGS)
    assert "星海创意科技" not in redacted["note"]
    assert "云帆商务咨询" not in redacted["note"]
