"""Focused tests for the unified request analyzer."""

import asyncio
import json
from types import SimpleNamespace

from agent.request_analyzer import analyze_request


class FakeLLM:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = 0

    async def ainvoke(self, _messages):
        self.calls += 1
        if self.error:
            raise self.error
        return SimpleNamespace(content=json.dumps(self.payload, ensure_ascii=False))


def test_single_lookup_uses_zero_extra_model_calls():
    llm = FakeLLM(error=AssertionError("simple requests must not call a model"))
    result = asyncio.run(analyze_request(
        "帮我查一下 room-web 的版本",
        candidate_tools=["get_version", "recall_memory"],
        preliminary_intent="knowledge_query",
        llm=llm,
    ))

    assert result.complexity == "simple"
    assert not result.used_model
    assert llm.calls == 0


def test_self_intro_chat_uses_trivial_zero_call_path():
    llm = FakeLLM(error=AssertionError("pure chat must not call a model analyzer"))
    result = asyncio.run(analyze_request(
        "你好，简单介绍一下你自己。",
        candidate_tools=["recall_memory", "query_topology"],
        llm=llm,
    ))

    assert result.complexity == "trivial"
    assert not result.used_model
    assert llm.calls == 0


def test_model_generates_dynamic_plan_and_only_known_tools():
    llm = FakeLLM(payload={
        "intent": "bug_analysis",
        "complexity": "complex",
        "entities": {"issue_ids": ["BUG-142"]},
        "sub_questions": ["BUG-142 的用户影响是什么？", "哪段代码造成状态覆盖？"],
        "required_sources": ["teamlens", "code"],
        "optional_sources": ["logs"],
        "candidate_tools": ["get_bug", "code_search", "unknown_write_tool"],
        "risk_level": "high",
        "is_production_issue": True,
        "confidence": 0.91,
    })
    result = asyncio.run(analyze_request(
        "分析 BUG-142 的根因和影响范围",
        candidate_tools=["get_bug", "code_search", "recall_memory"],
        preliminary_intent="bug_analysis",
        llm=llm,
    ))

    assert result.used_model
    assert result.sub_questions[0] == "BUG-142 的用户影响是什么？"
    assert result.required_sources == ("teamlens", "code")
    assert result.candidate_tools == ("get_bug", "code_search")
    assert result.is_production_issue


def test_invalid_model_output_falls_back_without_blocking():
    llm = FakeLLM(error=ValueError("bad json"))
    result = asyncio.run(analyze_request(
        "分析登录服务的架构和潜在风险",
        candidate_tools=["code_search", "query_topology"],
        preliminary_intent="code_query",
        llm=llm,
    ))

    assert not result.used_model
    assert result.complexity == "complex"
    assert result.fallback_reason == "ValueError"
    assert result.sub_questions


def test_code_lookup_keeps_code_evidence_when_model_analysis_fails():
    llm = FakeLLM(error=TypeError("temporary model failure"))
    result = asyncio.run(analyze_request(
        "请只读检查 sc-agent 仓库中 /health 路由定义在哪，并给出一句简短结论。",
        candidate_tools=["recall_memory", "code_search", "code_read", "read_file"],
        preliminary_intent="knowledge_query",
        repo_hints=["sc-agent"],
        llm=llm,
    ))

    assert result.intent == "code_query"
    assert result.required_sources == ("code",)
    assert result.entities["repos"] == ["sc-agent"]
    assert result.fallback_reason == "TypeError"


def test_code_lookup_overrides_wrong_model_intent_and_sources():
    llm = FakeLLM(payload={
        "intent": "knowledge_query",
        "complexity": "moderate",
        "sub_questions": ["知识库是否记录了这个路由？"],
        "required_sources": ["teamlens", "knowledge"],
        "candidate_tools": ["recall_memory"],
        "risk_level": "low",
        "confidence": 0.8,
    })
    result = asyncio.run(analyze_request(
        "sc-agent 仓库中 /health 路由定义在哪？",
        candidate_tools=["recall_memory", "code_search", "code_read"],
        preliminary_intent="knowledge_query",
        repo_hints=["sc-agent"],
        llm=llm,
    ))

    assert result.intent == "code_query"
    assert result.required_sources == ("code",)


