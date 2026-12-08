"""Regression tests for owner-scoped conversation history."""

import os
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent import chat_history


ROOT = Path(__file__).resolve().parents[1]
SERVER_SOURCE = (ROOT / "server.py").read_text()


def test_list_conversations_can_filter_by_existing_user_id():
    old_db = chat_history.HISTORY_DB
    old_initialized = chat_history._schema_initialized
    try:
        with tempfile.TemporaryDirectory() as temp_dir:
            chat_history.HISTORY_DB = os.path.join(temp_dir, "history.db")
            chat_history._schema_initialized = False
            chat_history.init_schema()
            chat_history.save_message("thread-mine", "user", "我的问题", user_id="user-1")
            chat_history.save_message("thread-other", "user", "其他人的问题", user_id="user-2")
            chat_history.save_message("thread-legacy", "user", "旧问题")

            mine = chat_history.list_conversations(user_id="user-1")
            all_conversations = chat_history.list_conversations()

            assert [item["thread_id"] for item in mine] == ["thread-mine"]
            assert {item["thread_id"] for item in all_conversations} == {
                "thread-mine", "thread-other", "thread-legacy",
            }
    finally:
        chat_history.HISTORY_DB = old_db
        chat_history._schema_initialized = old_initialized


def test_mine_scope_uses_the_authenticated_proxy_user_header():
    assert 'request.headers.get("X-User-Id", "")' in SERVER_SOURCE
    assert 'user_id=current_user_id if scope == "mine" else None' in SERVER_SOURCE


def test_personal_history_teams_are_enforced_by_the_server():
    assert 'if is_personal_history_only_team(user_team):' in SERVER_SOURCE
    assert 'scope = "mine"' in SERVER_SOURCE
    assert SERVER_SOURCE.count("_require_conversation_access(request,") >= 6


if __name__ == "__main__":
    test_list_conversations_can_filter_by_existing_user_id()
    test_mine_scope_uses_the_authenticated_proxy_user_header()
    test_personal_history_teams_are_enforced_by_the_server()
    print("conversation filter tests passed")
