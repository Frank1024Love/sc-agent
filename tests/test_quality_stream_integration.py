"""Drive the actual streaming task through retrieval, synthesis and recovery.

Only models, external tools and persistence are replaced; runtime wiring,
evidence packing, settings, quality decisions and recovery remain real.
"""

import asyncio
import json
from types import SimpleNamespace

from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.tools import tool

import server
import agent.answer_quality as quality
import agent.model_router as router
import agent.process_events as events
import agent.request_analyzer as analyzer
import agent.tools as builtin
from agent.answer_quality import AnswerQualityReview, QuestionAssessment
from agent.request_analyzer import RequestAnalysis


def test_search_tool_args_recover_gateway_encoding_and_repeated_objects():
    double_encoded = json.dumps('{"query":"官方号码"}', ensure_ascii=False)
    repeated = (
        '{"query":"官方号码"}'
        '{"search":"官方号码"}'
        '{"query":"官方号码"}'
    )

    assert server._normalize_tool_args("search", double_encoded) == {
        "query": "官方号码",
    }
    assert server._normalize_tool_args("search", repeated) == {
        "query": "官方号码",
    }
    assert server._normalize_tool_args("search_knowledge", {
        "search": "官方号码",
    }) == {"query": "官方号码"}


def test_tool_args_fail_closed_on_conflicting_or_malformed_objects():
    conflicting = '{"query":"官方号码"}{"query":"客服号码"}'
    conflicting_alias = '{"query":"官方号码"}{"search":"客服号码"}'
    malformed = '{"query":"官方号码"} trailing'

    assert server._normalize_tool_args("search", conflicting) == {
        "_raw_args": conflicting,
    }
    assert server._normalize_tool_args("search", malformed) == {
        "_raw_args": malformed,
    }
    assert server._normalize_tool_args("search", conflicting_alias) == {
        "_raw_args": conflicting_alias,
    }
    assert server._normalize_tool_args("run_shell", json.dumps(
        '{"command":"echo unsafe"}',
    )) == {"_raw_args": json.dumps('{"command":"echo unsafe"}')}


def test_tool_arg_chunk_uses_complete_cumulative_snapshot():
    assert server._merge_tool_arg_chunk(
        "search", '{"que', '{"query":"官方号码"}',
    ) == '{"query":"官方号码"}'
    assert server._merge_tool_arg_chunk(
        "search", '{"query":"官方号码"}', '{"search":"官方号码"}',
    ) == '{"query":"官方号码"}{"search":"官方号码"}'
    assert server._merge_tool_arg_chunk(
        "run_shell", '{"command":"echo ', 'unsafe"}',
    ) == '{"command":"echo unsafe"}'


def test_tool_args_recover_last_valid_snapshot_for_readonly_tools():
    triple_keyword = '{"keyword":"login"}{"keyword":"user"}{"keyword":"auth"}'
    assert server._normalize_tool_args("list_repos", triple_keyword) == {
        "keyword": "auth",
    }

    three_repos = (
        '{"repo_name":"game-pulse","env":"online"}'
        '{"repo_name":"room-im-service","env":"online"}'
        '{"repo_name":"fproject-api","env":"online"}'
    )
    assert server._normalize_tool_args("repo_pull", three_repos) == {
        "repo_name": "fproject-api", "env": "online",
    }

    refinement_chain = (
        '{"query":"资产明细 增加 减少"}'
        '{"search":"资产明细"}'
        '{"repo_name":"fe-fproject/soulchill-beta-projects/svip-assets","keyword":"增加"}'
        '{"page":"index","repo_name":"fe-fproject/soulchill-beta-projects/svip-assets"}'
    )
    assert server._normalize_tool_args("inspect_frontend_page", refinement_chain) == {
        "page": "index",
        "repo_name": "fe-fproject/soulchill-beta-projects/svip-assets",
    }

    alias_pair = '{"query":"文字匹配 首页入口 ar 大区"}{"search":"文字匹配 首页 入口"}'
    assert server._normalize_tool_args("search_product_docs", alias_pair) == {
        "search": "文字匹配 首页 入口",
    }
    assert server._normalize_tool_args(
        "search_product_docs", '{"query":"文字匹配 首页入口"}',
    ) == {"search": "文字匹配 首页入口"}

    # walk-back keeps the last snapshot that satisfies required fields;
    # fields only present in earlier snapshots are stale refinements
    split_fields = '{"repo_name":"fproject-api"}{"env":"online"}'
    assert server._normalize_tool_args("repo_pull", split_fields) == {
        "repo_name": "fproject-api",
    }

    # an empty trailing snapshot must not shadow an earlier valid one
    trailing_empty = '{"keyword":"login"}{}'
    assert server._normalize_tool_args("list_repos", trailing_empty) == {
        "keyword": "login",
    }


