"""Focused tests for dynamic repository routing."""

import asyncio
import json

from agent.repo_router import (
    RepositoryCatalog,
    extract_repo_tags,
    legacy_repo_hints,
    previous_repos_from_events,
    reset_repo_catalog_cache,
    route_repositories,
    scoped_knowledge_queries,
)


class FakeTool:
    def __init__(self, result):
        self.result = result
        self.calls = []

    async def ainvoke(self, payload):
        self.calls.append(payload)
        return self.result


def _topology_payload():
    return {
        "productLine": "soulchill",
        "nodes": [
            {
                "repoId": "live_ios/SoulChill",
                "displayName": "SoulChill",
                "techStack": "iOS",
                "layerName": "App客户端",
                "description": "SoulChill iOS 客户端",
                "localPath": None,
            },
            {
                "repoId": "live/soulchill/room-web",
                "displayName": "room-web",
                "techStack": "Java",
                "layerName": "Web接口层",
                "description": "房间 Web API",
                "localPath": "/repos/room-web",
            },
            {
                "repoId": "live/fproject-api",
                "displayName": "fproject-api",
                "techStack": "PHP",
                "layerName": "Web接口层",
                "description": "客户端 BFF",
                "localPath": "/repos/fproject-api",
            },
            {
                "repoId": "live/soulchill/teamlens",
                "displayName": "TeamLens",
                "techStack": "TypeScript",
                "layerName": "前端",
                "description": "研发协作平台",
                "localPath": "/repos/teamlens",
            },
            {
                "repoId": "fe-fproject/soulchill-activity-projects/2026newyear",
                "displayName": "2026newyear",
                "techStack": "Vue",
                "layerName": "前端",
                "description": "2026 新年活动前端",
                "localPath": "/repos/2026newyear",
            },
            {
                "repoId": "fe-fproject/soulchill-activity",
                "displayName": "soulchill-activity",
                "techStack": "Vue",
                "layerName": "前端",
                "description": "SoulChill 活动公共前端",
                "localPath": "/repos/soulchill-activity",
            },
        ],
        "edges": [
            {
                "fromRepoId": "fe-fproject/soulchill-activity-projects/2026newyear",
                "toRepoId": "live/fproject-api",
                "protocol": "HTTP API",
                "confidence": 0.7,
            }
        ],
    }


def _knowledge_payload(*repo_ids):
    return {
        "results": [
            {
                "title": f"[项目概览] {repo_id}",
                "summary": f"{repo_id} 业务概览",
                "confidence": 0.65,
                "tags": [f"repo:{repo_id}", "type:overview"],
            }
            for repo_id in repo_ids
        ]
    }


def _mcp_text_blocks(payload):
    return [{"type": "text", "text": json.dumps(payload, ensure_ascii=False)}]


def test_extract_repo_tags_keeps_nested_paths():
    text = json.dumps(_knowledge_payload(
        "fe-fproject/soulchill-activity-projects/2026newyear",
        "live/soulchill/room-web",
    ))

    assert extract_repo_tags(text) == [
        "fe-fproject/soulchill-activity-projects/2026newyear",
        "live/soulchill/room-web",
    ]


def test_knowledge_search_fans_out_with_project_scope_and_bounded_limit():
    queries = scoped_knowledge_queries(
        {"query": "智数埋点", "limit": 8},
        ["soulchill/game-center", "soulchill/third-game", "soulchill/game-center"],
    )

    assert [item["project_id"] for item in queries] == [
        "soulchill/game-center", "soulchill/third-game",
    ]
    assert all(item["product_line"] == "soulchill" for item in queries)
    assert all(item["limit"] == 4 for item in queries)


def test_knowledge_search_replaces_out_of_route_project_scope():
    queries = scoped_knowledge_queries(
        {"query": "智数埋点", "project_id": "sc-bug-report"},
        ["soulchill/game-center"],
    )

    assert queries == [{
        "query": "智数埋点",
        "project_id": "soulchill/game-center",
        "product_line": "soulchill",
        "limit": 5,
    }]


def test_catalog_resolves_legacy_and_full_repo_names():
    catalog = RepositoryCatalog.from_payload(_topology_payload())

    assert catalog.resolve("room-web") == ["live/soulchill/room-web"]
    assert catalog.resolve("soulchill/room-web") == ["live/soulchill/room-web"]
    assert catalog.resolve(
        "fe-fproject/soulchill-activity-projects/2026newyear"
    ) == ["fe-fproject/soulchill-activity-projects/2026newyear"]


def test_ios_layer_signal_can_correct_backend_first_semantic_result():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "live/soulchill/room-web",
        ))),
    }

    result = asyncio.run(route_repositories(
        "iOS 客户端房间麦位 UI 切换后没有刷新",
        tools,
    ))

    assert result.selected_repos[0] == "live_ios/SoulChill"
    assert "live/soulchill/room-web" in result.selected_repos


