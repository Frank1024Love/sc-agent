"""Regression tests for history and Process Timeline artifact retention."""

import sqlite3
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from scripts.cleanup_old_threads import _cleanup_history_db


def test_cleanup_uses_created_at_and_removes_expired_artifacts():
    with tempfile.TemporaryDirectory() as temp_dir:
        db_path = str(Path(temp_dir) / "chat_history.db")
        now = time.time()
        old = now - 120 * 86400
        conn = sqlite3.connect(db_path)
        try:
            conn.executescript("""
                CREATE TABLE messages (thread_id TEXT, created_at REAL);
                CREATE TABLE execution_events (thread_id TEXT, created_at REAL);
                CREATE TABLE tool_artifacts (thread_id TEXT, created_at REAL);
                CREATE TABLE shared_turns (thread_id TEXT, created_at REAL);
            """)
            conn.executemany(
                "INSERT INTO messages (thread_id, created_at) VALUES (?, ?)",
                [("old-thread", old), ("active-thread", old), ("active-thread", now)],
            )
            conn.executemany(
                "INSERT INTO tool_artifacts (thread_id, created_at) VALUES (?, ?)",
                [("old-thread", old), ("orphan-thread", old), ("active-thread", now)],
            )
            conn.commit()
        finally:
            conn.close()

        assert _cleanup_history_db(db_path, days=90, dry_run=False) == 1

        conn = sqlite3.connect(db_path)
        try:
            remaining_messages = conn.execute(
                "SELECT thread_id FROM messages ORDER BY thread_id, created_at"
            ).fetchall()
            remaining_artifacts = conn.execute(
                "SELECT thread_id FROM tool_artifacts ORDER BY thread_id"
            ).fetchall()
        finally:
            conn.close()

        assert remaining_messages == [("active-thread",), ("active-thread",)]
        assert remaining_artifacts == [("active-thread",)]


if __name__ == "__main__":
    test_cleanup_uses_created_at_and_removes_expired_artifacts()
    print("cleanup history tests passed")