def test_tool_args_snapshot_recovery_fails_closed():
    truncated = '{"keyword":"login"}{"keyword"'  # stream cut mid-object
    assert server._normalize_tool_args("list_repos", truncated) == {
        "_raw_args": truncated,
    }

    no_valid_candidate = '{"env":"online"}{"page":"index"}'
    assert server._normalize_tool_args("inspect_frontend_page", no_valid_candidate) == {
        "_raw_args": no_valid_candidate,
    }

    write_tool = '{"command":"echo a"}{"command":"echo b"}'
    assert server._normalize_tool_args("run_shell", write_tool) == {
        "_raw_args": write_tool,
    }

    # search tools keep their stricter contract: conflicting snapshots stay raw
    conflicting = '{"query":"官方号码"}{"query":"客服号码"}'
    assert server._normalize_tool_args("search", conflicting) == {
        "_raw_args": conflicting,
    }


def test_tool_arg_chunk_cumulative_snapshot_for_snapshot_tools():
    assert server._merge_tool_arg_chunk(
        "repo_pull", '{"repo_na', '{"repo_name":"game-pulse","env":"online"}',
    ) == '{"repo_name":"game-pulse","env":"online"}'
    # two complete conflicting snapshots concatenate; the final argument
    # normalization picks the last valid one
    assert server._merge_tool_arg_chunk(
        "repo_pull", '{"repo_name":"game-pulse"}', '{"repo_name":"room-im-service"}',
    ) == '{"repo_name":"game-pulse"}{"repo_name":"room-im-service"}'
    # a dangling incomplete fragment is dropped in favor of a complete snapshot
    assert server._merge_tool_arg_chunk(
        "repo_pull", '{"repo_name":"game-pulse"', '{"repo_name":"room-im-service"}',
    ) == '{"repo_name":"room-im-service"}'


