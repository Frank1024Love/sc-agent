"""Focused tests for execution budgets and duplicate suppression."""

import importlib.util
import sys
from pathlib import Path
from unittest.mock import patch

SOURCE = Path(__file__).resolve().parents[1] / "agent" / "execution_budget.py"
SERVER_SOURCE = Path(__file__).resolve().parents[1] / "server.py"
SPEC = importlib.util.spec_from_file_location("execution_budget_under_test", SOURCE)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
sys.modules[SPEC.name] = MODULE
SPEC.loader.exec_module(MODULE)

ExecutionBudget = MODULE.ExecutionBudget
ExecutionLimits = MODULE.ExecutionLimits
adjust_complexity_for_context = MODULE.adjust_complexity_for_context
is_contextual_follow_up = MODULE.is_contextual_follow_up
limits_for_complexity = MODULE.limits_for_complexity


def test_repeated_signature_is_skipped_but_different_args_are_allowed():
    budget = ExecutionBudget(
        "moderate",
        limits=ExecutionLimits(8, 10, 2, 2, 90),
    )

    first = budget.reserve_tool_call("code_search", {"query": "RoomService"})
    second = budget.reserve_tool_call("code_search", {"query": "RoomService"})
    duplicate = budget.reserve_tool_call("code_search", {"query": "RoomService"})
    different = budget.reserve_tool_call("code_search", {"query": "RoomController"})

    assert first.allowed
    assert second.allowed
    assert not duplicate.allowed
    assert different.allowed
    assert budget.tool_calls == 3
    assert budget.skipped_duplicates == 1


def test_total_tool_budget_stops_additional_calls():
    budget = ExecutionBudget(
        "simple",
        limits=ExecutionLimits(4, 2, 2, 2, 45),
    )

    assert budget.reserve_tool_call("list_repos", {}).allowed
    assert budget.reserve_tool_call("code_search", {"query": "room"}).allowed
    denied = budget.reserve_tool_call("code_read", {"path": "room.py"})

    assert not denied.allowed
    assert "预算" in denied.reason
    assert "工具调用预算" in (budget.before_iteration(1) or "")


def test_zero_tool_budget_means_unlimited_calls():
    with patch.dict(MODULE.os.environ, {
        "AGENT_MAX_CALLS_PER_TOOL": "200",
        "AGENT_MAX_SEARCH_CALLS": "200",
    }):
        budget = ExecutionBudget(
            "complex",
            limits=ExecutionLimits(2, 0, 2, 2, 30),
        )

        assert budget.before_iteration(0) is None
        for index in range(100):
            assert budget.reserve_tool_call(
                "code_search", {"query": f"room-{index}"}
            ).allowed

    assert budget.before_iteration(1) is None
    assert "最大分析轮次" in (budget.before_iteration(2) or "")


def test_search_family_has_a_separate_anti_thrashing_guard():
    with patch.dict(MODULE.os.environ, {
        "AGENT_MAX_CALLS_PER_TOOL": "20",
        "AGENT_MAX_SEARCH_CALLS": "3",
    }):
        budget = ExecutionBudget(
            "complex",
            limits=ExecutionLimits(0, 0, 2, 6, 0),
        )
        assert budget.reserve_tool_call("code_search", {"query": "a"}).allowed
        assert budget.reserve_tool_call("cg_search", {"query": "b"}).allowed
        assert budget.reserve_tool_call("list_repos", {"query": "c"}).allowed
        denied = budget.reserve_tool_call("code_search", {"query": "d"})

    assert not denied.allowed
    assert "搜索类工具" in denied.reason


def test_zero_iteration_and_time_limits_mean_evidence_driven_execution():
    now = [0.0]
    budget = ExecutionBudget(
        "complex",
        limits=ExecutionLimits(0, 0, 2, 4, 0),
        clock=lambda: now[0],
    )
    now[0] = 10_000.0

    assert budget.before_iteration(10_000) is None
    assert budget.snapshot()["limits"]["max_iterations"] == 0
    assert budget.snapshot()["limits"]["max_seconds"] == 0


def test_all_tool_backed_tiers_have_no_fixed_budget_by_default():
    env_names = {
        f"AGENT_MAX_{kind}_{tier}"
        for kind in ("ITERATIONS", "TOOL_CALLS", "EXECUTION_SECONDS")
        for tier in ("SIMPLE", "MODERATE", "COMPLEX")
    }
    env_names.add("AGENT_MAX_NO_PROGRESS_ROUNDS")
    env_names.update({
        f"AGENT_MAX_NO_PROGRESS_ROUNDS_{tier}"
        for tier in ("SIMPLE", "MODERATE", "COMPLEX")
    })

    with patch.dict(MODULE.os.environ, {name: "" for name in env_names}, clear=False):
        for tier in ("simple", "moderate", "complex"):
            limits = limits_for_complexity(tier)
            assert limits.max_iterations == 0
            assert limits.max_tool_calls == 0
            assert limits.max_seconds == 0
            assert limits.max_no_progress_rounds == {
                "simple": 4, "moderate": 5, "complex": 6,
            }[tier]


def test_no_progress_rounds_trigger_early_summary():
    budget = ExecutionBudget(
        "moderate",
        limits=ExecutionLimits(8, 10, 2, 2, 90),
    )
    decision = budget.reserve_tool_call("code_search", {"query": "missing"})

    budget.record_batch_results([(decision.signature, "not found", False)])
    assert budget.before_iteration(1) is None
    budget.record_batch_results([(decision.signature, "not found", False)])

    assert "没有发现新信息" in (budget.before_iteration(2) or "")


