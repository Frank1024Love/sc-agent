"""Tests for the non-blocking, question-level final answer review."""

import asyncio

from agent.answer_quality import build_answer_repair_instruction, review_answer_quality
from agent.retrieval import RetrievalSession


class _Response:
    def __init__(self, content: str):
        self.content = content


class _FakeLLM:
    def __init__(self, content: str):
        self.content = content

    async def ainvoke(self, _messages):
        return _Response(self.content)


def _session() -> RetrievalSession:
    session = RetrievalSession.create(
        "分析 RoomService 的入口与上下游影响",
        intent="code_query",
        complexity="complex",
    )
    session.begin_round(["code_read"])
    session.record_tool_result(
        "code_read",
        {"path": "RoomService.java"},
        "RoomService.java:42 定义入口方法",
        success=True,
    )
    return session


def test_review_maps_each_question_and_discards_unknown_evidence_ids():
    session = _session()
    valid_id = session.store.successful_items[0].id
    questions = session.plan.sub_questions
    llm = _FakeLLM(f'''{{
      "complete": false,
      "questions": [
        {{"question": "{questions[0]}", "status": "answered", "evidence_ids": ["{valid_id}", "ev-fake"], "impact": "none", "reason": "已定位入口"}},
        {{"question": "{questions[1]}", "status": "unanswered", "evidence_ids": [], "impact": "adjusts", "affected_conclusions": ["上下游影响范围"], "reason": "缺少调用方证据"}}
      ]
    }}''')

    review = asyncio.run(review_answer_quality("入口位于 RoomService.java。", session, llm=llm))

    assert review.used_model
    assert not review.complete
    assert review.needs_rewrite
    assert review.questions[0].evidence_ids == (valid_id,)
    assert review.questions[1].status == "unanswered"
    assert review.questions[1].impact == "adjusts"
    assert review.questions[1].affected_conclusions == ("上下游影响范围",)


def test_review_failure_preserves_answer_instead_of_blocking_publication():
    review = asyncio.run(review_answer_quality(
        "当前已有的完整答案",
        _session(),
        llm=_FakeLLM("not-json"),
    ))

    assert not review.used_model
    assert not review.needs_rewrite
    assert review.fallback_reason


def test_repair_instruction_names_gaps_and_requires_impact_mapping():
    session = _session()
    questions = session.plan.sub_questions
    llm = _FakeLLM(f'''{{
      "complete": false,
      "questions": [
        {{"question": "{questions[0]}", "status": "answered", "evidence_ids": [], "impact": "none", "reason": "已回答"}},
        {{"question": "{questions[1]}", "status": "partial", "evidence_ids": [], "impact": "adjusts", "affected_conclusions": ["影响范围"], "reason": "只覆盖直接调用方"}}
      ]
    }}''')
    review = asyncio.run(review_answer_quality("答案", session, llm=llm))

    instruction = build_answer_repair_instruction(review)

    assert review.questions[0].status == "partial"
    assert questions[1] in instruction
    assert "影响范围" in instruction
    assert "调整、推翻还是不影响" in instruction
    assert "只输出修正后的完整答案" in instruction
