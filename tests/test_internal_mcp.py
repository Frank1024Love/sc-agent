"""Internal MCP configuration, runtime isolation and routing regressions."""

import asyncio
import importlib
import sys
from types import ModuleType, SimpleNamespace
from unittest.mock import patch
from unittest import SkipTest

from agent.internal_mcp import (
    DINGTALK_DOCS_TOOLS, DINGTALK_SHEETS_TOOLS, INTERNAL_READ_TOOLS,
    INTERNAL_SERVERS, LOGSEARCH_SEQUENCE, internal_tools_for_request,
)
from agent.evidence import source_for_tool
from agent.request_analyzer import analyze_request
from agent.request_features import prioritize_required_tools


def fake_tool(name):
    return SimpleNamespace(name=name, description="Call resolve_cluster_index first",
                           metadata=None)


def manager_module():
    # Most repository tests also run without the full application dependencies.
    if "langchain_core.tools" not in sys.modules:
        try:
            importlib.import_module("langchain_core.tools")
        except ImportError:
            core = ModuleType("langchain_core")
            tools = ModuleType("langchain_core.tools")
            tools.BaseTool = object
            sys.modules["langchain_core"] = core
            sys.modules["langchain_core.tools"] = tools
    return importlib.import_module("agent.mcp_tools")


def test_server_config_has_isolated_auth_and_opt_in():
    module = manager_module()
    env = {"LOGSEARCH_MCP_URL": "http://logs.example/mcp", "LOGSEARCH_TOKEN": "test-only",
           "SC_MCP_URL": "https://sc.example/mcp",
           "DINGTALK_DOCS_MCP_URL": "https://gw.dingtalk.com/server/docs?key=test-only",
           "DINGTALK_SHEETS_MCP_URL": "https://gw.dingtalk.com/server/sheets?key=test-only"}
    with patch.dict("os.environ", env, clear=True):
        importlib.reload(module)
        assert module.MCP_SERVERS_CONFIG["logsearch"]["headers"] == {
            "AI-Task-LLM-User-Token": "test-only",
        }
        assert module.MCP_SERVERS_CONFIG["sc-mcp"]["headers"] == {
            "AI-Task-LLM-User-Token": "test-only",
        }
        # DingTalk credentials live in the URL query string; no header is forwarded.
        assert "headers" not in module.MCP_SERVERS_CONFIG["dingtalk_docs"]
        assert "headers" not in module.MCP_SERVERS_CONFIG["dingtalk_sheets"]
    with patch.dict("os.environ", {"SC_MCP_URL": env["SC_MCP_URL"]}, clear=True):
        importlib.reload(module)
        assert not module.MCP_SERVERS_CONFIG
    importlib.reload(module)


def test_dingtalk_servers_share_names_but_namespaces_isolate_reads():
    assert not (DINGTALK_DOCS_TOOLS & DINGTALK_SHEETS_TOOLS)
    module = manager_module()

    class Client:
        async def get_tools(self, server_name):
            if server_name == "dingtalk_docs":
                return [fake_tool("search_documents"), fake_tool("create_document")]
            return [fake_tool("get_all_sheets"), fake_tool("submit_export_job"),
                    fake_tool("query_export_job")]

    async def run():
        manager = module.MCPToolManager()
        with patch.object(module, "MCP_SERVERS_CONFIG",
                          {"dingtalk_docs": {}, "dingtalk_sheets": {}}):
            tools = await manager._load_tools(Client())
        assert {tool.name for tool in tools} == {
            "dingtalk_docs__search_documents", "dingtalk_sheets__get_all_sheets",
        }

    asyncio.run(run())


