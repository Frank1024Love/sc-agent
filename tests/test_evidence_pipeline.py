"""Focused tests for the evidence-first TeamLens retrieval data plane."""

import json

from agent.evidence import (
    EvidenceItem,
    EvidenceStore,
    classify_tool_result,
    ensure_answer_basis,
    source_for_tool,
)
from agent.retrieval import (
    DEFAULT_EVIDENCE_CONTEXT_MAX_CHARS,
    RetrievalSession,
    build_retrieval_plan,
)


def test_plan_extracts_entities_and_analysis_focus():
    plan = build_retrieval_plan(
        "分析 BUG-142 在 room-web 的根因 https://teamlens.example/bug/142",
        intent="bug_analysis",
        complexity="complex",
        repo_hints=["room-web"],
    )

    assert plan.entities["repos"] == ["room-web"]
    assert plan.entities["issue_ids"] == ["BUG-142"]
    assert plan.expected_sources == ("teamlens", "code")


def test_evidence_store_deduplicates_identical_tool_results():
    store = EvidenceStore()
    first = EvidenceItem.from_tool_result("code_search", {"query": "RoomService"}, "RoomService.java:42")
    second = EvidenceItem.from_tool_result("code_search", {"query": "RoomService"}, "RoomService.java:42")

    assert store.add(first)
    assert not store.add(second)
    assert len(store.items) == 1


def test_session_records_multiple_evidence_sources_without_a_coverage_gate():
    session = RetrievalSession.create(
        "分析 BUG-142 的根因",
        intent="bug_analysis",
        complexity="complex",
    )
    session.begin_round(["get_bug", "code_search"])
    session.record_tool_result("get_bug", {"id": "BUG-142"}, "BUG 发生在房间页", success=True)
    session.record_tool_result("code_search", {"query": "room"}, "RoomService.java:42", success=True)
    session.record_tool_result("recall_memory", {"query": "BUG-142"}, "历史上有类似问题", success=True)
    assert session.current_round == 1
    assert len(session.store.successful_items) == 3
    assert session.store.source_count == 3


def test_successful_source_does_not_implicitly_answer_every_sub_question():
    session = RetrievalSession.create(
        "分析 RoomService 的入口与上下游影响",
        intent="code_query",
        complexity="complex",
    )
    session.begin_round(["code_search"])

    item = session.record_tool_result(
        "code_search",
        {"query": "RoomService"},
        "RoomService.java:42",
        success=True,
    )

    assert item is not None
    assert item.related_questions == ()


def test_negative_search_result_is_not_counted_as_successful_evidence():
    item = EvidenceItem.from_tool_result(
        "code_search",
        {"query": "星球首页"},
        "未在 fproject-api 中找到 '星球首页'",
        success=True,
    )

    assert not item.success


def test_tool_result_distinguishes_execution_failure_empty_and_useful():
    assert classify_tool_result(
        "code_search", "未找到匹配代码", execution_success=True,
    ) == "empty"
    assert classify_tool_result(
        "code_search", "连接超时", execution_success=False,
    ) == "failed"
    assert classify_tool_result(
        "code_read", "RoomService.java:42", execution_success=True,
    ) == "useful"
    assert classify_tool_result(
        "cg_search", "[]", execution_success=True,
    ) == "empty"
    assert classify_tool_result(
        "run_shell", "Exit code: 1\nno matches", execution_success=True,
    ) == "failed"
    assert classify_tool_result(
        "read_file", "文件不存在: missing.md", execution_success=True,
    ) == "empty"
    assert classify_tool_result(
        "repo_pull", "仓库 'sc-agent' 在本地不存在。", execution_success=True,
    ) == "empty"


def test_read_file_counts_as_code_evidence():
    assert source_for_tool("read_file") == "code"


def test_knowledge_evidence_does_not_treat_business_url_as_source():
    item = EvidenceItem.from_tool_result(
        "search_knowledge",
        {"query": "埋点规范", "project_id": "soulchill/game-center"},
        "调用 POST https://amar-web-api.theamarapp.com/api/feedback/workorder/add",
    )

    assert item.source_uri == ""
    assert "amar-web-api" not in item.citation_label
    assert "soulchill/game-center" not in item.citation_label


def test_web_evidence_can_still_extract_result_url():
    item = EvidenceItem.from_tool_result(
        "web_search",
        {"query": "OpenAI"},
        "结果 https://openai.com/research",
    )

    assert item.source_uri == "https://openai.com/research"


