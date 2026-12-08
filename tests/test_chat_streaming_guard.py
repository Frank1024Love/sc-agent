"""Regression tests for answer-token streaming around tool calls."""

from __future__ import annotations

import ast
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[1] / "server.py"
ROOT = SOURCE.parent


def load_answer_chunk_events():
    tree = ast.parse(SOURCE.read_text())
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_answer_chunk_events"
    ]
    namespace = {}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["_answer_chunk_events"]


def load_needs_final_synthesis():
    tree = ast.parse(SOURCE.read_text())
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_needs_final_synthesis"
    ]
    namespace = {}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["_needs_final_synthesis"]


def load_finish_reason_is_truncated():
    tree = ast.parse(SOURCE.read_text())
    selected = [
        node
        for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name == "_finish_reason_is_truncated"
    ]
    namespace = {}
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace["_finish_reason_is_truncated"]


def test_answer_chunks_stream_immediately_until_a_tool_call_starts():
    events_for = load_answer_chunk_events()

    first, visible = events_for("第一段", tool_call_started=False, candidate_visible=False)
    second, visible = events_for("第二段", tool_call_started=False, candidate_visible=visible)

    assert first == [{"type": "token", "content": "第一段"}]
    assert second == [{"type": "token", "content": "第二段"}]
    assert visible


def test_tool_call_clears_the_candidate_answer_only_once():
    events_for = load_answer_chunk_events()

    reset, visible = events_for("", tool_call_started=True, candidate_visible=True)
    repeated, visible = events_for("过渡内容", tool_call_started=True, candidate_visible=visible)

    assert reset == [{"type": "token_reset"}]
    assert repeated == []
    assert not visible


def test_synthesis_retries_empty_content_without_exposing_tool_outputs():
    source = SOURCE.read_text()

    assert 'enable_thinking=settings.thinking' in source
    assert 'if not final_reply.strip()' in source
    assert 'raise ValueError("Synthesis returned no answer content")' in source
    assert 'raise ValueError("Fallback synthesis returned no answer content")' in source
    assert '_finish_reason_is_truncated(final_finish_info)' in source
    assert "正在使用同一模型无损重试" not in source
    assert "以下是工具执行结果摘要" not in source
    assert "不会展示未经整理的内部工具输出" in source


def test_empty_synthesis_reports_discarded_reasoning():
    source = SOURCE.read_text()

    assert 'reasoning_chars += len(chunk.additional_kwargs.get("reasoning_content") or "")' in source
    assert 'fb_reasoning_chars += len(chunk.additional_kwargs.get("reasoning_content") or "")' in source
    assert "reasoning chars discarded" in source
    assert '"summarize_failed"' in source
    assert '"summarize_fallback_failed"' in source


def test_fallback_synthesis_streams_instead_of_blocking_invoke():
    source = SOURCE.read_text()

    assert "_fb_llm.ainvoke(final_generation_messages)" not in source
    assert "Summarize fallback also failed: %s: %s" in source
    assert source.count("_astream_with_idle_timeout(") >= 4


def test_output_token_finish_reasons_are_treated_as_truncated():
    is_truncated = load_finish_reason_is_truncated()

    assert is_truncated({"finish_reason": "max_token"})
    assert is_truncated({"finish_reason": "length"})
    assert not is_truncated({"finish_reason": "stop"})


def test_repetitive_tool_process_is_not_accepted_as_the_final_answer():
    needs_synthesis = load_needs_final_synthesis()
    repetitive = (
        "我先拉取目标仓库并定位核心代码。\n"
        "我先并行确认仓库状态并搜索下发逻辑。\n"
        "我先查看实现类并搜索服务端历史配置。"
    )
    completed = "## 结论\n已定位登录接口及限制条件。\n" + ("具体证据。" * 30)

    assert needs_synthesis(repetitive, has_tool_calls=True)
    assert not needs_synthesis(completed, has_tool_calls=True)


def test_short_completion_meta_text_is_not_accepted_as_the_final_answer():
    needs_synthesis = load_needs_final_synthesis()
    meta_only = (
        "已基于充分代码证据 + 盘古真值完成整理，无需更多工具调用。"
        "以上为最终答案。"
    )

    assert needs_synthesis(meta_only, has_tool_calls=True)


def test_short_exact_answer_is_accepted_as_the_final_answer():
    needs_synthesis = load_needs_final_synthesis()

    assert not needs_synthesis("DEPLOY_CHAT_OK", has_tool_calls=True)
    assert not needs_synthesis("2", has_tool_calls=False)
    assert needs_synthesis("我先检查一下", has_tool_calls=True)


def test_synthesized_process_narration_is_rejected_before_publication():
    source = SOURCE.read_text()

    assert 'raise ValueError("Synthesis returned process narration instead of final answer")' in source
    assert 'raise ValueError("Fallback synthesis returned process narration instead of final answer")' in source
    assert "if final_reply:\n                    _emit(queue, json.dumps({'type': 'token_reset'" in source


def test_pro_model_is_configured_as_non_thinking_fallback():
    router_source = (ROOT / "agent" / "model_router.py").read_text()
    fallback_source = router_source.split("def get_fallback_llm", 1)[1].split(
        "def detect_complexity", 1
    )[0]
    ecosystem_source = (ROOT / "ecosystem.config.cjs").read_text()

    assert 'LLM_MODEL_FALLBACK: "alibaba_alt_1/deepseek-v4-flash-0731"' in ecosystem_source
    assert 'extra_body={"enable_thinking": False}' in fallback_source


if __name__ == "__main__":
    test_answer_chunks_stream_immediately_until_a_tool_call_starts()
    test_tool_call_clears_the_candidate_answer_only_once()
    test_synthesis_retries_empty_content_without_exposing_tool_outputs()
    test_empty_synthesis_reports_discarded_reasoning()
    test_fallback_synthesis_streams_instead_of_blocking_invoke()
    test_repetitive_tool_process_is_not_accepted_as_the_final_answer()
    test_short_completion_meta_text_is_not_accepted_as_the_final_answer()
    test_synthesized_process_narration_is_rejected_before_publication()
    test_pro_model_is_configured_as_non_thinking_fallback()
    print("chat streaming guard tests passed")
