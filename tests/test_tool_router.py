"""Focused tests for bounded intent-based tool routing."""

import importlib.util
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace

langchain_core = ModuleType("langchain_core")
langchain_tools = ModuleType("langchain_core.tools")
langchain_tools.BaseTool = object
sys.modules.setdefault("langchain_core", langchain_core)
sys.modules.setdefault("langchain_core.tools", langchain_tools)

SOURCE = Path(__file__).resolve().parents[1] / "agent" / "tool_router.py"
SPEC = importlib.util.spec_from_file_location("tool_router_under_test", SOURCE)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)
select_tools_for_intent = MODULE.select_tools_for_intent
detect_intent = MODULE.detect_intent
is_read_only_tool = MODULE.is_read_only_tool
is_analysis_tool = MODULE.is_analysis_tool
get_skill_hint = MODULE.get_skill_hint
prioritize_tools_for_request = MODULE.prioritize_tools_for_request
bound_tools_for_execution = MODULE.bound_tools_for_execution


def tool(name: str, description: str = "", metadata=None):
    return SimpleNamespace(name=name, description=description, metadata=metadata or {})


def test_unknown_intent_does_not_bind_the_entire_catalog():
    builtins = [
        tool("recall_memory"), tool("code_search"), tool("code_read"),
        tool("list_repos"), tool("calculator"),
    ]
    mcp = [tool(f"unrelated_tool_{index}") for index in range(100)]

    selected = select_tools_for_intent(builtins, mcp, None, max_tools=12)

    assert 5 <= len(selected) <= 12
    assert "recall_memory" in {item.name for item in selected}
    assert len(selected) < len(builtins) + len(mcp)


def test_bug_intent_keeps_relevant_dynamic_mcp_tools():
    builtins = [
        tool("recall_memory"), tool("code_search"), tool("code_read"),
        tool("list_repos"), tool("calculator"),
    ]
    mcp = [tool("get_bug"), tool("save_diagnosis"), tool("calendar_create_event")]

    selected = select_tools_for_intent(builtins, mcp, "bug_analysis", max_tools=12)
    names = {item.name for item in selected}

    assert "get_bug" in names
    assert "save_diagnosis" in names
    assert "calendar_create_event" not in names


def test_router_deduplicates_builtin_and_mcp_names():
    selected = select_tools_for_intent(
        [tool("recall_memory"), tool("code_search"), tool("code_read")],
        [tool("recall_memory"), tool("code_context"), tool("list_repos")],
        "code_query",
        max_tools=10,
    )
    names = [item.name for item in selected]

    assert names.count("recall_memory") == 1


def test_knowledge_intent_keeps_teamlens_requirement_tools():
    selected = select_tools_for_intent(
        [tool("recall_memory"), tool("search_knowledge"), tool("code_context")],
        [tool("get_requirement"), tool("list_versions"), tool("calendar_create_event")],
        "knowledge_query",
        max_tools=10,
    )
    names = {item.name for item in selected}

    assert "get_requirement" in names
    assert "list_versions" in names
    assert "calendar_create_event" not in names


def test_business_logic_question_routes_to_code_tools():
    assert detect_intent("游戏中心入口的展示逻辑是什么？") == "code_query"


def test_route_definition_lookup_routes_to_code_tools():
    assert detect_intent(
        "请只读检查 sc-agent 仓库中 /health 路由定义在哪"
    ) == "code_query"


def test_tracking_code_location_routes_to_code_tools():
    assert detect_intent("这个埋点在代码哪里上报？") == "code_query"


def test_dingtalk_document_question_routes_to_knowledge_tools():
    assert detect_intent("搜索钉钉文档里的会员等级方案") == "knowledge_query"


def test_log_evidence_requirement_loads_es_query_router():
    hint = get_skill_hint(
        "bug_analysis",
        required_sources=("code", "logs"),
        message="这个接口为什么失败？",
    )

    assert hint and 'load_skill("es-query-router")' in hint