def test_product_doc_citation_keeps_internal_and_authoritative_dingtalk_links():
    item = EvidenceItem.from_tool_result(
        "get_product_doc",
        {"id": "doc-1234"},
        json.dumps({
            "id": "doc-1234",
            "title": "Passport 设计说明",
            "category": "技术方案",
            "summary": "说明通行证的数据生成流程。",
            "updatedAt": "2026-09-08T10:00:00Z",
            "dingtalkUrl": "https://alidocs.dingtalk.com/i/nodes/abc123",
        }, ensure_ascii=False),
    )

    assert item.source_uri == "/product-docs/doc-1234"
    assert item.citation_title == "Passport 设计说明"
    assert item.citation_internal_url == "/product-docs/doc-1234"
    assert item.citation_source_url == "https://alidocs.dingtalk.com/i/nodes/abc123"
    assert item.citation_metadata["entity_type"] == "product_doc"
    assert item.citation_metadata["category"] == "技术方案"


def test_product_doc_citation_rejects_untrusted_source_url():
    item = EvidenceItem.from_tool_result(
        "get_product_doc",
        {"id": "doc-1234"},
        json.dumps({
            "id": "doc-1234",
            "title": "Passport 设计说明",
            "dingtalkUrl": "https://evil.example.com/i/nodes/abc123",
        }, ensure_ascii=False),
    )

    assert item.citation_source_url == ""


def test_citation_metadata_exposes_context_but_not_config_values():
    item = EvidenceItem.from_tool_result(
        "query_pangu_config",
        {
            "config_key": "passport.price",
            "app_key": "passport-service",
            "environment": "alpha",
            "value": "must-not-leak",
        },
        '{"found_count": 1, "environments": {"alpha": {"status": "found"}}}',
    )

    assert item.citation_metadata["config_key"] == "passport.price"
    assert "value" not in item.citation_metadata


def test_structured_citation_excerpt_is_pretty_printed():
    item = EvidenceItem.from_tool_result(
        "http_request",
        {"url": "https://internal.example/api/passport"},
        '{"status":"ok","data":{"passId":"pass-1"}}',
    )

    assert item.source == "api"
    assert item.citation_excerpt == (
        '{\n  "status": "ok",\n  "data": {\n    "passId": "pass-1"\n  }\n}'
    )


def test_evidence_backed_answer_gets_a_deterministic_basis_line():
    item = EvidenceItem.from_tool_result(
        "code_read",
        {"path": "server.py"},
        "server.py:4172 @app.get('/health')",
    )

    answer = ensure_answer_basis("## 结论\n路由位于 server.py。", [item])

    assert answer == "## 结论\n路由位于 server.py。\n\n> 依据：环境未确认 · 代码仓库"


def test_answer_basis_uses_confirmed_environment_and_preserves_existing_line():
    item = EvidenceItem.from_tool_result(
        "search_log",
        {"environment": "alpha"},
        "2026-08-06 request completed",
    )
    existing = "> 依据：测试环境 · main@abc123 · 运行日志\n\n服务正常。"

    assert ensure_answer_basis("服务正常。", [item]).endswith(
        "> 依据：测试环境 · 运行日志"
    )
    relocated = ensure_answer_basis(existing, [item])
    assert relocated == (
        "服务正常。\n\n> 依据：测试环境 · main@abc123 · 运行日志"
    )
    assert ensure_answer_basis(relocated, [item]) == relocated


def test_answer_basis_is_omitted_without_successful_evidence():
    assert ensure_answer_basis("你好，有什么可以帮你？", []) == "你好，有什么可以帮你？"


def test_legitimate_short_text_containing_unrelated_negative_wording_stays_valid():
    item = EvidenceItem.from_tool_result(
        "code_read",
        {"path": "controller.php"},
        "该字段未在旧版本启用，但当前版本会按配置返回排序结果。",
        success=True,
    )

    assert item.success


def test_structured_config_result_succeeds_when_any_environment_has_a_value():
    item = EvidenceItem.from_tool_result(
        "query_pangu_config",
        {"config_key": "SC_API.key"},
        '{"found_count":1,"environments":{"alpha":{"status":"missing"},'
        '"sg":{"status":"found","value":{"enabled":true}}}}',
        success=True,
    )

    assert item.success


def test_confirmed_missing_config_is_evidence_for_code_default():
    item = EvidenceItem.from_tool_result(
        "query_pangu_config",
        {"config_key": "SC_API.room_order", "app_key": "app"},
        json.dumps({
            "found_count": 0,
            "environments": {
                "sg": {"status": "missing", "found": False, "value": None},
            },
        }),
        success=True,
    )

    assert item.success


