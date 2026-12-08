"""Regression coverage for truncated answers, restarts and retried runs."""

import ast
import asyncio
import importlib.util
import json
import logging
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from typing import Optional


ROOT = Path(__file__).resolve().parents[1]


class HistoryRunStatusTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        spec = importlib.util.spec_from_file_location("history_test", ROOT / "agent/chat_history.py")
        self.history = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.history)
        self.history.DATA_DIR = self.directory.name
        self.history.HISTORY_DB = str(Path(self.directory.name) / "history.db")

    def test_restart_closes_unanswered_run_once_without_rewriting_messages(self):
        h = self.history
        h.save_message("thread", "user", "question", run_id="old")
        h.save_execution_event("thread", "tool_start", "{}", run_id="old")
        original = h.get_conversation("thread")["messages"]

        self.assertEqual(h.mark_interrupted_runs(), 1)
        self.assertEqual(h.mark_interrupted_runs(), 0)
        conversation = h.get_conversation("thread")
        self.assertEqual(conversation["messages"], original)
        self.assertEqual(conversation["turns"][0]["status"], "interrupted")
        self.assertEqual(h.get_conversation_status("thread")["status"], "interrupted")
        self.assertEqual(h.list_conversations()[0]["status"], "interrupted")

    def test_recovering_old_run_does_not_change_new_completed_run(self):
        h = self.history
        h.save_message("thread", "user", "question", run_id="old")
        h.save_message("thread", "user", "question", run_id="new")
        h.save_message("thread", "assistant", "complete answer", run_id="new")
        h.save_run_status("thread", "new", "done")

        self.assertEqual(h.mark_interrupted_runs(), 1)
        self.assertEqual(h.get_conversation_status("thread")["status"], "done")
        self.assertEqual(h.get_conversation_status("thread")["run_id"], "new")
        self.assertEqual([t["status"] for t in h.get_conversation("thread")["turns"]], ["interrupted", "done"])

    def test_failure_is_not_success_just_because_an_error_answer_was_saved(self):
        h = self.history
        h.save_message("thread", "user", "question", run_id="run")
        h.save_run_status("thread", "run", "failed", error="missing finish")
        h.save_message("thread", "assistant", "答案生成失败", run_id="run")
        self.assertEqual(h.get_conversation("thread")["turns"][0]["status"], "failed")
        self.assertEqual(h.list_conversations()[0]["status"], "failed")
        self.assertEqual(h.mark_interrupted_runs(), 0)

    def test_retry_link_survives_terminal_status_and_preserves_both_runs(self):
        h = self.history
        h.save_message("thread", "user", "question", run_id="old")
        h.save_run_status("thread", "old", "interrupted")
        h.save_run_status("thread", "new", "running", retry_of_run_id="old")
        h.save_message("thread", "user", "question", run_id="new")
        h.save_message("thread", "assistant", "answer", run_id="new")
        h.save_run_status("thread", "new", "done")
        turns = h.get_conversation("thread")["turns"]
        self.assertEqual(len(turns), 2)
        self.assertEqual(turns[1]["retry_of_run_id"], "old")
        self.assertEqual(turns[1]["answer"], "answer")

    def test_cancelled_run_is_not_reclassified_as_restart_interruption(self):
        h = self.history
        h.save_message("thread", "user", "question", run_id="run")
        h.save_run_status("thread", "run", "cancelled")
        self.assertEqual(h.mark_interrupted_runs(), 0)
        self.assertEqual(h.get_conversation("thread")["turns"][0]["status"], "cancelled")

    def test_answer_committed_before_final_status_is_still_complete(self):
        h = self.history
        h.save_message("thread", "user", "question", run_id="run")
        h.save_run_status("thread", "run", "running")
        h.save_message("thread", "assistant", "answer", run_id="run")
        self.assertEqual(h.mark_interrupted_runs(), 0)
        self.assertEqual(h.get_conversation_status("thread")["status"], "done")


class FakeModel:
    def __init__(self, content, reason=None):
        self.content = content
        self.reason = reason
        self.calls = 0

    async def astream(self, messages):
        self.calls += 1
        yield SimpleNamespace(content=self.content, additional_kwargs={}, response_metadata={}, usage_metadata=None)
        if self.reason:
            yield SimpleNamespace(content="", additional_kwargs={}, response_metadata={"finish_reason": self.reason}, usage_metadata=None)


