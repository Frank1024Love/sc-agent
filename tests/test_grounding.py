"""Focused tests for final grounding and readable citations."""

import asyncio
import json
from types import SimpleNamespace

from agent.grounding import review_grounding
from agent.retrieval import RetrievalSession


class FakeLLM:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.messages = None

    async def ainvoke(self, messages):
        self.messages = messages
        if self.error:
            raise self.error
        return SimpleNamespace(content=json.dumps(self.payload, ensure_ascii=False))


def _session():
    session = RetrievalSession.create(
        "分析 BUG-142",
        intent="bug_analysis",
        complexity="complex",
    )
    session.begin_round(["get_bug"])
    item = session.record_tool_result(
        "get_bug",
        {"bug_id": "BUG-142"},
        "BUG-142 影响房间页",
        success=True,
    )
    return session, item


def test_grounding_replaces_internal_id_with_readable_citation():
    session, item = _session()
    llm = FakeLLM(payload={
        "revised_answer": f"房间页受影响 [{item.id}]。",
        "unsupported_claims": [],
    })
    result = asyncio.run(review_grounding(
        f"房间页受影响 [{item.id}]。",
        session,
        llm=llm,
    ))

    assert "ev-" not in result.answer
    assert "[TeamLens: BUG-142]" in result.answer
    assert result.used_model


def test_grounding_failure_preserves_the_concrete_answer_and_citations():
    session, item = _session()
    result = asyncio.run(review_grounding(
        f"代码逻辑表明房间页受影响 [{item.id}]",
        session,
        llm=FakeLLM(error=TimeoutError()),
    ))

    assert "代码逻辑表明房间页受影响" in result.answer
    assert "ev-" not in result.answer
    assert result.fallback_reason == "TimeoutError"


def test_grounding_prompt_accepts_deterministic_code_derivations():
    session, item = _session()
    llm = FakeLLM(payload={
        "revised_answer": f"房间页受影响 [{item.id}]。",
        "unsupported_claims": [],
    })

    asyncio.run(review_grounding("房间页受影响。", session, llm=llm))

    prompt = llm.messages[1]["content"]
    assert "能够逻辑推出的结论属于有效支持" in prompt
    assert "不要把局部疑点扩展成整份回答" in prompt
    assert "Working State" not in prompt


def test_number_citations_replaces_ids_and_labels_with_markers():
    from agent.grounding import CITATION_SECTION_HEADER, number_citations

    session, item = _session()
    answer = f"房间页受影响 [{item.id}]，配置见 {item.citation_label}。"
    text, citations = number_citations(answer, session)

    assert "ev-" not in text
    assert item.citation_label not in text.split(CITATION_SECTION_HEADER)[0]
    assert text.count("[cite:1]") == 2
    assert len(citations) == 1
    assert citations[0]["n"] == 1
    assert citations[0]["label"] == item.citation_label
    assert citations[0]["evidence_id"] == item.id
    assert CITATION_SECTION_HEADER in text
    assert f"[1] {item.citation_label}" in text


def test_number_citations_orders_by_first_appearance():
    from agent.grounding import number_citations

    session = RetrievalSession.create("分析 BUG-142", intent="bug_analysis", complexity="complex")
    session.begin_round(["get_bug", "code_read"])
    first = session.record_tool_result("get_bug", {"bug_id": "BUG-1"}, "缺陷一", success=True)
    second = session.record_tool_result("code_read", {"path": "a.py"}, "代码一", success=True)

    text, citations = number_citations(
        f"先看代码 {second.citation_label} 再看缺陷 [{first.id}]。", session,
    )
    assert [c["evidence_id"] for c in citations] == [second.id, first.id]
    assert "[cite:1]" in text and "[cite:2]" in text


def test_number_citations_without_references_falls_back():
    from agent.grounding import number_citations

    session, item = _session()
    text, citations = number_citations("答案没有引用任何证据 [ev-ffffffffffff]。", session)
    assert citations == []
    assert "[来源未识别]" in text
    assert "**引用**" not in text


def test_number_citations_removes_unrecorded_readable_source_links():
    from agent.grounding import number_citations

    session, _item = _session()
    answer = (
        "结论 [知识库: https://amar-web-api.theamarapp.com/api/feedback/workorder/add\n]，"
        "图标 [工具: https://img.momocdn.com/crystal_icon.png\"]。"
    )
    text, citations = number_citations(answer, session)

    assert "amar-web-api" not in text
    assert "img.momocdn.com" not in text
    assert text.count("[来源未识别]") == 2
    assert citations == []