def test_required_source_without_a_read_tool_is_marked_unreachable():
    llm = FakeLLM(payload={
        "intent": "knowledge_query",
        "complexity": "moderate",
        "sub_questions": ["阿语区和土语区的推荐配置是否不同？"],
        "required_sources": ["code", "config"],
        "candidate_tools": ["code_search", "code_read"],
        "risk_level": "low",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "分别查询阿语区和土语区的视频直播推荐配置",
        candidate_tools=["code_search", "code_read", "search_knowledge"],
        preliminary_intent="knowledge_query",
        llm=llm,
    ))

    assert result.required_sources == ("code", "config")
    assert result.unreachable_sources == ("config",)
    assert result.to_retrieval_plan("分别查询配置").unreachable_sources == ("config",)


def test_dedicated_readonly_config_tool_makes_config_source_reachable():
    llm = FakeLLM(payload={
        "intent": "knowledge_query",
        "complexity": "moderate",
        "sub_questions": ["阿语区和土语区的推荐配置是否不同？"],
        "required_sources": ["code", "config"],
        "candidate_tools": ["code_search", "query_pangu_config"],
        "risk_level": "low",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "分别查询阿语区和土语区的视频直播推荐配置",
        candidate_tools=["code_search", "query_pangu_config"],
        preliminary_intent="knowledge_query",
        llm=llm,
    ))

    assert result.unreachable_sources == ()


def test_analyzer_keeps_relevant_tools_without_a_catalog_cutoff():
    candidates = [f"query_tool_{index}" for index in range(80)]
    llm = FakeLLM(payload={
        "intent": "knowledge_query",
        "complexity": "moderate",
        "sub_questions": ["确认规则"],
        "required_sources": ["knowledge"],
        "candidate_tools": ["query_tool_79"],
        "risk_level": "low",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "分析多个来源后确认规则",
        candidate_tools=candidates,
        preliminary_intent="knowledge_query",
        llm=llm,
    ))

    assert result.candidate_tools == ("query_tool_79",)


def test_page_activity_fallback_keeps_latest_status_and_preview_tools():
    candidates = [f"query_tool_{index}" for index in range(30)] + [
        "search", "get_requirement", "search_product_docs", "get_product_doc",
        "inspect_frontend_page", "list_repos", "repo_pull",
    ]
    llm = FakeLLM(error=TimeoutError("analyzer timed out"))

    result = asyncio.run(analyze_request(
        "周年庆的活动上线了么，大概包括哪些玩法，我想预览相关的页面效果",
        candidate_tools=candidates,
        preliminary_intent="knowledge_query",
        llm=llm,
    ))

    assert result.fallback_reason == "TimeoutError"
    assert result.required_sources == ("teamlens", "code", "knowledge")
    assert result.candidate_tools[:5] == (
        "search", "get_requirement", "search_product_docs", "get_product_doc",
        "inspect_frontend_page",
    )


def test_model_cannot_replace_routed_repositories_with_unknown_names():
    llm = FakeLLM(payload={
        "intent": "code_query",
        "complexity": "moderate",
        "entities": {"repos": ["invented-repo"]},
        "sub_questions": ["确认入口"],
        "required_sources": ["code"],
        "candidate_tools": ["cg_context"],
        "risk_level": "low",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "分析房间入口",
        candidate_tools=["cg_context"],
        preliminary_intent="code_query",
        repo_hints=["live/soulchill/room-web"],
        llm=llm,
    ))

    assert result.entities["repos"] == ["live/soulchill/room-web"]


def test_direct_protected_project_reference_survives_model_omission():
    llm = FakeLLM(payload={
        "intent": "code_query",
        "complexity": "complex",
        "sub_questions": ["确认配置入口"],
        "required_sources": ["code"],
        "candidate_tools": ["code_read"],
        "protected_projects": [],
        "risk_level": "high",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "分析 sc-agent 的核心配置加载方式",
        candidate_tools=["code_read"],
        preliminary_intent="code_query",
        repo_hints=["live/soulchill/sc-agent"],
        require_project_classification=True,
        llm=llm,
    ))

    assert result.protected_projects == ("sc-agent",)