def test_explicit_es_query_loads_router_without_analyzer_signal():
    hint = get_skill_hint("knowledge_query", message="查询 ES 中的请求记录")

    assert hint and 'load_skill("es-query-router")' in hint


def test_non_log_server_operation_does_not_load_es_query_router():
    assert get_skill_hint("server_ops", message="查看服务器磁盘空间") is None


def test_existing_skill_hint_is_preserved_when_logs_are_required():
    hint = get_skill_hint(
        "alarm_analysis",
        required_sources=("logs",),
        message="分析这个报警",
    )

    assert hint and 'load_skill("sc-alarm-analyzer")' in hint
    assert 'load_skill("es-query-router")' in hint


def test_teamlens_readonly_profile_excludes_side_effect_and_unknown_tools():
    selected = select_tools_for_intent(
        [
            tool("recall_memory"), tool("code_search"), tool("query_pangu_config"),
            tool("run_shell"), tool("write_file"),
        ],
        [tool("get_bug"), tool("save_diagnosis"), tool("mystery_capability")],
        "bug_analysis",
        max_tools=12,
        read_only=True,
    )
    names = {item.name for item in selected}

    assert {"recall_memory", "code_search", "query_pangu_config", "get_bug"} <= names
    assert not {"run_shell", "write_file", "save_diagnosis", "mystery_capability"} & names
    assert is_read_only_tool(tool("diagnose_bug"))
    assert not is_read_only_tool(tool("dingtalk_notify"))


def test_teamlens_analysis_profile_keeps_all_analysis_tools():
    selected = select_tools_for_intent(
        [
            tool("recall_memory"), tool("code_search"), tool("repo_pull"),
            tool("run_shell"), tool("write_file"), tool("http_request"),
        ],
        [tool("get_requirement"), tool("save_diagnosis")],
        "knowledge_query",
        max_tools=12,
        analysis_safe=True,
    )
    names = {item.name for item in selected}

    assert {"recall_memory", "code_search", "repo_pull", "run_shell", "get_requirement"} <= names
    assert not {"write_file", "http_request", "save_diagnosis"} & names
    assert is_analysis_tool(tool("repo_pull"))
    assert is_analysis_tool(tool("run_shell"))


def test_teamlens_analysis_profile_does_not_prune_or_intent_filter_tools():
    catalog = [
        tool("recall_memory"), tool("load_skill"), tool("run_shell"),
        tool("cg_search"), tool("cg_context"), tool("cg_callers"),
        tool("cg_callees"), tool("cg_impact"), tool("cg_trace"),
        tool("cg_explore"),
        *[tool(f"query_analysis_source_{index}") for index in range(60)],
    ]

    selected = select_tools_for_intent(
        catalog, [], "knowledge_query", max_tools=0, analysis_safe=True,
    )
    names = {item.name for item in selected}

    assert len(selected) == len(catalog)
    assert {
        "load_skill", "run_shell", "cg_search", "cg_context", "cg_callers",
        "cg_callees", "cg_impact", "cg_trace", "cg_explore",
    } <= names


def test_codegraph_and_config_are_prioritized_without_pruning_catalog():
    catalog = [
        tool("code_search"), tool("code_read"), tool("run_shell"),
        tool("load_skill"), tool("cg_callers"), tool("cg_context"),
        tool("query_pangu_config"), tool("get_requirement"),
    ]

    ordered = prioritize_tools_for_request(
        catalog,
        candidate_tools=("code_search",),
        required_sources=("code", "config"),
    )
    names = [item.name for item in ordered]

    assert len(names) == len(catalog)
    assert names[:3] == ["cg_context", "cg_callers", "code_search"]
    assert names.index("query_pangu_config") < names.index("get_requirement")


def test_execution_binding_is_bounded_without_losing_the_available_catalog():
    catalog = [tool(f"query_source_{index}") for index in range(60)]

    initially_bound = bound_tools_for_execution(catalog, max_tools=24)
    expanded = bound_tools_for_execution(catalog, max_tools=36)

    assert len(initially_bound) == 24
    assert len(expanded) == 36
    assert expanded[:24] == initially_bound
    assert len(catalog) == 60


