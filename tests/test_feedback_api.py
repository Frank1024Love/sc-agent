"""API smoke tests for feedback endpoints (TestClient without lifespan)."""

import os
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
os.environ.setdefault("AUTH_TOKEN", "")

pytest.importorskip("fastapi")
pytest.importorskip("httpx")
from fastapi.testclient import TestClient  # noqa: E402

from agent import chat_history  # noqa: E402


def _restore_real_langchain_core():
    """Sibling test modules install stub langchain_core modules at import time.

    Importing the real server pulls langgraph/langchain_openai, which need the
    genuine package; drop stubs (ModuleType objects have no __file__) first.
    """
    for name in [
        n for n in sys.modules
        if n == "langchain_core" or n.startswith("langchain_core.")
    ]:
        if getattr(sys.modules[name], "__file__", None) is None:
            del sys.modules[name]
    try:
        import langchain_core  # noqa: F401
    except ImportError:
        pytest.skip("langchain_core not installed; server import requires real deps")

# The TeamLens proxy URL-encodes X-User-Name; httpx headers are latin-1 only.
ADMIN_HEADERS = {"X-TeamLens-Admin": "1", "X-User-Id": "admin-1", "X-User-Name": quote("管理员")}


def _seed_turn():
    chat_history.save_message("thread-1", "user", "问题", run_id="run-1", user_id="u-1")
    chat_history.save_message("thread-1", "assistant", "答案 [cite:1]", run_id="run-1",
                              citations=[{"n": 1, "label": "[代码: a.py:1]", "source_uri": "a.py:1",
                                          "evidence_id": "ev-1", "source": "code"}])


def test_feedback_endpoints():
    old_db = chat_history.HISTORY_DB
    old_initialized = chat_history._schema_initialized
    with tempfile.TemporaryDirectory() as temp_dir:
        chat_history.HISTORY_DB = os.path.join(temp_dir, "history.db")
        chat_history._schema_initialized = False
        chat_history.init_schema()
        try:
            _restore_real_langchain_core()
            import server

            client = TestClient(server.app, headers={"Authorization": "Bearer test"})
            _seed_turn()

            # 反馈提交：普通用户经 catch-all 代理可达
            resp = client.post(
                "/turns/run-1/feedback",
                json={"thread_id": "thread-1", "verdict": "down",
                      "reasons": ["事实错误"], "comment": "结论不对"},
                headers={"X-User-Id": "u-1", "X-User-Name": quote("张三")},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["verdict"] == "down"

            # 非法 verdict / 未知轮次被拒绝
            bad = client.post(
                "/turns/run-1/feedback",
                json={"thread_id": "thread-1", "verdict": "sideways"},
                headers={"X-User-Id": "u-1"},
            )
            assert bad.status_code == 422
            missing = client.post(
                "/turns/run-404/feedback",
                json={"thread_id": "thread-1", "verdict": "up"},
                headers={"X-User-Id": "u-1"},
            )
            assert missing.status_code == 404

            # 会话详情附带当前用户反馈与 citations
            conv = client.get("/conversations/thread-1", headers={"X-User-Id": "u-1"}).json()
            turn = conv["turns"][0]
            assert turn["feedback"]["verdict"] == "down"
            assert turn["citations"][0]["label"] == "[代码: a.py:1]"

            # 报告端点：无 admin 头 403
            assert client.get("/feedback/reports").status_code == 403

            # 写入报告后管理员可读、可决策
            chat_history.save_report("2026-W35", 1.0, 2.0, {"total_feedback": 1}, [{
                "item_id": "retrieval_missing", "stage": "检索缺失", "count": 1,
                "confidence": 0.9, "analysis": "a", "suggestion": "s", "turn_refs": [],
            }])
            reports = client.get("/feedback/reports", headers=ADMIN_HEADERS)
            assert reports.status_code == 200
            assert reports.json()["reports"][0]["report_id"] == "2026-W35"

            detail = client.get("/feedback/reports/2026-W35", headers=ADMIN_HEADERS)
            assert detail.status_code == 200
            assert detail.json()["items"][0]["decision"] is None

            decision = client.post(
                "/feedback/reports/2026-W35/decisions",
                json={"item_id": "retrieval_missing", "decision": "adopted", "note": "安排改进"},
                headers=ADMIN_HEADERS,
            )
            assert decision.status_code == 200
            detail = client.get("/feedback/reports/2026-W35", headers=ADMIN_HEADERS).json()
            assert detail["items"][0]["decision"]["decision"] == "adopted"
            assert detail["items"][0]["decision"]["decided_by_name"] == "管理员"

            unknown = client.post(
                "/feedback/reports/2026-W35/decisions",
                json={"item_id": "nope", "decision": "adopted"},
                headers=ADMIN_HEADERS,
            )
            assert unknown.status_code == 404
        finally:
            chat_history.HISTORY_DB = old_db
            chat_history._schema_initialized = old_initialized


if __name__ == "__main__":
    test_feedback_endpoints()
    print("feedback api tests passed")
