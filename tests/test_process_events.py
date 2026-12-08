"""Regression tests for the versioned Process Timeline event contract."""

import json
import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import chat_history
from agent import process_events
from agent.process_events import ProcessEventStream, sanitize_tool_args


ROOT = Path(__file__).resolve().parents[1]
SERVER_SOURCE = (ROOT / "server.py").read_text()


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


def test_process_events_share_ids_between_sse_and_history():
    def run():
        emitted = []
        stream = ProcessEventStream("thread-1", "run-1", emitted.append)
        item_id = stream.tool_start(
            "code_search",
            {"keyword": "taskCenter", "access_token": "secret-value"},
            "搜索 taskCenter",
            "search",
            item_id="call-1",
        )
        stream.tool_end(
            "code_search",
            "完整搜索结果",
            "search",
            item_id=item_id,
            duration_ms=42,
            success=True,
        )

        live = [json.loads(item) for item in emitted]
        assert [item["event_id"] for item in live] == ["run-1:1", "run-1:2"]
        assert [item["sequence"] for item in live] == [1, 2]
        assert {item["item_id"] for item in live} == {"call-1"}
        assert live[0]["args"]["access_token"] == "[REDACTED]"
        assert live[1]["detail_ref"]
        assert live[1]["execution_success"] is True
        assert live[1]["result_status"] == "useful"

        conn = chat_history._get_conn()
        try:
            rows = conn.execute(
                "SELECT data FROM execution_events ORDER BY id"
            ).fetchall()
        finally:
            conn.close()
        persisted = [json.loads(row["data"]) for row in rows]
        assert persisted == live

        artifact = chat_history.get_tool_artifact(live[1]["detail_ref"])
        assert artifact is not None
        assert artifact["content"] == "完整搜索结果"
        assert artifact["item_id"] == "call-1"

    _with_temp_history(run)


def test_tool_artifact_enforces_storage_limit():
    def run():
        artifact_meta = chat_history.save_tool_artifact(
            "thread-1",
            "run-1",
            "call-1",
            "code_read",
            "abcdefgh",
            max_chars=4,
        )
        artifact = chat_history.get_tool_artifact(artifact_meta["detail_ref"])
        assert artifact is not None
        assert artifact["content"] == "abcd"
        assert artifact["size_chars"] == 8
        assert artifact["truncated"] is True

    _with_temp_history(run)


def test_sensitive_nested_tool_args_are_redacted():
    args = sanitize_tool_args({
        "repo_name": "fe-fproject/soulchill-activity",
        "headers": {"Authorization": "Bearer value", "Accept": "application/json"},
        "tokens": [{"api_key": "key-value"}],
    })
    assert args["repo_name"] == "fe-fproject/soulchill-activity"
    assert args["headers"]["Authorization"] == "[REDACTED]"
    assert args["headers"]["Accept"] == "application/json"
    assert args["tokens"][0]["api_key"] == "[REDACTED]"


def test_tool_args_have_a_total_event_size_limit():
    original = process_events.TOOL_ARGS_MAX_CHARS
    try:
        process_events.TOOL_ARGS_MAX_CHARS = 40
        args = sanitize_tool_args({"paths": ["a" * 30, "b" * 30]})
    finally:
        process_events.TOOL_ARGS_MAX_CHARS = original

    assert args["_truncated"] is True
    assert len(args["preview"]) == 41


def test_artifact_failure_keeps_tool_preview_available():
    def run():
        emitted = []
        original = process_events.save_tool_artifact

        def fail_to_store(*_args, **_kwargs):
            raise OSError("temporary storage failure")

        try:
            process_events.save_tool_artifact = fail_to_store
            stream = ProcessEventStream("thread-1", "run-1", emitted.append)
            stream.tool_end(
                "code_read",
                "仍然可见的结果预览",
                "read",
                item_id="call-1",
            )
        finally:
            process_events.save_tool_artifact = original

        event = json.loads(emitted[0])
        assert event["output"] == "仍然可见的结果预览"
        assert event["result_size"] == len("仍然可见的结果预览")
        assert "detail_ref" not in event

    _with_temp_history(run)


def test_event_persistence_failure_keeps_live_timeline_available():
    emitted = []
    original = process_events.save_execution_event

    def fail_to_store(*_args, **_kwargs):
        raise OSError("temporary storage failure")

    try:
        process_events.save_execution_event = fail_to_store
        stream = ProcessEventStream("thread-1", "run-1", emitted.append)
        event = stream.publish("analysis_summary", {"summary": "仍然继续回答"})
    finally:
        process_events.save_execution_event = original

    assert json.loads(emitted[0]) == event
    assert event["summary"] == "仍然继续回答"


def test_process_item_id_does_not_pollute_langchain_tool_calls():
    assert 'tc["process_item_id"]' not in SERVER_SOURCE
    assert "planned_tool_calls.append((tc, decision, process_item_id))" in SERVER_SOURCE


def test_empty_result_can_be_visible_separately_from_transport_success():
    def run():
        emitted = []
        stream = ProcessEventStream("thread-1", "run-1", emitted.append)
        stream.tool_end(
            "code_search",
            "未找到匹配代码",
            "search",
            item_id="call-1",
            success=True,
            execution_success=True,
            result_status="empty",
        )
        event = json.loads(emitted[0])
        assert event["success"] is True
        assert event["execution_success"] is True
        assert event["result_status"] == "empty"
        assert event["useful"] is False

    _with_temp_history(run)


if __name__ == "__main__":
    test_process_events_share_ids_between_sse_and_history()
    test_tool_artifact_enforces_storage_limit()
    test_sensitive_nested_tool_args_are_redacted()
    test_tool_args_have_a_total_event_size_limit()
    test_artifact_failure_keeps_tool_preview_available()
    test_event_persistence_failure_keeps_live_timeline_available()
    test_process_item_id_does_not_pollute_langchain_tool_calls()
    test_empty_result_can_be_visible_separately_from_transport_success()
    print("process event tests passed")