def test_loading_namespaces_only_reviewed_tools_and_preserves_legacy_names():
    module = manager_module()

    class Client:
        async def get_tools(self, server_name):
            if server_name == "teamlens":
                return [fake_tool("get_document")]
            return [fake_tool(name) for name in (*INTERNAL_SERVERS[server_name][1], "delete_index")]

    async def run():
        manager = module.MCPToolManager()
        with patch.object(module, "MCP_SERVERS_CONFIG",
                          {"teamlens": {}, **{name: {} for name in INTERNAL_SERVERS}}):
            tools = await manager._load_tools(Client())
        assert {tool.name for tool in tools} == INTERNAL_READ_TOOLS | {"get_document"}
        for tool in tools:
            if tool.name == "get_document":
                continue
            assert tool.metadata["side_effect"] == "read"
            assert tool.metadata["remote_tool_name"] == tool.name.split("__", 1)[1]
        query = next(tool for tool in tools if tool.name == "logsearch__query_logs")
        assert "logsearch__resolve_cluster_index" in query.description

    asyncio.run(run())


def test_one_server_outage_preserves_other_servers_and_cached_catalog():
    module = manager_module()

    class Client:
        failing = False

        async def get_tools(self, server_name):
            if server_name == "logsearch" and self.failing:
                raise RuntimeError("secret-must-not-appear")
            if server_name == "logsearch":
                return [fake_tool("query_logs")]
            return [fake_tool("get_bug" if not self.failing else "get_requirement")]

    async def run():
        manager, client = module.MCPToolManager(), Client()
        with patch.object(module, "MCP_SERVERS_CONFIG", {"teamlens": {}, "logsearch": {}}):
            await manager._load_tools(client)
            client.failing = True
            tools = await manager._load_tools(client)
            assert {t.name for t in tools} == {"get_requirement", "logsearch__query_logs"}
            assert manager.status["server_status"]["logsearch"]["status"] == "stale"
            assert "secret-must-not-appear" not in str(manager.status)
            fresh = module.MCPToolManager()
            assert {t.name for t in await fresh._load_tools(client)} == {"get_requirement"}
            assert fresh.status["server_status"]["logsearch"]["status"] == "error"

    asyncio.run(run())


def test_representative_scenarios_prioritize_specialized_queries():
    for text, first in (
        ("查 PHP Fatal 日志", "sc_mcp__search_php_error_log"),
        ("用户 123 的业务日志", "sc_mcp__search_business_log"),
        ("IM TCP 鉴权断连", "sc_mcp__search_sc_im_tcp_log"),
        ("用户 123 提现失败，是否在黑名单", "sc_mcp__check_user_blacklists"),
        ("查用户 123 的资料", "sc_mcp__get_user_info"),
        ("按国家筛选用户", "sc_mcp__search_user_info"),
        ("查房间 456 的在线状态", "sc_mcp__get_room_info"),
        ("按国家筛选房间", "sc_mcp__search_room_info"),
        ("CC 配置是谁修改的", "sc_mcp__search_pangu_config_history"),
        ("room-web Java 日志", "logsearch__resolve_cluster_index"),
        ("分析 tunnel 的 Redis 调用", "logsearch__resolve_cluster_index"),
        ("查 sc-mcp 数据", "sc_mcp__list_indices"),
        ("读一下这个钉钉文档 https://alidocs.dingtalk.com/i/nodes/abc", "dingtalk_docs__get_document_info"),
        ("钉钉表格里最近谁改了排期", "dingtalk_sheets__get_all_sheets"),
    ):
        assert internal_tools_for_request(text)[0] == first
    assert internal_tools_for_request("介绍一下最新活动页面") == ()


def test_internal_evidence_does_not_become_product_documents():
    for name in INTERNAL_READ_TOOLS:
        if name.startswith(("dingtalk_docs__", "dingtalk_sheets__")):
            expected = "knowledge"
        elif name.endswith("search_pangu_config_history"):
            expected = "config"
        elif name in {
            "sc_mcp__get_user_info", "sc_mcp__search_user_info",
            "sc_mcp__get_room_info", "sc_mcp__search_room_info",
        }:
            expected = "database"
        else:
            expected = "logs"
        assert source_for_tool(name) == expected


