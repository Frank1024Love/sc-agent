"""Regression tests for deterministic freshness and page-preview signals."""

import json

from agent.request_features import (
    latest_requirement_reference,
    page_repo_matches_current_target,
    prioritize_required_tools,
    requires_frontend_page_preview,
    teamlens_search_query,
)


ORIGINAL_REQUEST = "周年庆的活动上线了么，大概包括哪些玩法，我想预览相关的页面效果"


def test_original_request_requires_preview_and_concise_teamlens_search():
    assert requires_frontend_page_preview(ORIGINAL_REQUEST)
    assert requires_frontend_page_preview("前端页面有哪些模块")
    assert requires_frontend_page_preview("这个活动页的功能是什么")
    assert not requires_frontend_page_preview("需求页面字段怎么存储")
    assert not requires_frontend_page_preview("前端接口怎么实现")
    assert teamlens_search_query(ORIGINAL_REQUEST) == "周年庆"
    assert teamlens_search_query("开斋节活动上线了吗") == "开斋节活动"
    assert teamlens_search_query("SoulChill 4.31 版本状态") == "SoulChill 4.31"


def test_required_tools_survive_a_bounded_catalog():
    catalog = [f"tool_{index}" for index in range(30)] + [
        "search", "get_requirement", "get_product_doc", "inspect_frontend_page",
    ]

    prioritized = prioritize_required_tools(catalog, ORIGINAL_REQUEST)

    assert prioritized[:4] == (
        "search", "get_requirement", "get_product_doc", "inspect_frontend_page",
    )


def test_latest_anniversary_requirement_beats_input_order():
    result = json.dumps([
        {"type": "requirement", "id": "req-6", "title": "REQ-099 6周年庆"},
        {"type": "requirement", "id": "req-7", "title": "REQ-106 7周年庆", "subtitle": "已上线"},
    ], ensure_ascii=False)

    assert latest_requirement_reference(result) == {
        "id": "req-7",
        "title": "REQ-106 7周年庆",
        "status": "已上线",
    }


def test_current_anniversary_request_rejects_old_page_but_explicit_old_request_allows_it():
    repo = "fe-fproject/soulchill-activity-projects/anniversary2025"
    latest = "REQ-106 7周年庆 已上线"

    assert not page_repo_matches_current_target(
        ORIGINAL_REQUEST, repo, latest, current_year=2026,
    )
    assert page_repo_matches_current_target(
        "我想预览6周年庆页面", repo, latest + " updatedAt=2026-09-04", current_year=2026,
    )


def test_newer_authoritative_year_rejects_an_old_periodic_page():
    assert not page_repo_matches_current_target(
        "我想预览今年活动页面",
        "fe-fproject/halloween2025",
        "2026 万圣节活动 已上线",
        current_year=2026,
    )
