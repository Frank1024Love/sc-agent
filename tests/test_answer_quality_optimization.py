"""Behaviour regressions for evidence, session continuity and bounded recovery."""

import asyncio
import json
from types import SimpleNamespace

import pytest
from langchain_core.messages import AIMessage
from langchain_core.tools import tool

from agent.answer_quality import AnswerQualityReview, QuestionAssessment, _normalize_review
from agent.evidence import EvidenceStore
from agent.evidence_recovery import recover_answer_evidence
from agent.execution_budget import ExecutionBudget
from agent.prompts import get_execution_prompt, EXECUTION_REFERENCE
from agent.response_settings import response_settings, runtime_model_info
from agent.retrieval import RetrievalSession
from agent.session_context import build_session_context, session_context_prompt
from agent.tool_router import search_tool_catalog, is_read_only_tool


def session():
    return RetrievalSession.create("解释禁止访问的分支", intent="code_query", complexity="complex")


@pytest.mark.parametrize("padding", [3400, 16000])
def test_middle_branch_survives_storage_and_synthesis(padding):
    run = session()
    marker = "if blocked_user: return DENY # 禁止访问"
    raw = "header\n" + "x" * padding + "\n" + marker + "\n" + "y" * padding
    item = run.record_tool_result("code_read", {"file": "rules.py"}, raw)
    assert item is not None
    pack = run.context_prompt(max_evidence_chars=56000)
    assert marker in pack
    assert "y" * padding in pack  # sufficient room preserves the whole result
    assert run.store.read(item.id, raw.index(marker), len(marker))["content"] == marker


def test_tight_pack_preserves_query_match_and_explicit_reread():
    run = session()
    raw = "uninformative\n" * 2000 + "CRITICAL blocked_user DENY\n" + "uninformative\n" * 2000
    item = run.record_tool_result("code_read", {"file": "rules.py"}, raw)
    pack = run.store.build_pack(max_chars=3000, query="CRITICAL blocked_user DENY")
    assert len(pack) <= 3000
    assert "CRITICAL blocked_user DENY" in pack
    offset = raw.index("CRITICAL")
    run.store.read(item.id, offset, 100)
    assert "CRITICAL blocked_user DENY" in run.store.build_pack(max_chars=3000, query="unrelated")
    assert not EvidenceStore().read(item.id)["ok"]  # no cross-run access


def test_paging_is_bounded_and_signals_end():
    run = session()
    item = run.record_tool_result("code_read", {}, "a" * 50000)
    page = run.store.read(item.id, -1, 999999)
    assert len(page["content"]) == 24000
    assert page["next_offset"] == 24000
    assert run.store.read(item.id, 49999, 10)["next_offset"] is None


def test_constraints_survive_long_answers_and_later_correction():
    history = {"messages": [{"role": "user", "content": "本次只针对测试环境，禁止使用线上配置。"}]}
    for i in range(9):
        history["messages"].extend([
            {"role": "user", "content": f"第{i}项呢"},
            {"role": "assistant", "content": "详细说明" * 2100},
        ])
    state = build_session_context(history, "继续解释")
    assert "只针对测试环境" in session_context_prompt(state)
    restored = build_session_context({
        "execution_events": [json.loads(json.dumps({"type": "conversation_context", **state}))],
    }, "更正：本次改为线上环境。")
    assert restored["user_constraints"][-1] == "更正：本次改为线上环境。"
    assert "最新用户要求为准" in session_context_prompt(restored)
    assert "详细说明" not in session_context_prompt(restored)


def test_same_model_has_distinct_depth_settings(monkeypatch):
    monkeypatch.delenv("SYNTHESIS_EVIDENCE_MAX_CHARS", raising=False)
    monkeypatch.delenv("SYNTHESIS_EVIDENCE_MAX_CHARS_DEEP", raising=False)
    normal = response_settings("standard", "moderate")
    deep = response_settings("deep", "moderate")
    assert not normal.thinking and deep.thinking
    assert deep.evidence_chars > normal.evidence_chars
    assert deep.recovery_rounds > normal.recovery_rounds
    client = SimpleNamespace(model_name="actual", extra_body={"enable_thinking": True}, max_tokens=16000)
    info = runtime_model_info(SimpleNamespace(bound=client), "requested")
    assert info["model_id"] == "actual" and info["model_changed"]


def test_prompt_keeps_scope_and_tool_access_without_unrelated_page_catalog():
    prompt = get_execution_prompt("code_query", "解释排序规则", ("code", "config"))
    assert len(prompt) < len(EXECUTION_REFERENCE) // 2
    assert "query_pangu_config" in prompt and "read_evidence" in prompt
    assert "discover_tools" in prompt and "权限" in prompt
    assert "anniversary2025" not in prompt
    assert "inspect_frontend_page" in get_execution_prompt("knowledge_query", "预览页面", ("teamlens",))


def test_quality_review_distinguishes_evidence_and_expression_gaps():
    run = session()
    raw = {"questions": [
        {"question": run.plan.sub_questions[0], "status": "partial", "gap_type": "expression"},
        {"question": run.plan.sub_questions[1], "status": "unanswered", "gap_type": "evidence"},
    ]}
    review = _normalize_review(raw, run)
    assert len(review.retrieval_questions) == 1
    assert review.retrieval_questions[0].question == run.plan.sub_questions[1]


class RecoveryModel:
    def __init__(self, name="code_read"):
        self.calls = 0
        self.name = name

    async def ainvoke(self, messages):
        self.calls += 1
        if self.calls > 1:
            return AIMessage(content="证据已补齐")
        return AIMessage(content="", tool_calls=[{
            "name": self.name, "args": {"file": "producer.py"}, "id": "read1", "type": "tool_call",
        }])