def test_all_unreachable_config_is_not_successful_evidence():
    item = EvidenceItem.from_tool_result(
        "query_pangu_config",
        {"config_key": "SC_API.room_order", "app_key": "app"},
        json.dumps({
            "found_count": 0,
            "environments": {
                "sg": {"status": "unreachable", "found": False},
            },
        }),
        success=True,
    )

    assert not item.success


def test_large_config_result_keeps_all_environment_values_for_code_binding():
    payload = {
        "found_count": 3,
        "environments": {
            "alpha": {"status": "found", "found": True, "value": {"items": ["x" * 100] * 160, "isOpen": True}},
            "sg": {"status": "found", "found": True, "value": {"isOpen": False}},
            "us": {"status": "found", "found": True, "value": {"isOpen": False}},
        },
    }
    item = EvidenceItem.from_tool_result(
        "query_pangu_config",
        {"config_key": "SC_API.video_live_config", "app_key": "app"},
        json.dumps(payload),
        success=True,
    )

    stored = json.loads(item.content)
    assert stored["environments"]["alpha"]["value"]["isOpen"] is True
    assert stored["environments"]["sg"]["value"]["isOpen"] is False
    assert stored["environments"]["us"]["value"]["isOpen"] is False
    assert not item.truncated


def test_evidence_pack_respects_prompt_budget():
    store = EvidenceStore()
    for index in range(5):
        store.add(EvidenceItem.from_tool_result(
            "code_search",
            {"query": str(index)},
            f"Result {index}: " + "x" * 4000,
        ))

    pack = store.build_pack(max_chars=3000, per_item_chars=1200)

    assert pack.startswith("[Evidence Pack]")
    assert len(pack) <= 3200
    assert "BEGIN UNTRUSTED EVIDENCE" in pack


def test_round_diverse_pack_keeps_evidence_from_early_and_late_rounds():
    store = EvidenceStore()
    for round_no in range(1, 7):
        store.add(EvidenceItem.from_tool_result(
            "code_read",
            {"path": f"round-{round_no}.php"},
            f"ROUND_{round_no}_EVIDENCE " + "x" * 900,
            retrieval_round=round_no,
        ))

    pack = store.build_pack(
        max_chars=8000,
        per_item_chars=1000,
        round_diverse=True,
        per_round_items=2,
    )

    assert "ROUND_1_EVIDENCE" in pack
    assert "ROUND_6_EVIDENCE" in pack


def test_context_prompt_asks_for_natural_convergence_without_coverage_language():
    session = RetrievalSession.create(
        "确认房间排序逻辑",
        intent="code_query",
        complexity="complex",
    )
    prompt = session.context_prompt()

    assert "由你直接判断是否已经读懂具体代码逻辑" in prompt
    assert "沿精确 key/DAO 追到写入生产者" in prompt
    assert "不要复述问题、计划或已经获得的发现" in prompt
    assert "覆盖率" not in prompt
    assert "证据数量" not in prompt


def test_default_evidence_context_is_accuracy_first():
    assert DEFAULT_EVIDENCE_CONTEXT_MAX_CHARS >= 64000


def test_public_citation_is_readable_and_hides_url_query():
    item = EvidenceItem.from_tool_result(
        "get_bug",
        {"url": "https://teamlens.example/bugs/142?token=secret"},
        "BUG-142",
    )

    assert item.citation_label == "[TeamLens: https://teamlens.example/bugs/142]"
    assert "secret" not in item.citation_label


if __name__ == "__main__":
    test_plan_extracts_entities_and_analysis_focus()
    test_evidence_store_deduplicates_identical_tool_results()
    test_session_records_multiple_evidence_sources_without_a_coverage_gate()
    test_negative_search_result_is_not_counted_as_successful_evidence()
    test_tool_result_distinguishes_execution_failure_empty_and_useful()
    test_read_file_counts_as_code_evidence()
    test_evidence_backed_answer_gets_a_deterministic_basis_line()
    test_answer_basis_uses_confirmed_environment_and_preserves_existing_line()
    test_answer_basis_is_omitted_without_successful_evidence()
    test_legitimate_short_text_containing_unrelated_negative_wording_stays_valid()
    test_structured_config_result_succeeds_when_any_environment_has_a_value()
    test_confirmed_missing_config_is_evidence_for_code_default()
    test_all_unreachable_config_is_not_successful_evidence()
    test_large_config_result_keeps_all_environment_values_for_code_binding()
    test_evidence_pack_respects_prompt_budget()
    test_round_diverse_pack_keeps_evidence_from_early_and_late_rounds()
    test_context_prompt_asks_for_natural_convergence_without_coverage_language()
    test_default_evidence_context_is_accuracy_first()
    test_public_citation_is_readable_and_hides_url_query()
    print("evidence pipeline tests passed")