def synthesis_harness(primary, fallback):
    """Execute the actual synthesis try/fallback block with in-memory providers."""
    tree = ast.parse((ROOT / "server.py").read_text())
    names = {
        "StreamIdleTimeoutError", "_astream_with_idle_timeout", "_coerce_finish_reason",
        "_extract_llm_finish_info", "_merge_llm_finish_info", "_save_llm_finish_event",
        "_finish_reason_is_truncated", "_require_complete_answer", "_needs_final_synthesis",
    }
    helpers = [n for n in tree.body if getattr(n, "name", "") in names]
    execute = next(n for n in tree.body if getattr(n, "name", "") == "_execute_task")
    block = next(n for n in ast.walk(execute) if isinstance(n, ast.Try)
        and isinstance(n.body[0], ast.AsyncFor)
        and isinstance(n.body[0].iter, ast.Call)
        and isinstance(n.body[0].iter.args[0], ast.Name)
        and n.body[0].iter.args[0].id == "llm_summarize")
    wrapper = ast.parse("async def run():\n final_reply = ''\n final_finish_info = {}\n reasoning_chars = 0\n _model_throttle_count = 0\n").body[0]
    wrapper.body.extend([block, ast.Return(value=ast.Tuple(elts=[ast.Name(id="final_reply", ctx=ast.Load()), ast.Name(id="final_finish_info", ctx=ast.Load())], ctx=ast.Load()))])
    events, output = [], []
    namespace = {
        "asyncio": asyncio, "Optional": Optional, "json": json, "STREAM_IDLE_TIMEOUT_S": 1,
        "logger": logging.getLogger("synthesis-test"), "thread_id": "thread", "run_id": "run",
        "llm_summarize": primary, "get_fallback_llm": lambda: fallback,
        "final_generation_messages": [], "cancel_evt": None, "_cancelled": lambda: False,
        "has_tool_calls": True, "_synthesis_model": "primary", "queue": output,
        "_emit": lambda queue, event: queue.append(json.loads(event)),
        "save_execution_event": lambda thread, kind, data, **kwargs: events.append(json.loads(data)),
        "process_events": SimpleNamespace(publish=lambda *args, **kwargs: None),
        "ModelQuotaExceededError": type("QuotaError", (ValueError,), {}),
    }
    module = ast.fix_missing_locations(ast.Module(body=[*helpers, wrapper], type_ignores=[]))
    exec(compile(module, str(ROOT / "server.py"), "exec"), namespace)
    return namespace, events, output


class SynthesisCompletionTests(unittest.TestCase):
    def test_missing_finish_retries_and_discards_partial_answer(self):
        primary = FakeModel("通话时长的计算方式是 duration =")
        fallback = FakeModel("完整回答。" * 30, "stop")
        harness, events, output = synthesis_harness(primary, fallback)
        answer, metadata = asyncio.run(harness["run"]())
        self.assertEqual(answer, fallback.content)
        self.assertEqual(fallback.calls, 1)
        self.assertEqual(metadata["finish_reason"], "stop")
        self.assertTrue(any(e["type"] == "token_reset" for e in output))
        self.assertEqual([e["phase"] for e in events], ["summarize_failed", "summarize_fallback"])
        self.assertIn("missing", events[0]["error"])

    def test_incomplete_fallback_is_never_returned_as_a_final_answer(self):
        harness, events, output = synthesis_harness(FakeModel("primary partial"), FakeModel("fallback partial"))
        answer, metadata = asyncio.run(harness["run"]())
        self.assertEqual(answer, "")
        self.assertEqual(events[-1]["phase"], "summarize_fallback_failed")

    def test_completed_primary_does_not_retry(self):
        fallback = FakeModel("unused", "stop")
        harness, events, output = synthesis_harness(FakeModel("完整回答。" * 30, "stop"), fallback)
        answer, metadata = asyncio.run(harness["run"]())
        self.assertTrue(answer)
        self.assertEqual(fallback.calls, 0)
        self.assertEqual(events[0]["phase"], "summarize")

    def test_missing_token_limit_and_filtered_finishes_are_rejected(self):
        harness, events, output = synthesis_harness(FakeModel(""), FakeModel(""))
        for reason in [None, "length", "max_token", "content_filter", "tool_calls"]:
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                harness["_require_complete_answer"]({"finish_reason": reason})
        harness["_save_llm_finish_event"]("thread", "run", "execute", {})
        self.assertEqual(events[0]["finish_reason"], "missing")


if __name__ == "__main__":
    unittest.main()
