"""CRM contact dictionary stub (S2-CRM integration point)."""

from __future__ import annotations

from app.modules.sai.crm import StaticContactDirectory, StubContactDirectory


def test_records_are_grouped_by_org() -> None:
    directory = StubContactDirectory.from_records(
        [
            {"org_id": "org-01", "name": "张小明"},
            {"org_id": "org-01", "name": "李芳华"},
            {"org_id": "org-02", "name": "王建国"},
            {"org_id": "", "name": "忽略"},
            {"org_id": "org-03", "name": ""},
        ]
    )
    assert directory.names_for_org("org-01") == ("张小明", "李芳华")
    assert directory.names_for_org("org-02") == ("王建国",)
    assert directory.names_for_org("org-99") == ()


def test_static_directory_serves_one_list() -> None:
    directory = StaticContactDirectory(["赵雅琴"])
    assert directory.names_for_org("any") == ("赵雅琴",)
