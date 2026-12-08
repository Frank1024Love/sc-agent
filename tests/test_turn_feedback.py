"""Tests for turn feedback storage, weekly report persistence, and decisions."""

import json
import os
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import chat_history


def _with_temp_history(test_fn):
    old_db = chat_history.HISTORY_DB
    old_initialized = chat_history._schema_initialized
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            chat_history.HISTORY_DB = os.path.join(temp_dir, "history.db")
            chat_history._schema_initialized = False
            chat_history.init_schema()
            test_fn()
    finally:
        chat_history.HISTORY_DB = old_db
        chat_history._schema_initialized = old_initialized


def _seed_turn(thread_id="thread-1", run_id="run-1", user_id="u-1"):
    chat_history.save_message(thread_id, "user", "问题内容", run_id=run_id, user_id=user_id)
    chat_history.save_message(
        thread_id, "assistant", "答案内容 [cite:1]", run_id=run_id,
        citations=[{"n": 1, "label": "[代码: a.py:1]", "source_uri": "a.py:1",
                   "evidence_id": "ev-abc123456789", "source": "code"}],
    )


def test_save_feedback_upserts_per_user_and_turn():
    def run():
        _seed_turn()
        first = chat_history.save_feedback(
            "thread-1", "run-1", "u-1", "张三", "down",
            reasons=["事实错误"], comment="结论不对",
        )
        assert first["verdict"] == "down"
        assert first["reasons"] == ["事实错误"]

        second = chat_history.save_feedback(
            "thread-1", "run-1", "u-1", "张三", "up", reasons=[], comment="",
        )
        assert second["id"] == first["id"]
        assert second["verdict"] == "up"

        fetched = chat_history.get_turn_feedback("thread-1", "run-1", "u-1")
        assert fetched["verdict"] == "up"
        assert chat_history.get_turn_feedback("thread-1", "run-1", "u-2") is None
    _with_temp_history(run)


def test_list_feedback_filters_by_window_and_verdict():
    def run():
        _seed_turn()
        chat_history.save_feedback("thread-1", "run-1", "u-1", "张三", "down", reasons=["不完整"])
        now = time.time()
        downs = chat_history.list_feedback(since=now - 60, until=now + 60, verdict="down")
        assert len(downs) == 1
        assert downs[0]["reasons"] == ["不完整"]
        ups = chat_history.list_feedback(since=now - 60, until=now + 60, verdict="up")
        assert ups == []
        assert chat_history.list_feedback(since=now + 10) == []
    _with_temp_history(run)


def test_delete_expired_feedback_keeps_recent_rows():
    def run():
        _seed_turn()
        chat_history.save_feedback("thread-1", "run-1", "u-1", "张三", "down")
        assert chat_history.delete_expired_feedback(days=365) == 0
        # Backdate the row beyond the retention window.
        conn = chat_history._get_conn()
        try:
            conn.execute(
                "UPDATE turn_feedback SET created_at=?", (time.time() - 400 * 86400,)
            )
            conn.commit()
        finally:
            conn.close()
        assert chat_history.delete_expired_feedback(days=365) == 1
        assert chat_history.list_feedback() == []
    _with_temp_history(run)


def test_conversation_turns_carry_citations_and_viewer_feedback():
    def run():
        _seed_turn()
        chat_history.save_feedback("thread-1", "run-1", "u-1", "张三", "down", reasons=["引用不对"])

        conv = chat_history.get_conversation("thread-1", viewer_id="u-1")
        turn = conv["turns"][0]
        assert turn["citations"][0]["label"] == "[代码: a.py:1]"
        assert turn["feedback"]["verdict"] == "down"
        assert turn["feedback"]["reasons"] == ["引用不对"]

        other = chat_history.get_conversation("thread-1", viewer_id="u-2")
        assert other["turns"][0]["feedback"] is None

        anonymous = chat_history.get_conversation("thread-1")
        assert anonymous["turns"][0]["feedback"] is None
    _with_temp_history(run)


def test_report_roundtrip_with_decisions():
    def run():
        summary = {"total_feedback": 3, "up_count": 1, "down_count": 2, "up_rate": 0.3333}
        items = [{
            "item_id": "retrieval_missing",
            "stage": "检索缺失",
            "count": 2,
            "confidence": 0.8,
            "analysis": "两条负反馈都缺日志证据",
            "suggestion": "扩展 logsearch 检索模板",
            "turn_refs": [{"thread_id": "thread-1", "run_id": "run-1", "question": "问题内容"}],
        }]
        chat_history.save_report("2026-W35", time.time() - 86400, time.time(), summary, items)

        reports = chat_history.list_reports()
        assert reports[0]["report_id"] == "2026-W35"
        assert reports[0]["item_count"] == 1
        assert reports[0]["pending_count"] == 1

        assert chat_history.save_decision("2026-W35", "unknown-item", "adopted") is False
        assert chat_history.save_decision("2026-W34", "retrieval_missing", "adopted") is False
        assert chat_history.save_decision(
            "2026-W35", "retrieval_missing", "adopted",
            note="下周扩展日志检索", decided_by="admin-1", decided_by_name="管理员",
        ) is True

        report = chat_history.get_report("2026-W35")
        decision = report["items"][0]["decision"]
        assert decision["decision"] == "adopted"
        assert decision["note"] == "下周扩展日志检索"
        assert decision["decided_by_name"] == "管理员"
        assert chat_history.list_reports()[0]["pending_count"] == 0

        # Overwriting a decision keeps a single row per item.
        chat_history.save_decision("2026-W35", "retrieval_missing", "dismissed", note="改主意了")
        report = chat_history.get_report("2026-W35")
        assert report["items"][0]["decision"]["decision"] == "dismissed"
    _with_temp_history(run)


def test_share_snapshot_includes_citations():
    def run():
        _seed_turn()
        share = chat_history.create_turn_share("thread-1", "run-1")
        snapshot = chat_history.get_shared_turn(share["share_id"])
        assert snapshot["citations"][0]["evidence_id"] == "ev-abc123456789"
    _with_temp_history(run)