def test_tools_survive_bounded_catalog_and_analyzer_failure():
    from agent import request_analyzer
    from agent.tool_router import (
        bound_tools_for_execution, is_analysis_tool, prioritize_tools_for_request,
        select_tools_for_intent,
    )

    class FailingLLM:
        async def ainvoke(self, _messages):
            raise TimeoutError("simulated analyzer timeout")

    names = [*(f"code_tool_{i}" for i in range(80)), *sorted(INTERNAL_READ_TOOLS)]
    text = "检查 room-web Java 日志中的异常"
    assert prioritize_required_tools(names, text)[:3] == LOGSEARCH_SEQUENCE
    with patch.object(request_analyzer, "_TOOL_CATALOG_LIMIT", 5):
        analysis = asyncio.run(analyze_request(
            text, candidate_tools=names, preliminary_intent="server_ops", llm=FailingLLM(),
        ))
    assert analysis.candidate_tools[:3] == LOGSEARCH_SEQUENCE
    assert "logs" not in analysis.unreachable_sources
    tools = [fake_tool(name) for name in names]
    for name in INTERNAL_READ_TOOLS:
        assert is_analysis_tool(fake_tool(name))
    assert not is_analysis_tool(fake_tool("sc_mcp__delete_index"))
    selected = select_tools_for_intent([], tools, "server_ops", max_tools=0, analysis_safe=True)
    assert INTERNAL_READ_TOOLS <= {t.name for t in selected}
    knowledge_tools = select_tools_for_intent([], tools, "knowledge_query", max_tools=0)
    assert {
        "sc_mcp__get_user_info", "sc_mcp__search_user_info",
        "sc_mcp__get_room_info", "sc_mcp__search_room_info",
    } <= {t.name for t in knowledge_tools}
    ordered = prioritize_tools_for_request(selected, candidate_tools=analysis.candidate_tools,
                                           required_sources=("code", "logs"))
    assert {t.name for t in bound_tools_for_execution(ordered, max_tools=5)} >= set(LOGSEARCH_SEQUENCE)


def test_model_cannot_drop_required_specialized_tool():
    class WrongLLM:
        async def ainvoke(self, _messages):
            return SimpleNamespace(content='{"intent":"code_query","complexity":"moderate",'
                                   '"candidate_tools":["code_read"],"required_sources":["code"]}')

    result = asyncio.run(analyze_request(
        "帮我分析用户 123 的 IM TCP 鉴权断连日志",
        candidate_tools=["code_read", *INTERNAL_READ_TOOLS],
        preliminary_intent="server_ops", llm=WrongLLM(),
    ))
    assert result.candidate_tools[0] == "sc_mcp__search_sc_im_tcp_log"


def test_real_adapter_preserves_remote_name_and_query_argument_type():
    try:
        from langchain_mcp_adapters.tools import convert_mcp_tool_to_langchain_tool
        from mcp.types import Tool, CallToolResult, TextContent
    except ImportError:
        raise SkipTest("MCP adapter is not installed in the lightweight test environment")

    class Session:
        calls = []

        async def call_tool(self, name, arguments, **_kwargs):
            self.calls.append((name, arguments))
            return CallToolResult(content=[TextContent(type="text", text="ok")])

    async def run():
        module = manager_module()
        session = Session()
        for server, name, arg, kind, value in (
            ("logsearch", "query_logs", "query", "object", {"size": 1}),
            ("sc-mcp", "dsl_search_es", "dslJson", "string", '{"size":1}'),
        ):
            remote = Tool(name=name, description="Query", inputSchema={
                "type": "object", "properties": {arg: {"type": kind}}, "required": [arg],
            })
            converted = convert_mcp_tool_to_langchain_tool(session, remote)

            class Client:
                async def get_tools(self, server_name):
                    return [converted]

            tools = await module.MCPToolManager()._load_server(Client(), server)
            assert tools[0].name == f"{INTERNAL_SERVERS[server][0]}__{name}"
            assert tools[0].args_schema == remote.inputSchema
            await tools[0].ainvoke({arg: value})
            assert session.calls[-1] == (name, {arg: value})

    asyncio.run(run())