def test_real_mcp_text_block_shape_is_parsed():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(_mcp_text_blocks(_topology_payload())),
        "search_knowledge": FakeTool(_mcp_text_blocks(_knowledge_payload(
            "fe-fproject/soulchill-activity-projects/2026newyear",
        ))),
    }

    result = asyncio.run(route_repositories(
        "2026 新年活动页面入口和接口调用",
        tools,
    ))

    assert result.used_dynamic_catalog
    assert result.used_knowledge_search
    assert result.selected_repos[0] == (
        "fe-fproject/soulchill-activity-projects/2026newyear"
    )


def test_specific_business_hint_suppresses_generic_failure_fanout():
    assert legacy_repo_hints(
        "支付成功但钱包余额没有刷新，帮我排查接口"
    ) == ["wallet-web", "fproject-api"]

    reset_repo_catalog_cache()
    result = asyncio.run(route_repositories(
        "支付成功但钱包余额没有刷新，帮我排查接口",
        {},
    ))
    assert result.selected_repos == ["wallet-web", "fproject-api"]


def test_unqualified_anniversary_does_not_route_to_previous_year_page():
    assert "anniversary2025" not in legacy_repo_hints(
        "周年庆活动上线了吗，我想预览页面效果"
    )
    assert "anniversary2025" in legacy_repo_hints("预览6周年庆页面")


def test_semantic_frontend_hit_beats_legacy_activity_fallback():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "fe-fproject/soulchill-activity-projects/2026newyear",
        ))),
    }

    result = asyncio.run(route_repositories(
        "2026 新年活动页面入口和接口调用",
        tools,
    ))

    assert result.selected_repos[0] == (
        "fe-fproject/soulchill-activity-projects/2026newyear"
    )
    assert "live/fproject-api" in result.selected_repos


def test_explicit_repo_path_is_pinned():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "live/soulchill/room-web",
        ))),
    }

    result = asyncio.run(route_repositories(
        "检查 fe-fproject/soulchill-activity-projects/2026newyear 的接口",
        tools,
    ))

    assert result.selected_repos[0] == (
        "fe-fproject/soulchill-activity-projects/2026newyear"
    )
    assert result.candidates[0].pinned
    assert "fe-fproject/soulchill-activity" not in result.selected_repos


def test_explicit_unregistered_repo_name_is_kept_and_pinned():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "live/soulchill/room-web",
        ))),
    }

    result = asyncio.run(route_repositories(
        "检查 sc-agent 仓库中 /health 路由定义在哪",
        tools,
    ))

    assert result.selected_repos[0] == "sc-agent"
    assert result.candidates[0].pinned


def test_explicit_repo_detection_ignores_assistant_follow_up_context():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "live/soulchill/room-web",
        ))),
    }

    result = asyncio.run(route_repositories(
        "那语音房入口的展示条件呢\n\n"
        "[上一轮回答] TeamLens 记录显示业务后端代码实现与后台配置",
        tools,
        explicit_message="那语音房入口的展示条件呢",
    ))

    teamlens = next(
        (item for item in result.candidates if item.repo_id == "live/soulchill/teamlens"),
        None,
    )
    assert teamlens is None or not teamlens.pinned
    assert result.selected_repos[0] == "live/soulchill/room-web"


def test_previous_route_is_available_for_contextual_follow_up():
    events = [
        {"type": "repo_route", "selected_repos": ["live/soulchill/room-web"]},
        {"type": "tool_end", "name": "cg_context"},
    ]

    assert previous_repos_from_events(events) == ["live/soulchill/room-web"]


def test_contextual_repo_reference_keeps_previous_primary_repo():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "live/soulchill/room-web",
        ))),
    }

    result = asyncio.run(route_repositories(
        "继续看这个仓库的登录流程",
        tools,
        previous_repos=[
            "fe-fproject/soulchill-activity-projects/2026newyear",
            "live/fproject-api",
        ],
    ))

    assert result.selected_repos[0] == (
        "fe-fproject/soulchill-activity-projects/2026newyear"
    )
    assert result.candidates[0].pinned


def test_caller_repository_scope_restricts_dynamic_candidates():
    reset_repo_catalog_cache()
    tools = {
        "query_topology": FakeTool(json.dumps(_topology_payload())),
        "search_knowledge": FakeTool(json.dumps(_knowledge_payload(
            "fe-fproject/soulchill-activity-projects/2026newyear",
            "live/soulchill/room-web",
        ))),
    }

    result = asyncio.run(route_repositories(
        "分析活动接口",
        tools,
        allowed_repos=["room-web"],
    ))

    assert result.selected_repos == ["live/soulchill/room-web"]


if __name__ == "__main__":
    test_extract_repo_tags_keeps_nested_paths()
    test_catalog_resolves_legacy_and_full_repo_names()
    test_ios_layer_signal_can_correct_backend_first_semantic_result()
    test_real_mcp_text_block_shape_is_parsed()
    test_specific_business_hint_suppresses_generic_failure_fanout()
    test_semantic_frontend_hit_beats_legacy_activity_fallback()
    test_explicit_repo_path_is_pinned()
    test_explicit_unregistered_repo_name_is_kept_and_pinned()
    test_explicit_repo_detection_ignores_assistant_follow_up_context()
    test_previous_route_is_available_for_contextual_follow_up()
    test_contextual_repo_reference_keeps_previous_primary_repo()
    test_caller_repository_scope_restricts_dynamic_candidates()
    print("repo router tests passed")
