"""Focused tests for per-stage Fast/Strong model routing."""

import sys
from types import ModuleType


class _ChatOpenAI:
    pass


class _AIMessage:
    pass


langchain_openai = ModuleType("langchain_openai")
langchain_openai.ChatOpenAI = _ChatOpenAI
chat_models = ModuleType("langchain_openai.chat_models")
chat_base = ModuleType("langchain_openai.chat_models.base")
chat_base._convert_delta_to_message_chunk = lambda raw_delta, default_class: default_class()
chat_base._convert_dict_to_message = lambda raw_message: _AIMessage()
langchain_core = ModuleType("langchain_core")
langchain_messages = ModuleType("langchain_core.messages")
langchain_messages.AIMessage = _AIMessage
sys.modules.setdefault("langchain_openai", langchain_openai)
sys.modules.setdefault("langchain_openai.chat_models", chat_models)
sys.modules.setdefault("langchain_openai.chat_models.base", chat_base)
sys.modules.setdefault("langchain_core", langchain_core)
sys.modules.setdefault("langchain_core.messages", langchain_messages)

from agent.model_router import (
    FAST_MODEL,
    STRONG_MODEL,
    ModelStage,
    StageRouteInput,
    select_stage_model,
)


def test_intent_stays_on_fast_model():
    intent_model, _ = select_stage_model(StageRouteInput(stage=ModelStage.INTENT))

    assert intent_model == FAST_MODEL


def test_complex_synthesis_uses_strong_model():
    model, reason = select_stage_model(StageRouteInput(
        stage=ModelStage.SYNTHESIS,
        complexity="complex",
        source_count=2,
    ))

    assert model == STRONG_MODEL
    assert "复杂任务" in reason


def test_complex_retrieval_execution_uses_strong_model():
    model, reason = select_stage_model(StageRouteInput(
        stage=ModelStage.RETRIEVAL_EXECUTE,
        complexity="complex",
    ))

    assert model == STRONG_MODEL
    assert "复杂代码与配置分析" in reason


def test_simple_single_source_synthesis_stays_fast():
    model, _ = select_stage_model(StageRouteInput(
        stage=ModelStage.SYNTHESIS,
        complexity="simple",
        source_count=1,
    ))

    assert model == FAST_MODEL


def test_tool_backed_moderate_synthesis_uses_strong_model():
    model, reason = select_stage_model(StageRouteInput(
        stage=ModelStage.SYNTHESIS,
        complexity="moderate",
        source_count=1,
    ))

    assert model == STRONG_MODEL
    assert "优先准确性" in reason


def test_conflicting_evidence_always_escalates():
    model, reason = select_stage_model(StageRouteInput(
        stage=ModelStage.SYNTHESIS,
        complexity="moderate",
        evidence_conflicts=1,
    ))

    assert model == STRONG_MODEL
    assert "证据冲突" in reason


def test_grounding_review_defaults_to_fast_model():
    model, _ = select_stage_model(StageRouteInput(stage=ModelStage.GROUNDING_REVIEW))

    assert model == FAST_MODEL


def test_grounding_review_with_conflicts_uses_strong_model():
    model, _ = select_stage_model(StageRouteInput(
        stage=ModelStage.GROUNDING_REVIEW,
        evidence_conflicts=1,
    ))

    assert model == STRONG_MODEL


def test_missing_required_evidence_uses_strong_synthesis_model():
    model, reason = select_stage_model(StageRouteInput(
        stage=ModelStage.SYNTHESIS,
        complexity="moderate",
        missing_required_evidence=True,
    ))

    assert model == STRONG_MODEL
    assert "证据缺口" in reason


if __name__ == "__main__":
    test_intent_stays_on_fast_model()
    test_complex_synthesis_uses_strong_model()
    test_complex_retrieval_execution_uses_strong_model()
    test_simple_single_source_synthesis_stays_fast()
    test_tool_backed_moderate_synthesis_uses_strong_model()
    test_conflicting_evidence_always_escalates()
    test_grounding_review_defaults_to_fast_model()
    test_grounding_review_with_conflicts_uses_strong_model()
    test_missing_required_evidence_uses_strong_synthesis_model()
    print("stage model router tests passed")
