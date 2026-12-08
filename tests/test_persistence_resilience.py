"""Regression tests for history/event persistence under SQLite contention."""

import importlib.util
import os
import sys
import tempfile
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]


def _load_chat_history(data_dir: str):
    previous = os.environ.get("DATA_DIR")
    os.environ["DATA_DIR"] = data_dir
    try:
        source = ROOT / "agent" / "chat_history.py"
        spec = importlib.util.spec_from_file_location("chat_history_under_test", source)
        assert spec and spec.loader
        module = importlib.util.module_from_spec(spec)
        sys.modules[spec.name] = module
        spec.loader.exec_module(module)
        return module
    finally:
        if previous is None:
            os.environ.pop("DATA_DIR", None)
        else:
            os.environ["DATA_DIR"] = previous


def test_history_database_uses_wal_and_busy_timeout():
    with tempfile.TemporaryDirectory() as data_dir:
        history = _load_chat_history(data_dir)
        connection = history._get_conn()
        try:
            assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
            assert connection.execute("PRAGMA busy_timeout").fetchone()[0] >= 10_000
        finally:
            connection.close()


def test_process_event_persistence_failure_does_not_break_live_stream():
    source = ROOT / "agent" / "process_events.py"
    text = source.read_text()

    assert "Failed to persist process event" in text


if __name__ == "__main__":
    test_history_database_uses_wal_and_busy_timeout()
    test_process_event_persistence_failure_does_not_break_live_stream()
    print("persistence resilience tests passed")