def test_same_result_from_different_queries_does_not_fake_progress():
    budget = ExecutionBudget(
        "moderate",
        limits=ExecutionLimits(8, 10, 2, 2, 90),
    )
    first = budget.reserve_tool_call("code_search", {"query": "RoomService"})
    budget.record_batch_results([(first.signature, "same code result", True)])
    second = budget.reserve_tool_call("cg_search", {"keyword": "RoomService"})
    budget.record_batch_results([(second.signature, "  SAME   code result  ", True)])

    assert budget.no_progress_rounds == 1


def test_time_budget_uses_injected_clock():
    now = [10.0]
    budget = ExecutionBudget(
        "simple",
        limits=ExecutionLimits(4, 6, 2, 2, 5),
        clock=lambda: now[0],
    )
    now[0] = 16.0

    assert "时间预算" in (budget.before_iteration(1) or "")


def test_tool_follow_up_gets_moderate_budget_floor():
    assert adjust_complexity_for_context(
        "simple",
        intent="knowledge_query",
        message="现在有哪些游戏在游戏中心展示",
        previous_user_message="游戏中心入口的展示逻辑是什么？",
    ) == "moderate"
    assert adjust_complexity_for_context(
        "simple",
        intent=None,
        message="换成土耳其呢？",
        previous_user_message="阿语区的展示逻辑是什么？",
    ) == "moderate"
    assert adjust_complexity_for_context(
        "trivial",
        intent=None,
        message="谢谢",
        previous_user_message="阿语区的展示逻辑是什么？",
    ) == "trivial"
    assert adjust_complexity_for_context(
        "trivial",
        intent="knowledge_query",
        message="你好，简单介绍一下你自己。",
        previous_user_message="",
    ) == "trivial"
    assert adjust_complexity_for_context(
        "simple",
        intent="knowledge_query",
        message="production_mode 配置值是多少",
        previous_user_message="阿语区的展示逻辑是什么？",
    ) == "moderate"
    assert adjust_complexity_for_context(
        "simple",
        intent=None,
        message="现在几点？",
        previous_user_message="阿语区的展示逻辑是什么？",
    ) == "simple"


def test_deictic_visual_follow_ups_are_recognized():
    follow_ups = (
        "这里的 task center 是服务端下发的吗？",
        "这里对应哪个页面？",
        "上图里的按钮跳到哪里？",
        "刚才那张图对应哪个仓库？",
    )

    assert all(is_contextual_follow_up(message) for message in follow_ups)


def test_steering_guarantees_one_bounded_execution_reserve():
    now = [0.0]
    budget = ExecutionBudget(
        "simple",
        limits=ExecutionLimits(4, 6, 2, 2, 45),
        clock=lambda: now[0],
    )
    for iteration in range(3):
        assert budget.before_iteration(iteration) is None
    for index in range(5):
        assert budget.reserve_tool_call("code_search", {"query": str(index)}).allowed
    now[0] = 44.0

    budget.note_steering()
    snapshot = budget.snapshot()

    assert snapshot["limits"]["max_iterations"] == 5
    assert snapshot["limits"]["max_tool_calls"] == 8
    assert snapshot["limits"]["max_seconds"] == 74
    assert snapshot["steering_extensions"] == 1
    assert budget.before_iteration(3) is None
    assert budget.before_iteration(4) is None
    assert "最大分析轮次" in (budget.before_iteration(5) or "")

    budget.note_steering()
    assert budget.snapshot()["limits"] == snapshot["limits"]


def test_steering_adds_a_hard_cap_to_an_unlimited_run():
    now = [10.0]
    budget = ExecutionBudget(
        "moderate",
        limits=ExecutionLimits(0, 0, 2, 12, 0),
        clock=lambda: now[0],
    )
    for iteration in range(3):
        assert budget.before_iteration(iteration) is None
    for index in range(5):
        assert budget.reserve_tool_call(
            "code_search", {"query": f"before-steer-{index}"}
        ).allowed
    now[0] = 20.0

    budget.note_steering()

    assert budget.snapshot()["limits"] == {
        "max_iterations": 11,
        "max_tool_calls": 29,
        "max_same_signature": 2,
        "max_no_progress_rounds": 12,
        "max_seconds": 130,
        "max_calls_per_tool": 56,
        "max_search_calls": 32,
    }


def test_server_integrates_budget_steering_and_run_safe_cleanup():
    source = SERVER_SOURCE.read_text()

    assert "execution_budget = ExecutionBudget(complexity)" in source
    assert '@app.post("/chat/steer/{thread_id}"' in source
    assert "steering_messages = _drain_steering_messages()" in source
    assert "if _running_run_ids.get(thread_id) == run_id:" in source
    assert "if _running_run_ids.get(tid) != completed_run_id:" in source


if __name__ == "__main__":
    test_repeated_signature_is_skipped_but_different_args_are_allowed()
    test_total_tool_budget_stops_additional_calls()
    test_zero_tool_budget_means_unlimited_calls()
    test_search_family_has_a_separate_anti_thrashing_guard()
    test_zero_iteration_and_time_limits_mean_evidence_driven_execution()
    test_all_tool_backed_tiers_have_no_fixed_budget_by_default()
    test_no_progress_rounds_trigger_early_summary()
    test_same_result_from_different_queries_does_not_fake_progress()
    test_time_budget_uses_injected_clock()
    test_tool_follow_up_gets_moderate_budget_floor()
    test_deictic_visual_follow_ups_are_recognized()
    test_steering_guarantees_one_bounded_execution_reserve()
    test_steering_adds_a_hard_cap_to_an_unlimited_run()
    test_server_integrates_budget_steering_and_run_safe_cleanup()
    print("execution budget tests passed")