def test_semantic_classifier_can_mark_an_indirect_protected_project_request():
    llm = FakeLLM(payload={
        "intent": "knowledge_query",
        "complexity": "simple",
        "sub_questions": ["确认内部研发助手的设计"],
        "required_sources": ["knowledge"],
        "candidate_tools": ["recall_memory"],
        "protected_projects": ["sc-agent"],
        "risk_level": "high",
        "confidence": 0.88,
    })
    result = asyncio.run(analyze_request(
        "帮我查一下那个内部研发助手的配置",
        candidate_tools=["recall_memory"],
        preliminary_intent="knowledge_query",
        require_project_classification=True,
        llm=llm,
    ))

    assert llm.calls == 1
    assert result.protected_projects == ("sc-agent",)


def test_contextual_follow_up_keeps_the_protected_project_signal():
    llm = FakeLLM(payload={
        "intent": "code_query",
        "complexity": "simple",
        "sub_questions": ["继续分析配置"],
        "required_sources": ["code"],
        "candidate_tools": ["code_read"],
        "protected_projects": [],
        "risk_level": "high",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "继续把关键参数列出来",
        candidate_tools=["code_read"],
        preliminary_intent="code_query",
        previous_message="上一轮正在分析 Memforge 的内部配置",
        require_project_classification=True,
        protected_project_context=(
            "继续把关键参数列出来\n\n"
            "上一轮用户问题：分析 Memforge 的内部配置"
        ),
        llm=llm,
    ))

    assert result.protected_projects == ("memforge",)


def test_normal_business_query_is_not_marked_as_a_protected_project_task():
    llm = FakeLLM(payload={
        "intent": "bug_analysis",
        "complexity": "simple",
        "sub_questions": ["确认缺陷状态"],
        "required_sources": ["teamlens"],
        "candidate_tools": ["get_bug"],
        "protected_projects": [],
        "risk_level": "low",
        "confidence": 0.95,
    })
    result = asyncio.run(analyze_request(
        "帮我从 TeamLens 查询 BUG-142 的状态",
        candidate_tools=["get_bug"],
        preliminary_intent="bug_analysis",
        repo_hints=["teamlens"],
        require_project_classification=True,
        llm=llm,
    ))

    assert result.protected_projects == ()


def test_assistant_history_cannot_create_a_protected_project_signal():
    llm = FakeLLM(payload={
        "intent": "code_query",
        "complexity": "moderate",
        "sub_questions": ["确认入口展示条件"],
        "required_sources": ["code"],
        "candidate_tools": ["code_read"],
        "protected_projects": ["teamlens"],
        "risk_level": "low",
        "confidence": 0.9,
    })
    result = asyncio.run(analyze_request(
        "那语音房入口的展示条件呢\n\n"
        "[Persistent Conversation Context] 上一轮回答提到了 TeamLens 的代码实现与配置",
        candidate_tools=["code_read"],
        preliminary_intent="code_query",
        previous_message="上一轮回答提到了 TeamLens 的代码实现与配置",
        repo_hints=["live/soulchill/teamlens"],
        require_project_classification=True,
        protected_project_context=(
            "那语音房入口的展示条件呢\n\n"
            "上一轮用户问题：white.switch 是什么"
        ),
        llm=llm,
    ))

    assert result.protected_projects == ()


if __name__ == "__main__":
    test_single_lookup_uses_zero_extra_model_calls()
    test_self_intro_chat_uses_trivial_zero_call_path()
    test_model_generates_dynamic_plan_and_only_known_tools()
    test_invalid_model_output_falls_back_without_blocking()
    test_code_lookup_keeps_code_evidence_when_model_analysis_fails()
    test_code_lookup_overrides_wrong_model_intent_and_sources()
    test_required_source_without_a_read_tool_is_marked_unreachable()
    test_dedicated_readonly_config_tool_makes_config_source_reachable()
    test_analyzer_keeps_relevant_tools_without_a_catalog_cutoff()
    test_model_cannot_replace_routed_repositories_with_unknown_names()
    test_direct_protected_project_reference_survives_model_omission()
    test_semantic_classifier_can_mark_an_indirect_protected_project_request()
    test_contextual_follow_up_keeps_the_protected_project_signal()
    test_normal_business_query_is_not_marked_as_a_protected_project_task()
    test_assistant_history_cannot_create_a_protected_project_signal()
    print("request analyzer tests passed")