def test_refs_match_tolerates_repo_prefix_and_truncation():
    from agent.grounding import _refs_match

    uri = "room-immsg-service/src/main/java/com/soulchill/room/im/service/pb/Im.java:138"
    # 模型加了仓库名前缀
    assert _refs_match(f"room-im-service/{uri}", uri)
    # 完全一致
    assert _refs_match(uri, uri)
    # 证据 URI 被 120 字符截断（尾部子串）
    assert _refs_match(uri, uri[10:])
    # 行号冲突不匹配
    assert not _refs_match(
        "room-immsg-service/src/main/java/com/soulchill/room/im/service/pb/Im.java:999", uri,
    )
    # 行号范围一致可匹配（路径相同）
    assert _refs_match(
        "room-service-service/src/main/java/KafkaConstant.java:10-12",
        "room-service-service/src/main/java/KafkaConstant.java:10-12",
    )
    # 无关短文本不匹配
    assert not _refs_match("注意", uri)
    assert not _refs_match("a.java:1", "b.java:2")


def test_number_citations_matches_repo_prefixed_labels():
    from agent.grounding import number_citations

    session = RetrievalSession.create("心跳逻辑在哪", intent="code_search", complexity="moderate")
    session.begin_round(["code_read"])
    item = session.record_tool_result(
        "code_read",
        {"path": "room-immsg-service/src/main/java/com/soulchill/room/im/service/pb/Im.java"},
        "心跳协议定义",
        success=True,
    )
    # 模型在引用里加了仓库名前缀，与 citation_label 不完全一致
    answer = (
        "心跳协议定义在 Im.java"
        "[代码: room-im-service/room-immsg-service/src/main/java/com/soulchill/room/im/service/pb/Im.java:138]。"
    )
    text, citations = number_citations(answer, session)
    assert len(citations) == 1
    assert citations[0]["evidence_id"] == item.id
    assert "[cite:1]" in text
    assert "room-im-service/room-immsg" not in text.split("**引用**")[0]
    assert f"[1] {item.citation_label}" in text


def test_number_citations_binds_natural_inline_code_reference():
    from agent.grounding import number_citations

    session = RetrievalSession.create("generatePassport 做什么", intent="code_query", complexity="moderate")
    session.begin_round(["read_file"])
    item = session.record_tool_result(
        "read_file",
        {"path": "soulchill-activity-service/src/main/java/PassportAdminService.java"},
        "L115: public String generatePassport(String area) {",
        success=True,
    )

    text, citations = number_citations(
        "入口是 `PassportAdminService.generatePassport(String area)`，负责生成通行证。",
        session,
    )

    assert "`PassportAdminService.generatePassport(String area)`[cite:1]" in text
    assert len(citations) == 1
    assert citations[0]["evidence_id"] == item.id
    assert citations[0]["title"] == "soulchill-activity-service/src/main/java/PassportAdminService.java"
    assert citations[0]["metadata"]["tool_name"] == "read_file"


def test_number_citations_does_not_bind_ambiguous_inline_basename():
    from agent.grounding import number_citations

    session = RetrievalSession.create("找服务", intent="code_query", complexity="moderate")
    session.begin_round(["read_file"])
    session.record_tool_result("read_file", {"path": "repo-a/src/UserService.java"}, "A", success=True)
    session.record_tool_result("read_file", {"path": "repo-b/src/UserService.java"}, "B", success=True)

    text, citations = number_citations("入口在 `UserService.find()`。", session)

    assert citations == []
    assert "[cite:" not in text


def test_number_citations_treats_multiple_locations_in_one_file_as_one_source():
    from agent.grounding import number_citations

    session = RetrievalSession.create("找服务", intent="code_query", complexity="moderate")
    session.begin_round(["code_search", "code_read"])
    first = session.record_tool_result(
        "code_search", {"path": "repo-a/src/UserService.java:12"}, "L12: class UserService", success=True,
    )
    session.record_tool_result(
        "code_read", {"path": "repo-a/src/UserService.java:42"}, "L42: void find()", success=True,
    )

    text, citations = number_citations("入口在 `UserService.find()`。", session)

    assert len(citations) == 1
    assert citations[0]["evidence_id"] == first.id
    assert "[cite:1]" in text


def test_number_citations_never_uses_failed_evidence():
    from agent.grounding import number_citations

    session = RetrievalSession.create("找服务", intent="code_query", complexity="moderate")
    session.begin_round(["read_file"])
    session.record_tool_result(
        "read_file",
        {"path": "src/MissingService.java"},
        "文件不存在: src/MissingService.java",
        success=False,
    )

    text, citations = number_citations("入口在 `MissingService.find()`。", session)

    assert citations == []
    assert "[cite:" not in text


if __name__ == "__main__":
    test_grounding_replaces_internal_id_with_readable_citation()
    test_grounding_failure_preserves_the_concrete_answer_and_citations()
    test_grounding_prompt_accepts_deterministic_code_derivations()
    test_number_citations_replaces_ids_and_labels_with_markers()
    test_number_citations_orders_by_first_appearance()
    test_number_citations_without_references_falls_back()
    print("grounding tests passed")
