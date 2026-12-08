"""Regression guards for run-scoped steering and cancellation."""

from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SERVER_SOURCE = (ROOT / "server.py").read_text()


def test_steering_requires_the_active_run_id():
    assert "class SteerRequest(BaseModel):" in SERVER_SOURCE
    assert "run_id: str = Field(min_length=1, max_length=64)" in SERVER_SOURCE
    assert "if req.run_id != current_run_id:" in SERVER_SOURCE
    assert '"code": "stale_run"' in SERVER_SOURCE


def test_cancellation_requires_the_active_run_id():
    assert "class CancelRequest(BaseModel):" in SERVER_SOURCE
    assert "async def cancel_chat(thread_id: str, req: CancelRequest):" in SERVER_SOURCE
    assert "if req.run_id != run_id:" in SERVER_SOURCE
    assert "本次停止请求未执行" in SERVER_SOURCE


def test_new_stream_never_force_cancels_an_active_run():
    active_run_guard = SERVER_SOURCE[
        SERVER_SOURCE.index("existing_task = _running_tasks.get(thread_id)"):
        SERVER_SOURCE.index("queue = asyncio.Queue", SERVER_SOURCE.index(
            "existing_task = _running_tasks.get(thread_id)"
        ))
    ]

    assert '"code": "thread_already_running"' in active_run_guard
    assert "existing_task.cancel()" not in active_run_guard


def test_late_cancellation_cannot_become_a_synthesis_failure():
    assert "if _was_cancelled or _cancelled():" in SERVER_SOURCE
    assert SERVER_SOURCE.count("await _finish_cancelled_response()") >= 2
    assert "if _cancelled():\n            await _finish_cancelled_response()" in SERVER_SOURCE


def test_synthesis_stays_bound_to_the_current_turn_goal():
    assert "本轮原始问题" in SERVER_SOURCE
    assert "不得把其他轮次的问题当成本轮问题" in SERVER_SOURCE
    assert "and not missing_questions" in SERVER_SOURCE


if __name__ == "__main__":
    test_steering_requires_the_active_run_id()
    test_cancellation_requires_the_active_run_id()
    test_new_stream_never_force_cancels_an_active_run()
    test_late_cancellation_cannot_become_a_synthesis_failure()
    test_synthesis_stays_bound_to_the_current_turn_goal()
    print("steering run isolation tests passed")