def test_evidence_gap_reenters_tools_and_records_facts():
    run = session()
    called = []

    async def execute(name, args):
        called.append((name, args))
        return "blocked_user always returns DENY", True

    review = AnswerQualityReview(False, (
        QuestionAssessment("producer rule", "unanswered", reason="缺少生产者原文", gap_type="evidence"),
    ), needs_rewrite=True)
    added = asyncio.run(recover_answer_evidence(
        review, run, llm=RecoveryModel(), execute=execute, allowed_tools={"code_read"},
        budget=ExecutionBudget("complex"), max_rounds=2, cancelled=lambda: False,
    ))
    assert added == 1 and len(called) == 1
    assert "blocked_user always returns DENY" in run.context_prompt()
    assert "blocked_user" in run.state.confirmed_facts[0].text


@pytest.mark.parametrize("cancelled,name", [(True, "code_read"), (False, "delete_file")])
def test_recovery_never_executes_after_cancel_or_outside_allowlist(cancelled, name):
    called = []

    async def execute(*args):
        called.append(args)
        return "should not execute", True

    review = AnswerQualityReview(False, (QuestionAssessment("q", "unanswered", gap_type="evidence"),))
    asyncio.run(recover_answer_evidence(
        review, session(), llm=RecoveryModel(name), execute=execute, allowed_tools={"code_read"},
        budget=ExecutionBudget("complex"), max_rounds=2, cancelled=lambda: cancelled,
    ))
    assert not called


def test_expression_gap_does_not_request_tools():
    model = RecoveryModel()
    review = AnswerQualityReview(False, (QuestionAssessment("q", "partial", gap_type="expression"),))
    assert asyncio.run(recover_answer_evidence(
        review, session(), llm=model, execute=None, allowed_tools={"code_read"},
        budget=ExecutionBudget("complex"), max_rounds=2, cancelled=lambda: False,
    )) == 0
    assert model.calls == 0


def test_discovery_finds_long_tail_tools_within_authorized_catalog():
    @tool
    def lookup_producer(query: str) -> str:
        """查找 producer 写入端排序规则。"""
        return query

    matches = search_tool_catalog([lookup_producer], "producer 写入端")
    assert matches == [lookup_producer]
    assert is_read_only_tool(matches[0])
    assert not search_tool_catalog([lookup_producer], "nonexistent_operation")


def test_recovery_resolves_config_referenced_in_new_code():
    run = session()
    called = []

    async def execute(name, args):
        called.append(name)
        if name == "code_read":
            return "appKey=momo.fixture\n" + "padding " * 2000 + "\nSC_API.rank_switch\n" + "padding " * 2000, True
        assert args["config_key"] == "SC_API.rank_switch"
        return json.dumps({"environments": {"sg": {"status": "found", "value": 1}}}), True

    review = AnswerQualityReview(False, (QuestionAssessment("排序是否开启", "unanswered", gap_type="evidence"),))
    asyncio.run(recover_answer_evidence(
        review, run, llm=RecoveryModel(), execute=execute,
        allowed_tools={"code_read", "query_pangu_config"}, budget=ExecutionBudget("complex"),
        max_rounds=2, cancelled=lambda: False,
    ))
    assert called == ["code_read", "query_pangu_config"]
    from agent.config_followup import unresolved_config_dependencies, render_config_value_bindings
    assert not unresolved_config_dependencies(run)
    assert "实际配置值=1" in render_config_value_bindings(run)


def test_compaction_preserves_explicit_constraints_verbatim():
    from langchain_core.messages import SystemMessage, HumanMessage
    from agent.context_manager import auto_compact

    constraint = SystemMessage(content="[Persistent Conversation Context]\n只针对测试环境，禁止使用线上配置。")
    messages = [SystemMessage(content="policy"), constraint]
    for i in range(4):
        messages.extend([HumanMessage(content=f"旧问题{i}"), AIMessage(content="长回答" * 500)])
    messages.append(HumanMessage(content="继续"))

    class Summarizer:
        async def ainvoke(self, messages):
            return SimpleNamespace(content="已阅读过相关代码，需要继续核对目标环境和关键分支。" * 5)

    compacted = asyncio.run(auto_compact(messages, Summarizer()))
    assert len(compacted) < len(messages)
    assert any(m.content == constraint.content for m in compacted)
    assert compacted[-1].content == "继续"


def test_fixed_evidence_evaluator_preserves_fixture_branches():
    from scripts.evaluate_answer_quality import DEFAULT_CASES, build_case

    cases = json.loads(DEFAULT_CASES.read_text())
    for case in cases:
        messages, _ = build_case(case, "standard")
        for source in case["evidence"]:
            assert source["content"] in messages[-1]["content"]


def test_feedback_export_reads_original_question_without_user_identity(tmp_path):
    import sqlite3
    from scripts.evaluate_answer_quality import export_feedback_questions

    db = tmp_path / "history.db"
    with sqlite3.connect(db) as connection:
        connection.execute("CREATE TABLE messages (id INTEGER, thread_id TEXT, run_id TEXT, role TEXT, content TEXT)")
        connection.execute("CREATE TABLE turn_feedback (thread_id TEXT, run_id TEXT, reasons_json TEXT, comment TEXT, verdict TEXT, updated_at REAL)")
        connection.execute("INSERT INTO messages VALUES (1, 't', 'r', 'user', '排序规则是什么')")
        connection.execute("INSERT INTO turn_feedback VALUES ('t', 'r', '[]', '遗漏了过滤条件', 'down', 1)")
    before = db.read_bytes()
    rows = export_feedback_questions(db, 10)
    assert rows[0]["question"] == "排序规则是什么"
    assert "user_id" not in rows[0] and "user_name" not in rows[0]
    assert db.read_bytes() == before
