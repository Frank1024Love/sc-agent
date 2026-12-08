"""Regression guards for the normal code-analysis answer flow."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SERVER_SOURCE = (ROOT / "server.py").read_text()


def test_interactive_flow_uses_non_blocking_answer_quality_review():
    assert '"retrieval_coverage"' in SERVER_SOURCE
    assert '"semantic": False' in SERVER_SOURCE
    assert '"answer_policy"' not in SERVER_SOURCE
    assert "_judge_semantic_coverage" not in SERVER_SOURCE
    assert "decide_answer_policy" not in SERVER_SOURCE
    assert "build_fail_closed_answer" not in SERVER_SOURCE
    assert "review_answer_quality(" in SERVER_SOURCE
    assert '"answer_quality"' in SERVER_SOURCE
    assert '"answer_quality_rewrite"' in SERVER_SOURCE
    assert not (ROOT / "agent" / "coverage_judge.py").exists()
    assert not (ROOT / "agent" / "answer_policy.py").exists()


def test_tool_backed_analysis_gets_a_concrete_synthesis():
    assert "has_tool_calls" in SERVER_SOURCE
    assert "TaskComplexity.MODERATE, TaskComplexity.COMPLEX" in SERVER_SOURCE
    assert "先给技术结论和关键原因" in SERVER_SOURCE
    assert "会改变问题答案的排序、过滤、分支和区域差异要说明" in SERVER_SOURCE


def test_response_depth_is_validated_and_injected_into_generation():
    prompts_source = (ROOT / "agent" / "prompts.py").read_text()

    assert "response_depth: Optional[str] = None" in SERVER_SOURCE
    assert 'if response_depth not in ("concise", "standard", "deep"):' in SERVER_SOURCE
    assert "get_depth_prompt(response_depth)" in SERVER_SOURCE
    assert "DEPTH_CONCISE" in prompts_source
    assert "DEPTH_STANDARD" in prompts_source
    assert "DEPTH_DEEP" in prompts_source
    assert "逐项回答所有必要子问题" in prompts_source
    assert "说明该未确认项会调整、推翻还是不影响哪些结论" in prompts_source


def test_exact_config_values_are_still_queried_and_substituted():
    assert "discover_config_followups(" in SERVER_SOURCE
    assert '"query_pangu_config"' in SERVER_SOURCE
    assert "必须使用上面的目标环境实际配置值代入代码" in SERVER_SOURCE
    assert "若配置服务确认未设置，则把代码 accessor 的默认值代入" in SERVER_SOURCE


def test_grounding_is_an_optimizer_not_a_publication_gate():
    assert "grounding_review = await review_grounding(" in SERVER_SOURCE
    assert "strict=" not in SERVER_SOURCE
    assert "fail_closed_answer=" not in SERVER_SOURCE


def test_tool_execution_hides_raw_reasoning_but_synthesis_requires_answer_content():
    assert 'os.getenv("STREAM_MODEL_REASONING", "false")' in SERVER_SOURCE
    assert '"analysis_summary"' in SERVER_SOURCE
    assert "if complexity == TaskComplexity.TRIVIAL:" in SERVER_SOURCE
    assert "enable_thinking=settings.thinking" in SERVER_SOURCE
    assert 'raise ValueError("Synthesis returned no answer content")' in SERVER_SOURCE
    assert '"已识别任务与验证重点"' in SERVER_SOURCE
    assert "证据检查完成" in SERVER_SOURCE


def test_execution_uses_normal_react_context_and_direct_answer_by_default():
    assert '"Preloaded Evidence"' in SERVER_SOURCE
    assert "BEGIN UNTRUSTED DATA" in SERVER_SOURCE
    assert "自动获取的真实配置值" in SERVER_SOURCE
    assert 'os.getenv("ENABLE_GROUNDING_REVIEW", "false")' in SERVER_SOURCE
    assert '"answer_quality_rewrite"' in SERVER_SOURCE


def test_missing_evidence_gets_one_recovery_and_affects_synthesis_routing():
    assert "_evidence_recovery_attempted = False" in SERVER_SOURCE
    assert "missing_reachable_sources" in SERVER_SOURCE
    assert "and not _evidence_recovery_attempted" in SERVER_SOURCE
    assert "quality_review.retrieval_questions" in SERVER_SOURCE
    assert "needs_summary = needs_summary or bool(" in SERVER_SOURCE
    assert "unresolved_configs or missing_sources or missing_questions" in SERVER_SOURCE


def test_protected_project_hits_use_overview_and_classifier_failures_use_limited_mode():
    assert "if project_verdict.sanitized_message:" in SERVER_SOURCE
    assert "limited_reply = project_verdict.sanitized_message" in SERVER_SOURCE
    assert "project_limited_mode = (" in SERVER_SOURCE
    assert "content=protected_project_limited_mode_prompt()" in SERVER_SOURCE


def test_observed_tool_argument_aliases_are_normalized():
    assert '"read_file": {"file_path": "path"}' in SERVER_SOURCE
    assert '"cg_callers": {"keyword": "symbol"}' in SERVER_SOURCE
    assert '"search_product_docs": {"query": "search"}' in SERVER_SOURCE


def test_synthesis_stream_failures_switch_directly_to_fallback():
    assert '"summarize_retry"' not in SERVER_SOURCE
    assert '"summarize_fallback"' in SERVER_SOURCE
    assert "_finish_reason_is_truncated(final_finish_info)" in SERVER_SOURCE
    assert "流式输出异常，正在切换备用模型重试" in SERVER_SOURCE
    assert "isinstance(sum_err, ModelQuotaExceededError)" in SERVER_SOURCE
    assert '"model_throttle"' in SERVER_SOURCE


def test_synthesis_uses_compact_prompt_and_always_has_nonempty_final_guard():
    prompts_source = (ROOT / "agent" / "prompts.py").read_text()

    assert "SYNTHESIS_SYSTEM_PROMPT" in prompts_source
    assert "SYNTHESIS_SYSTEM_PROMPT if index == 0" in SERVER_SOURCE
    assert "先给结论；需要说明证据基线时" in prompts_source
    assert "环境未确认" in prompts_source
    assert "纯闲聊或无需外部证据的回答不添加" in prompts_source
    assert "final_reply = ensure_answer_basis(" in SERVER_SOURCE
    assert "if not isinstance(final_reply, str) or not final_reply.strip():" in SERVER_SOURCE
    assert "if not final_reply and has_tool_calls:" not in SERVER_SOURCE


def test_system_prompt_routes_rich_results_by_question_semantics():
    prompts_source = (ROOT / "agent" / "prompts.py").read_text()

    assert "富结果与图形选择" in prompts_source
    assert "get_gantt" in prompts_source
    assert "bug_stats" in prompts_source
    assert "一次回答优先一个主视觉" in prompts_source
    assert "inspect_frontend_page" in prompts_source
    assert "不能把所有技术关系都叫“架构图”" in prompts_source
    assert "确定性阈值" in prompts_source
    assert "存在至少 2 个条件分支" in prompts_source
    assert "存在至少 3 个角色、阶段或交接点" in prompts_source
    assert "规则达到 3 条时优先用表格" in prompts_source
    assert "下列情况禁止调用 `render_diagram`" in prompts_source
    assert "页面类问题的最终正文必须与页面预览配合" in prompts_source
    assert "仓库、测试地址、FEP bid 和 source_path" in prompts_source
    assert "最终整理阶段没有工具权限" in prompts_source
    assert "recover_mermaid_diagram(final_reply)" in SERVER_SOURCE
    assert '_publish_rich_blocks("render_diagram"' in SERVER_SOURCE


def test_execution_uses_bounded_catalog_with_one_accuracy_expansion():
    assert "available_tools = prioritize_tools_for_request(" in SERVER_SOURCE
    assert "routed_tools = bound_tools_for_execution(" in SERVER_SOURCE
    assert 'os.getenv("AGENT_TOOL_EXPANSION_STEP", "12")' in SERVER_SOURCE
    assert "_tool_catalog_expanded" in SERVER_SOURCE
    assert "tools_map = {t.name: t for t in available_tools}" in SERVER_SOURCE


def test_latest_teamlens_status_and_page_preview_are_deterministic_guards():
    prompts_source = (ROOT / "agent" / "prompts.py").read_text()

    assert 'tasks["teamlens_search"]' in SERVER_SOURCE
    assert 'requirement_tool.ainvoke(payload)' in SERVER_SOURCE
    assert "_page_preview_recovery_attempted" in SERVER_SOURCE
    assert "not frontend_page_preview_published" in SERVER_SOURCE
    assert "page_repo_matches_current_target(" in SERVER_SOURCE
    assert "父需求的 `status` 和状态时间线是交付状态的权威事实" in prompts_source
    assert "不得用旧年度仓库、旧文档或旧页面替代最新记录" in prompts_source


def test_output_discipline_scales_with_question_complexity_and_style():
    prompts_source = (ROOT / "agent" / "prompts.py").read_text()

    # Synthesis-time prompt must carry the length/structure budget itself:
    # the execution handbook (with its 800/8000-char rule) is replaced at
    # synthesis, so these rules have to live in SYNTHESIS_SYSTEM_PROMPT.
    assert "篇幅与问题复杂度成正比" in prompts_source
    assert "不使用标题和表格" in prompts_source
    assert "不写用户没有问的背景知识和概念科普" in prompts_source
    assert "技术名词保留原始名称" in prompts_source
    assert "不得换用同义词、翻译名或别名指代" in prompts_source
    # Style prompts: conclusion first, no synonym rotation, no basic-concept
    # popularization for engineers.
    assert "第一行直接回答业务问题" in prompts_source
    assert "全篇只用这一种叫法" in prompts_source
    assert "不解释基础概念" in prompts_source or "不解释入门知识" in prompts_source
    # Business viewers must not be asked for a "technical answer" in the
    # final synthesis instruction; brevity must follow classified complexity.
    assert 'if response_style == "business":' in SERVER_SOURCE
    assert "本轮是简单问题：第一句给结论" in SERVER_SOURCE
    assert "篇幅与分支和证据量成正比" in SERVER_SOURCE


if __name__ == "__main__":
    test_interactive_flow_uses_non_blocking_answer_quality_review()
    test_tool_backed_analysis_gets_a_concrete_synthesis()
    test_response_depth_is_validated_and_injected_into_generation()
    test_exact_config_values_are_still_queried_and_substituted()
    test_grounding_is_an_optimizer_not_a_publication_gate()
    test_tool_execution_hides_raw_reasoning_but_synthesis_requires_answer_content()
    test_execution_uses_normal_react_context_and_direct_answer_by_default()
    test_missing_evidence_gets_one_recovery_and_affects_synthesis_routing()
    test_protected_project_hits_use_overview_and_classifier_failures_use_limited_mode()
    test_observed_tool_argument_aliases_are_normalized()
    test_synthesis_stream_failures_switch_directly_to_fallback()
    test_synthesis_uses_compact_prompt_and_always_has_nonempty_final_guard()
    test_system_prompt_routes_rich_results_by_question_semantics()
    test_execution_uses_bounded_catalog_with_one_accuracy_expansion()
    test_output_discipline_scales_with_question_complexity_and_style()
    print("normal answer flow tests passed")
