"""Regression tests for bounded, relevance-aware conversation context."""

import sys
from types import ModuleType


class _Message:
    def __init__(self, content="", **kwargs):
        self.content = content
        for key, value in kwargs.items():
            setattr(self, key, value)


langchain_core = ModuleType("langchain_core")
langchain_messages = ModuleType("langchain_core.messages")
for _name in ("AIMessage", "HumanMessage", "ToolMessage", "SystemMessage", "BaseMessage"):
    setattr(langchain_messages, _name, _Message)
sys.modules.setdefault("langchain_core", langchain_core)
sys.modules.setdefault("langchain_core.messages", langchain_messages)

from agent.context_manager import (
    build_follow_up_context,
    build_previous_working_state_brief,
    estimate_token_count,
    select_relevant_history,
)


def test_history_keeps_recent_messages_and_relevant_older_evidence():
    history = [
        {"role": "user", "content": "BUG-142 room-web timeout"},
        {"role": "assistant", "content": "旧证据 RoomService.java:42"},
    ]
    history.extend(
        {"role": "assistant", "content": f"无关对话 {index}"}
        for index in range(20)
    )

    selected = select_relevant_history(
        history,
        "继续分析 BUG-142 的 RoomService",
        max_messages=8,
        max_chars=2000,
    )
    contents = [item["content"] for item in selected]

    assert len(selected) <= 8
    assert "BUG-142 room-web timeout" in contents
    assert contents[-1] == "无关对话 19"


def test_previous_working_state_is_restored_as_compact_brief():
    brief = build_previous_working_state_brief([
        {
            "type": "retrieval_trace",
            "working_state": {
                "goal": "分析 BUG-142",
                "entities": {"repos": ["room-web"]},
                "confirmed_facts": [
                    {"text": "异常从 14:03 开始", "evidence_ids": ["ev-1"]},
                ],
                "unknowns": ["是否有配置变更"],
            },
        }
    ])

    assert "分析 BUG-142" in brief
    assert "room-web" in brief
    assert "是否有配置变更" in brief


def test_follow_up_context_keeps_previous_question_answer_and_visual_summary():
    context = build_follow_up_context([
        {
            "role": "user",
            "content": "在 Me 页面中有哪些入口？",
            "vision_context": "[视觉模型解析结果] 包含 Task Center",
        },
        {
            "role": "assistant",
            "content": "截图中可以看到 Task Center 按钮。",
        },
    ])

    assert "上一轮用户问题" in context
    assert "在 Me 页面中有哪些入口" in context
    assert "上一轮回答" in context
    assert "Task Center 按钮" in context
    assert "上一轮视觉摘要" in context


def test_follow_up_context_is_bounded():
    context = build_follow_up_context([
        {"role": "user", "content": "问题" * 2000, "vision_context": "视觉" * 2000},
        {"role": "assistant", "content": "回答" * 2000},
    ], max_chars=1000)

    assert len(context) <= 1000


def test_token_estimator_prefers_model_counter():
    class FakeCounter:
        def get_num_tokens_from_messages(self, messages):
            return 321

    assert estimate_token_count([], llm=FakeCounter()) == 321


if __name__ == "__main__":
    test_history_keeps_recent_messages_and_relevant_older_evidence()
    test_previous_working_state_is_restored_as_compact_brief()
    test_follow_up_context_keeps_previous_question_answer_and_visual_summary()
    test_follow_up_context_is_bounded()
    test_token_estimator_prefers_model_counter()
    print("context selection tests passed")
