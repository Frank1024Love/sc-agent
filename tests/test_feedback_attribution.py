"""Tests for the weekly feedback attribution batch job."""

import asyncio
import json
import os
import sys
import tempfile
import time
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import chat_history
from scripts.feedback_attribution import main as attribution


class FakeLLM:
    def __init__(self, payload=None, error=None):
        self.payload = payload
        self.error = error
        self.calls = 0

    async def ainvoke(self, messages):
        self.calls += 1
        if self.error:
            raise self.error
        content = self.payload
        if isinstance(content, list):
            content = content[min(self.calls - 1, len(content) - 1)]
        if isinstance(content, Exception):
            raise content
        return SimpleNamespace(content=json.dumps(content, ensure_ascii=False))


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


def _seed(thread_id, run_id, *, answer="答案内容"):
    chat_history.save_message(thread_id, "user", f"{thread_id} 的问题", run_id=run_id)
    chat_history.save_message(thread_id, "assistant", answer, run_id=run_id)
    chat_history.save_execution_event(
        thread_id, "retrieval_coverage",
        json.dumps({"coverage_score": 0.4, "missing_sources": ["logs"]}), run_id=run_id,
    )


def test_extract_json_handles_fenced_and_bare_objects():
    assert attribution._extract_json('```json\n{"stage": "其他"}\n```')["stage"] == "其他"
    assert attribution._extract_json('前置说明 {"stage": "提示词"} 后缀')["stage"] == "提示词"
    try:
        attribution._extract_json("[]")
    except ValueError:
        pass
    else:
        raise AssertionError("non-object JSON must raise")


def test_build_report_attributes_and_clusters_by_stage():
    def run():
        now = datetime.now().astimezone()
        period_start = now - timedelta(days=7)
        period_end = now + timedelta(days=1)

        _seed("thread-1", "run-1")
        _seed("thread-2", "run-2")
        chat_history.save_feedback("thread-1", "run-1", "u-1", "张三", "down",
                                   reasons=["不完整"], comment="缺日志")
        chat_history.save_feedback("thread-2", "run-2", "u-2", "李四", "down",
                                   reasons=["事实错误"])
        chat_history.save_feedback("thread-2", "run-2", "u-3", "王五", "up")

        fake = FakeLLM(payload=[
            {"stage": "检索缺失", "confidence": 0.9,
             "analysis": "coverage 0.4 且 missing_sources 含 logs", "suggestion": "补日志检索"},
            {"stage": "检索缺失", "confidence": 0.7,
             "analysis": "同样缺日志", "suggestion": "补日志检索模板"},
        ])
        old_build_llm = attribution._build_llm
        attribution._build_llm = lambda: fake
        try:
            report_id, summary, items = asyncio.run(
                attribution.build_report(period_start, period_end)
            )
        finally:
            attribution._build_llm = old_build_llm

        assert fake.calls == 2
        assert summary["total_feedback"] == 3
        assert summary["up_count"] == 1
        assert summary["down_count"] == 2
        assert summary["reason_distribution"] == {"不完整": 1, "事实错误": 1}
        assert summary["stage_distribution"] == {"检索缺失": 2}

        assert len(items) == 1
        item = items[0]
        assert item["item_id"] == "retrieval_missing"
        assert item["count"] == 2
        # turn_refs are self-contained snapshots.
        assert {ref["thread_id"] for ref in item["turn_refs"]} == {"thread-1", "thread-2"}
        assert item["turn_refs"][0]["confidence"] == 0.9
        assert "问题" in item["turn_refs"][0]["question"]

        attribution.save_report(report_id, period_start.timestamp(),
                                period_end.timestamp(), summary, items)
        stored = chat_history.get_report(report_id)
        assert stored["items"][0]["stage"] == "检索缺失"
    _with_temp_history(run)


def test_build_report_survives_bad_llm_output_and_missing_turns():
    def run():
        now = datetime.now().astimezone()
        period_start = now - timedelta(days=7)
        period_end = now + timedelta(days=1)

        _seed("thread-1", "run-1")
        chat_history.save_feedback("thread-1", "run-1", "u-1", "张三", "down", reasons=["事实错误"])
        # Feedback whose conversation no longer exists (cleaned after 90 days).
        chat_history.save_feedback("thread-gone", "run-gone", "u-2", "李四", "down")

        fake = FakeLLM(payload=ValueError("no json object here"))
        old_build_llm = attribution._build_llm
        attribution._build_llm = lambda: fake
        try:
            _report_id, summary, items = asyncio.run(
                attribution.build_report(period_start, period_end)
            )
        finally:
            attribution._build_llm = old_build_llm

        assert summary["down_count"] == 2
        assert summary["turn_unavailable_count"] == 1
        stages = {item["stage"] for item in items}
        assert stages == {"其他"}
        fallbacks = [
            ref for item in items for ref in item["turn_refs"]
            if ref.get("attribution_fallback")
        ]
        assert len(fallbacks) == 2
    _with_temp_history(run)


def test_unknown_stage_normalized_to_other():
    def run():
        now = datetime.now().astimezone()
        _seed("thread-1", "run-1")
        chat_history.save_feedback("thread-1", "run-1", "u-1", "张三", "down")
        conversation = chat_history.get_conversation("thread-1")
        turn = conversation["turns"][0]

        fake = FakeLLM(payload={"stage": "不存在的环节", "confidence": "abc",
                                "analysis": "a", "suggestion": "s"})
        result = asyncio.run(attribution._attribute_one(fake, {
            "thread_id": "thread-1", "run_id": "run-1", "reasons": [],
            "comment": "", "user_name": "张三", "updated_at": time.time(),
        }, turn))
        assert result["stage"] == "其他"
        assert result["confidence"] == 0.5
    _with_temp_history(run)


def test_report_id_uses_iso_week_of_period_start():
    period_start = datetime(2026, 8, 31)  # Monday of ISO week 36
    assert attribution.report_id_for(period_start) == "2026-W36"


if __name__ == "__main__":
    test_extract_json_handles_fenced_and_bare_objects()
    test_build_report_attributes_and_clusters_by_stage()
    test_build_report_survives_bad_llm_output_and_missing_turns()
    test_unknown_stage_normalized_to_other()
    test_report_id_uses_iso_week_of_period_start()
    print("feedback attribution tests passed")