def test_page_and_latest_requirement_tools_are_bound_before_generic_code_tools():
    catalog = [
        tool("code_search"), tool("cg_context"), tool("get_requirement"),
        tool("inspect_frontend_page"), tool("search"), tool("get_product_doc"),
        *[tool(f"query_source_{index}") for index in range(30)],
    ]

    ordered = prioritize_tools_for_request(
        catalog,
        candidate_tools=(
            "search", "get_requirement", "get_product_doc", "inspect_frontend_page",
        ),
        required_sources=("teamlens", "code"),
    )

    assert [item.name for item in ordered[:4]] == [
        "search", "get_requirement", "get_product_doc", "inspect_frontend_page",
    ]


def test_new_mcp_tools_are_ranked_from_descriptions_before_catalog_cutoff():
    catalog = [tool(f"query_source_{index}") for index in range(35)] + [
        tool("search_track_events", "搜索埋点定义，按事件描述和模块过滤"),
        tool("get_track_event", "读取单个埋点的完整参数定义"),
        tool("create_track_event", "登记埋点"),
    ]
    authorized = select_tools_for_intent(
        [], catalog, "knowledge_query", max_tools=0, analysis_safe=True,
    )

    ordered = prioritize_tools_for_request(authorized, message="搜索房间入口埋点")
    bound = [item.name for item in bound_tools_for_execution(ordered, max_tools=24)]

    assert bound[0] == "search_track_events"
    assert "get_track_event" in bound
    assert "create_track_event" not in {item.name for item in authorized}


def test_specific_mcp_search_beats_generic_search_candidate():
    catalog = [
        tool("search", "搜索团队需求和缺陷"),
        tool("search_track_events", "搜索埋点定义，按事件描述过滤"),
    ]

    ordered = prioritize_tools_for_request(
        catalog,
        candidate_tools=("search", "search_track_events"),
        required_sources=("teamlens",),
        message="搜索房间入口埋点定义",
    )

    assert ordered[0].name == "search_track_events"


def test_new_mcp_capability_needs_no_static_intent_entry():
    catalog = [tool(f"query_source_{index}") for index in range(30)]
    new_tool = tool(
        "new_external_capability", "Look up instrumentation definitions",
        {"side_effect": "read", "tags": ["埋点参数说明"]},
    )
    authorized = select_tools_for_intent(
        [], [*catalog, new_tool], "knowledge_query", max_tools=0,
    )

    ordered = prioritize_tools_for_request(authorized, message="查询埋点参数说明")

    assert ordered[0].name == "new_external_capability"
    assert ordered[0] in bound_tools_for_execution(ordered, max_tools=24)


def test_zero_execution_limit_preserves_small_installation_compatibility():
    catalog = [tool(f"query_source_{index}") for index in range(8)]

    assert bound_tools_for_execution(catalog, max_tools=0) == catalog


if __name__ == "__main__":
    test_unknown_intent_does_not_bind_the_entire_catalog()
    test_bug_intent_keeps_relevant_dynamic_mcp_tools()
    test_router_deduplicates_builtin_and_mcp_names()
    test_knowledge_intent_keeps_teamlens_requirement_tools()
    test_business_logic_question_routes_to_code_tools()
    test_route_definition_lookup_routes_to_code_tools()
    test_dingtalk_document_question_routes_to_knowledge_tools()
    test_teamlens_readonly_profile_excludes_side_effect_and_unknown_tools()
    test_teamlens_analysis_profile_keeps_all_analysis_tools()
    test_teamlens_analysis_profile_does_not_prune_or_intent_filter_tools()
    test_codegraph_and_config_are_prioritized_without_pruning_catalog()
    test_execution_binding_is_bounded_without_losing_the_available_catalog()
    test_zero_execution_limit_preserves_small_installation_compatibility()
    print("tool router tests passed")