def test_stream_keeps_middle_evidence_and_recovers_missing_fact(monkeypatch):
    calls, model_requests, persisted = [], [], []
    marker = "MIDDLE_BRANCH_BLOCKED_DENY"
    execute_round = 0

    @tool
    def code_read(file: str) -> str:
        """Read the requested fixture source file."""
        calls.append(file)
        if file == "producer.py":
            return "PRODUCER_CONFIRMED: blocked users never enter the ranking."
        return "header\n" + "x" * 3400 + "\n" + marker + "\n" + "y" * 3400

    class Model:
        def __init__(self, **kwargs):
            self.tools = kwargs.get("tools")
            self.model_name = kwargs.get("model_name") or router.FAST_MODEL
            self.extra_body = {"enable_thinking": kwargs.get("enable_thinking")}
            self.max_tokens = kwargs.get("max_tokens")
            model_requests.append(kwargs)

        async def astream(self, messages, **kwargs):
            nonlocal execute_round
            if self.tools:
                execute_round += 1
                if execute_round == 1:
                    yield AIMessageChunk(content="", tool_call_chunks=[{
                        "name": "code_read", "args": '{"file":"reader.py"}', "id": "read0", "index": 0,
                    }], additional_kwargs={
                        router.MOAI_THOUGHT_SIGNATURES_KEY: {"read0": "signature-read0"},
                    }, response_metadata={"finish_reason": "tool_calls"})
                else:
                    tool_request = next(
                        message for message in reversed(messages)
                        if isinstance(message, AIMessage) and message.tool_calls
                    )
                    assert tool_request.additional_kwargs[
                        router.MOAI_THOUGHT_SIGNATURES_KEY
                    ] == {"read0": "signature-read0"}
                    yield AIMessageChunk(content="已经确认读取路径，生产者规则尚需核对，下面根据证据解释。",
                                         response_metadata={"finish_reason": "stop"})
                return
            text = "\n".join(str(m.content) for m in messages)
            assert marker in text  # real final-generation packing must retain it
            answer = "排序路径有禁止用户判断 " + marker
            if "PRODUCER_CONFIRMED" in text:
                answer += "；PRODUCER_CONFIRMED：写入端会过滤禁止用户。"
            yield AIMessageChunk(content=answer, response_metadata={"finish_reason": "stop"})

        async def ainvoke(self, messages):
            assert self.tools
            if "producer.py" not in calls:
                return AIMessage(content="", tool_calls=[{
                    "name": "code_read", "args": {"file": "producer.py"}, "id": "read1", "type": "tool_call",
                }])
            return AIMessage(content="完成")

    async def analyze(*args, **kwargs):
        return RequestAnalysis(intent="code_query", complexity="moderate",
                               sub_questions=("生产者如何过滤用户？",), required_sources=("code",),
                               candidate_tools=("code_read",), confidence=0.9)

    async def review(answer, session, **kwargs):
        complete = "PRODUCER_CONFIRMED" in answer
        return AnswerQualityReview(complete, (QuestionAssessment(
            session.plan.sub_questions[0], "answered" if complete else "unanswered",
            reason="缺少生产者原文", gap_type="evidence",
        ),), needs_rewrite=not complete, used_model=True)

    async def no_prefetch(*args, **kwargs):
        return ""

    async def no_route(*args, **kwargs):
        return None

    allow = SimpleNamespace(action="allow", sanitized_message="", reason="", risk_flags=[])
    security = SimpleNamespace(
        check_input=lambda *a: allow, check_project_access=lambda *a, **kw: allow,
        check_tool_call=lambda *a: allow, filter_tool_result=lambda name, result, ctx: result,
        filter_output=lambda content, ctx: SimpleNamespace(content=content),
        get_audit_summary=lambda *a: {},
    )
    monkeypatch.setattr(server, "_get_security_engine", lambda: security)
    monkeypatch.setattr(server, "mcp_manager", SimpleNamespace(tools=[]))
    monkeypatch.setattr(server, "get_conversation", lambda *a: None)
    monkeypatch.setattr(server, "route_repositories", no_route)
    monkeypatch.setattr(server, "_pre_fetch_context", no_prefetch)
    for name in ("save_message", "save_run_status", "save_execution_event"):
        monkeypatch.setattr(server, name, lambda *a, **kw: persisted.append((a, kw)))
    monkeypatch.setattr(events, "save_execution_event", lambda *a, **kw: None)
    monkeypatch.setattr(events, "save_tool_artifact", lambda *a, **kw: {})
    monkeypatch.setattr(builtin, "ALL_TOOLS", [code_read])
    monkeypatch.setattr(router, "get_llm", lambda **kw: Model(**kw))
    monkeypatch.setattr(router, "get_fallback_llm", lambda **kw: None)
    monkeypatch.setattr(analyzer, "analyze_request", analyze)
    monkeypatch.setattr(quality, "review_answer_quality", review)
    monkeypatch.setenv("ENABLE_GROUNDING_REVIEW", "false")

    async def run():
        queue = asyncio.Queue()
        await server._execute_task("本次只针对测试环境，解释排序规则", "quality-test", "quality-run", queue,
                                   response_depth="deep")
        return [json.loads(item) for item in list(queue._queue) if item]

    output = asyncio.run(run())
    assert not [item for item in output if item["type"] == "error"]
    final = next(item for item in output if item["type"] == "final")
    assert marker in final["content"] and "PRODUCER_CONFIRMED" in final["content"]
    assert calls == ["reader.py", "producer.py"]
    assert any(item["type"] == "evidence_recovery" for item in output)
    assert any(item["type"] == "answer_quality_after_repair" and item["complete"] for item in output)
    assert any(request.get("enable_thinking") is True and request.get("max_tokens") == 16384
               for request in model_requests)
    context = [item for item in output if item["type"] == "conversation_context"][-1]
    assert "测试环境" in context["user_constraints"][0]
