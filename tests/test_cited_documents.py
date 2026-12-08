"""最终引用文档卡片 + Gemini 多 system 消息合并的行为守卫。"""

import json
from pathlib import Path

from agent.model_router import _merge_system_messages
from agent.rich_results import build_cited_document_blocks

ROOT = Path(__file__).resolve().parent.parent
SERVER_SOURCE = (ROOT / "server.py").read_text()


def _search_result(docs):
    return json.dumps({"docs": docs, "total": len(docs)}, ensure_ascii=False)


def _doc(doc_id, title, **extra):
    return {"id": doc_id, "title": title, "summary": "s", "category": "PRD", **extra}


def test_only_documents_cited_in_answer_are_published():
    contents = [_search_result([
        _doc("d1", "Sohi首页改版.adoc"),
        _doc("d2", "SC 升级支付SDK.adoc"),
    ])]
    answer = "首页入口规划见 [Sohi首页改版.adoc]，与支付无关。"

    blocks = build_cited_document_blocks(answer, contents)

    assert len(blocks) == 1
    documents = blocks[0]["data"]["documents"]
    assert [doc["id"] for doc in documents] == ["d1"]
    assert blocks[0]["title"] == "引用文档"


def test_documents_are_deduplicated_across_search_rounds():
    contents = [
        _search_result([_doc("d1", "GCC优质视频主播推荐.adoc")]),
        _search_result([
            _doc("d1", "GCC优质视频主播推荐.adoc"),
            _doc("d2", "Sohi-iOS审核锁打开合规化语音匹配.adoc"),
        ]),
    ]
    answer = "推荐方案见 GCC优质视频主播推荐.adoc；审核锁见 Sohi-iOS审核锁打开合规化语音匹配.adoc。"

    documents = build_cited_document_blocks(answer, contents)[0]["data"]["documents"]

    assert [doc["id"] for doc in documents] == ["d1", "d2"]


def test_truncated_evidence_json_still_recovers_cited_documents():
    full = _search_result([
        _doc("d1", "Sohi首页改版.adoc"),
        _doc("d2", "语音房送礼横幅及送礼消息支持点击唤起礼物面板.adoc", summary="x" * 200),
    ])
    truncated = full[: full.index('"d2"') + 40]  # 截断在第二个文档对象内部

    blocks = build_cited_document_blocks("见 Sohi首页改版.adoc", [truncated])

    documents = blocks[0]["data"]["documents"]
    assert [doc["id"] for doc in documents] == ["d1"]


def test_title_stem_without_extension_also_matches():
    contents = [_search_result([_doc("d1", "验证码分包下发.adoc")])]

    assert build_cited_document_blocks("依据 验证码分包下发 的方案", contents)

def test_no_card_when_nothing_cited_or_no_evidence():
    contents = [_search_result([_doc("d1", "Sohi首页改版.adoc")])]

    assert build_cited_document_blocks("回答没有引用任何文档标题。", contents) == []
    assert build_cited_document_blocks("", contents) == []
    assert build_cited_document_blocks("Sohi首页改版.adoc", []) == []


def test_short_titles_do_not_match_accidentally():
    contents = [_search_result([_doc("d1", "方案.md")])]

    # 词干"方案"过短（<4 字符），不允许仅凭词干命中，避免普通用词误判为引用
    assert build_cited_document_blocks("这是一个通用方案描述", contents) == []


def test_system_messages_are_merged_for_gateway_compatibility():
    messages = [
        {"role": "system", "content": "综合提示"},
        {"role": "user", "content": "问题"},
        {"role": "system", "content": "技术视角风格"},
        {"role": "system", "content": "[Evidence Context] 证据包"},
        {"role": "assistant", "content": "中间回答"},
    ]

    _merge_system_messages(messages)

    assert [m["role"] for m in messages] == ["system", "user", "assistant"]
    assert messages[0]["content"] == "综合提示\n\n技术视角风格\n\n[Evidence Context] 证据包"


def test_non_text_system_message_blocks_merge():
    messages = [
        {"role": "system", "content": "A"},
        {"role": "system", "content": [{"type": "text", "text": "B"}]},
    ]

    _merge_system_messages(messages)

    assert len(messages) == 2


def test_server_suppresses_per_search_document_cards():
    assert 'if block.get("type") == "document":' in SERVER_SOURCE
    assert "build_cited_document_blocks" in SERVER_SOURCE
    assert 'item.tool_name == "search_product_docs" and item.success' in SERVER_SOURCE
