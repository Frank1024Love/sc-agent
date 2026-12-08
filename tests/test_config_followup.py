"""Regression tests for deterministic config evidence follow-ups."""

from agent.config_followup import (
    discover_config_followups,
    render_config_value_bindings,
    unresolved_config_dependencies,
)
from agent.retrieval import RetrievalPlan, RetrievalSession


def _session() -> RetrievalSession:
    return RetrievalSession(RetrievalPlan(
        intent="knowledge_query",
        goal="查询区域排序配置",
        sub_questions=("排序规则是什么？",),
        expected_sources=("code", "config"),
    ))


def test_code_config_keys_become_exact_pangu_calls():
    session = _session()
    session.record_tool_result(
        "code_search",
        {"repo_name": "fproject-api", "keyword": "planet"},
        "util_cc->getJsonConfig('SC_API.planet_feed_show', '[]')\n"
        "util_cc->get('SC_API.plant_user_area_conf', '')",
        success=True,
    )

    followups = discover_config_followups(session)

    assert followups == (
        {
            "config_key": "SC_API.planet_feed_show",
            "app_key": "momo.live.fproject.api.fproject-api",
            "environment": "all",
        },
        {
            "config_key": "SC_API.plant_user_area_conf",
            "app_key": "momo.live.fproject.api.fproject-api",
            "environment": "all",
        },
    )


def test_already_queried_keys_are_not_repeated():
    session = _session()
    session.record_tool_result(
        "code_search",
        {"repo_name": "fproject-api"},
        "SC_API.planet_feed_show",
        success=True,
    )
    session.record_tool_result(
        "query_pangu_config",
        {
            "config_key": "SC_API.planet_feed_show",
            "app_key": "momo.live.fproject.api.fproject-api",
            "environment": "all",
        },
        '{"found_count":1,"environments":{"sg":{"status":"found","found":true,"value":7}}}',
        success=True,
    )

    assert discover_config_followups(session) == ()


def test_config_is_discovered_even_when_request_plan_missed_config_source():
    session = RetrievalSession(RetrievalPlan(
        intent="code_query",
        goal="分析排序代码",
        sub_questions=("排序规则是什么？",),
        expected_sources=("code",),
    ))
    session.record_tool_result(
        "code_read",
        {"repo_name": "fproject-api", "file_path": "room.php"},
        "util_cc->get('SC_API.room_order', 'latest')",
        success=True,
    )

    assert discover_config_followups(session)[0]["config_key"] == "SC_API.room_order"


def test_config_value_binding_distinguishes_found_missing_and_unreachable():
    session = _session()
    session.record_tool_result(
        "code_read",
        {"repo_name": "fproject-api", "file_path": "room.php"},
        "util_cc->get('SC_API.room_order', 'latest')",
        success=True,
    )
    assert unresolved_config_dependencies(session)

    session.record_tool_result(
        "query_pangu_config",
        {
            "config_key": "SC_API.room_order",
            "app_key": "momo.live.fproject.api.fproject-api",
            "environment": "all",
        },
        '{"found_count":1,"environments":{'
        '"alpha":{"status":"missing","found":false,"value":null},'
        '"sg":{"status":"found","found":true,"value":"recommend"},'
        '"us":{"status":"unreachable","found":false,"error":"timeout"}}}',
        success=True,
    )

    binding = render_config_value_bindings(session)
    assert unresolved_config_dependencies(session) == ()
    assert 'env=sg | 实际配置值="recommend"' in binding
    assert "env=alpha | 配置服务确认未设置" in binding
    assert "env=us | 配置服务不可达" in binding


def test_explicit_config_request_ignores_unrelated_keys_in_same_file():
    session = RetrievalSession(RetrievalPlan(
        intent="code_query",
        goal="查询 SC_API.video_live_config 的实际值并代入代码",
        sub_questions=("配置如何生效？",),
        expected_sources=("code", "config"),
    ))
    session.record_tool_result(
        "smart_code_read",
        {"repo_name": "fproject-api", "file_path": "ccitem.php"},
        "SC_API.video_live_config\nSC_API.salary.cash.write.to.goback",
        success=True,
    )

    followups = discover_config_followups(session)

    assert [item["config_key"] for item in followups] == [
        "SC_API.video_live_config",
    ]


def test_unknown_repo_without_appkey_does_not_guess():
    session = _session()
    session.record_tool_result(
        "code_search",
        {"repo_name": "unknown-service"},
        "SC_API.some_switch",
        success=True,
    )

    assert discover_config_followups(session) == ()


if __name__ == "__main__":
    test_code_config_keys_become_exact_pangu_calls()
    test_already_queried_keys_are_not_repeated()
    test_config_is_discovered_even_when_request_plan_missed_config_source()
    test_config_value_binding_distinguishes_found_missing_and_unreachable()
    test_explicit_config_request_ignores_unrelated_keys_in_same_file()
    test_unknown_repo_without_appkey_does_not_guess()
    print("config follow-up tests passed")
