"""Cross-product document evidence must stay out of the SoulChill evidence plane.

DingTalk doc search is company-wide: a SoulChill admin query also returns
mikke LIVE docs because both products define 直播间超管. These tests pin the
prompt constraint and the ingestion-time product-scope gate.
"""

import json
from unittest.mock import patch

from agent.evidence import EvidenceItem
from agent.internal_mcp import INTERNAL_MCP_GUIDE
from agent.product_scope import (
    foreign_marker_for_evidence,
    foreign_marker_in_text,
    foreign_product_markers,
)
from agent.retrieval import RetrievalSession


DINGTALK_SEARCH_WITH_MIKKE = json.dumps({
    "logId": "2146a48d",
    "documents": [
        {"name": "SoulChill技术周会", "nodeId": "mExel2", "contentType": "ALIDOC"},
        {"name": "mikke LIVE - 直播间超级管理员", "nodeId": "Qnp9zOo", "contentType": "ALIDOC"},
        {"name": "mikke LIVE - 超级管理员：进场隐身", "nodeId": "gwva2dx", "contentType": "ALIDOC"},
    ],
}, ensure_ascii=False)

DINGTALK_SEARCH_SOULCHILL_ONLY = json.dumps({
    "logId": "2146a48e",
    "documents": [
        {"name": "SoulChill技术周会", "nodeId": "mExel2", "contentType": "ALIDOC"},
        {"name": "系统管理", "nodeId": "o14dA3G", "contentType": "ALIDOC"},
    ],
}, ensure_ascii=False)


def test_marker_matches_document_names_case_insensitively():
    assert foreign_marker_in_text('{"name": "mikke LIVE - 直播间超级管理员"}') == "mikke"
    assert foreign_marker_in_text("Mikke Live 超管白名单") == "mikke"


def test_marker_requires_word_boundary_for_latin_names():
    assert foreign_marker_in_text("mikkeify 配置") == ""
    assert foreign_marker_in_text("查询 mikkeify 相关记录") == ""


def test_markers_are_env_configurable_and_can_be_disabled():
    with patch.dict("os.environ", {"FOREIGN_PRODUCT_MARKERS": "otherapp"}):
        assert foreign_product_markers() == ("otherapp",)
        assert foreign_marker_in_text("mikke LIVE 文档") == ""
        assert foreign_marker_in_text("otherapp 运营手册") == "otherapp"
    with patch.dict("os.environ", {"FOREIGN_PRODUCT_MARKERS": ""}):
        assert foreign_product_markers() == ()
        assert foreign_marker_in_text("mikke LIVE 文档") == ""


def test_knowledge_evidence_with_foreign_doc_is_flagged():
    item = EvidenceItem.from_tool_result(
        "dingtalk_docs__search_documents",
        {"keyword": "超级管理员"},
        DINGTALK_SEARCH_WITH_MIKKE,
    )
    assert item.source == "knowledge"
    assert foreign_marker_for_evidence(item) == "mikke"


def test_knowledge_evidence_without_foreign_doc_passes():
    item = EvidenceItem.from_tool_result(
        "dingtalk_docs__search_documents",
        {"keyword": "超级管理员"},
        DINGTALK_SEARCH_SOULCHILL_ONLY,
    )
    assert foreign_marker_for_evidence(item) == ""


def test_foreign_marker_in_document_body_head_is_flagged():
    body = "# mikke LIVE - 直播间超级管理员\n\n面向运营与风控巡房人员……"
    item = EvidenceItem.from_tool_result(
        "dingtalk_docs__get_document_content",
        {"nodeId": "Qnp9zOo"},
        body,
    )
    assert foreign_marker_for_evidence(item) == "mikke"


def test_non_knowledge_sources_are_not_gated():
    # Tool args and non-knowledge sources stay untouched: a user mentioning a
    # foreign product, or code hits inside scoped sources, are not documents
    # from another product line.
    item = EvidenceItem.from_tool_result(
        "code_search",
        {"query": "mikke"},
        "mikke appears in a SoulChill code path: RoomService.java:42",
    )
    assert item.source == "code"
    assert foreign_marker_for_evidence(item) == ""

    teamlens_item = EvidenceItem.from_tool_result(
        "get_requirement",
        {"id": "TL-231"},
        json.dumps({"id": "TL-231", "title": "需求 TL-231：超级管理员能力"}),
    )
    assert teamlens_item.source == "teamlens"
    assert foreign_marker_for_evidence(teamlens_item) == ""


def test_session_rejects_foreign_knowledge_evidence_before_storage():
    session = RetrievalSession.create(
        "当前超级管理员有哪些权限",
        intent="knowledge_query",
        complexity="simple",
    )
    session.begin_round(["dingtalk_docs__search_documents"])

    with patch.dict("os.environ", {}, clear=False):
        item = session.record_tool_result(
            "dingtalk_docs__search_documents",
            {"keyword": "超级管理员"},
            DINGTALK_SEARCH_WITH_MIKKE,
            success=True,
        )

    assert item is None
    assert session.store.items == ()
    rejection_events = [
        event for event in session.trace.events
        if event.event_type == "evidence_rejected_product_scope"
    ]
    assert len(rejection_events) == 1
    assert rejection_events[0].data["marker"] == "mikke"
    assert rejection_events[0].data["tool"] == "dingtalk_docs__search_documents"
    assert rejection_events[0].data["reference"]


def test_session_keeps_soulchill_knowledge_evidence():
    session = RetrievalSession.create(
        "当前超级管理员有哪些权限",
        intent="knowledge_query",
        complexity="simple",
    )
    session.begin_round(["dingtalk_docs__search_documents"])

    item = session.record_tool_result(
        "dingtalk_docs__search_documents",
        {"keyword": "超级管理员"},
        DINGTALK_SEARCH_SOULCHILL_ONLY,
        success=True,
    )

    assert item is not None
    assert len(session.store.successful_items) == 1
    assert all(
        event.event_type != "evidence_rejected_product_scope"
        for event in session.trace.events
    )


def test_mcp_guide_states_dingtalk_scope_constraint():
    # Fix 1 regression guard: the system prompt must keep the company-wide
    # DingTalk scope warning next to the doc-search instructions.
    assert "全公司空间" in INTERNAL_MCP_GUIDE
    assert "mikke LIVE" in INTERNAL_MCP_GUIDE
    assert "不读取正文" in INTERNAL_MCP_GUIDE
