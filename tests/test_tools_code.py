"""Focused tests for local repository resolution and self-repo safety."""

import json
import sys
from types import ModuleType


class _ToolWrapper:
    def __init__(self, function):
        self.function = function

    def invoke(self, payload):
        return self.function(**payload)


langchain_core = sys.modules.setdefault("langchain_core", ModuleType("langchain_core"))
langchain_tools = sys.modules.setdefault(
    "langchain_core.tools", ModuleType("langchain_core.tools"),
)
if not hasattr(langchain_tools, "tool"):
    langchain_tools.tool = _ToolWrapper

from agent import tools_code


def test_self_repo_alias_resolves_to_current_checkout():
    tools_code._repo_path_cache.clear()

    assert tools_code._get_repo_path("sc-agent") == tools_code.PROJECT_ROOT
    assert (
        tools_code._get_repo_path("live/soulchill/sc-agent")
        == tools_code.PROJECT_ROOT
    )


def test_self_repo_search_finds_health_route():
    result = tools_code.code_search.invoke({
        "repo_name": "sc-agent",
        "keyword": "/health",
        "file_pattern": "*.py",
    })

    assert "server.py" in result


def test_self_repo_pull_never_switches_or_updates_running_checkout():
    calls = []
    original_run_git = tools_code._run_git

    def fake_run_git(_cwd, args, timeout=30):
        calls.append((args, timeout))
        if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return True, "main"
        if args == ["rev-parse", "--short", "HEAD"]:
            return True, "abc1234"
        if args == ["log", "--oneline", "-3"]:
            return True, "abc1234 current"
        if args == ["status", "--short"]:
            return True, ""
        raise AssertionError(f"unexpected git call: {args}")

    try:
        tools_code._run_git = fake_run_git
        status = tools_code.repo_pull.invoke({
            "repo_name": "sc-agent",
            "env": "test",
            "update": False,
        })
        refused = tools_code.repo_pull.invoke({
            "repo_name": "sc-agent",
            "env": "test",
            "update": True,
        })
    finally:
        tools_code._run_git = original_run_git

    assert "只读映射" in status
    assert "拒绝刷新当前运行仓库" in refused
    assert not any(args and args[0] in {"checkout", "fetch", "reset"} for args, _ in calls)


def test_code_tools_refuse_sensitive_repository_files():
    for file_path in (".env", ".env.alpha", "tls/private.key", "credentials.json"):
        assert tools_code._is_sensitive_repo_path(file_path)
        result = tools_code.code_read.invoke({
            "repo_name": "sc-agent",
            "file_path": file_path,
        })
        assert result == f"拒绝读取敏感文件: {file_path}"
    assert tools_code.code_search.invoke({
        "repo_name": "sc-agent",
        "keyword": "token",
        "file_pattern": ".env*",
    }) == "拒绝搜索敏感文件类型: .env*"
    assert tools_code.code_read.invoke({
        "repo_name": "sc-agent",
        "file_path": "../../outside.txt",
    }) == "拒绝读取仓库外路径: ../../outside.txt"


def test_get_branch_returns_candidates_with_fallback():
    assert tools_code._get_branch("room-web", "online") == ["master"]
    assert tools_code._get_branch("fproject-api", "test") == ["alpha"]
    assert tools_code._get_branch("soulchill-activity", "test") == ["dev", "master"]
    assert (
        tools_code._get_branch("fe-fproject/soulchill-activity", "test")
        == ["dev", "master"]
    )
    assert tools_code._get_branch("no-such-repo", "test") == ["dev"]


def test_resolve_existing_branch_prefers_priority_then_fallback():
    existing = {"refs/heads/master"}

    def fake_run_git(_cwd, args, timeout=30):
        if args[:3] == ["show-ref", "--verify", "--quiet"]:
            return args[3] in existing, ""
        raise AssertionError(f"unexpected git call: {args}")

    original_run_git = tools_code._run_git
    tools_code._run_git = fake_run_git
    try:
        assert tools_code._resolve_existing_branch("/tmp/x", ["dev", "master"]) == "master"
        existing.add("refs/remotes/origin/dev")
        assert tools_code._resolve_existing_branch("/tmp/x", ["dev", "master"]) == "dev"
        existing.clear()
        assert tools_code._resolve_existing_branch("/tmp/x", ["dev", "master"]) == "dev"
    finally:
        tools_code._run_git = original_run_git


def test_repo_pull_fast_mode_falls_back_to_master_when_dev_missing(tmp_path):
    repo = tmp_path / "soulchill-activity"
    (repo / ".git").mkdir(parents=True)
    tools_code._repo_path_cache["soulchill-activity"] = str(repo)

    checkout_targets = []

    def fake_run_git(_cwd, args, timeout=30):
        if args == ["rev-parse", "--abbrev-ref", "HEAD"]:
            return True, "feature/xyz"
        if args[:3] == ["show-ref", "--verify", "--quiet"]:
            return args[3] == "refs/heads/master", ""
        if args[:1] == ["checkout"]:
            checkout_targets.append(args[1])
            return True, ""
        if args == ["rev-parse", "--short", "HEAD"]:
            return True, "abc1234"
        if args == ["log", "--oneline", "-3"]:
            return True, "abc1234 current"
        if args == ["status", "--short"]:
            return True, ""
        raise AssertionError(f"unexpected git call: {args}")

    original_run_git = tools_code._run_git
    tools_code._run_git = fake_run_git
    try:
        result = tools_code.repo_pull.invoke({
            "repo_name": "soulchill-activity",
            "env": "test",
            "update": False,
        })
    finally:
        tools_code._run_git = original_run_git
        tools_code._repo_path_cache.pop("soulchill-activity", None)

    assert checkout_targets == ["master"]
    assert "已切换到本地分支 master" in result


def test_inspect_frontend_page_returns_only_repository_derived_fep_urls(tmp_path):
    repo = tmp_path / "fe-fproject" / "activity" / "newyear"
    (repo / "src/pages/index/view").mkdir(parents=True)
    (repo / "src/pages/index/view/Home.vue").write_text("<template />")
    (repo / "config.json").write_text('{"bid": 1006405}')
    (repo / "package.json").write_text('{"name": "2026newyear"}')
    tools_code._repo_path_cache["test-newyear"] = str(repo)

    original_preview_availability = tools_code._preview_availability
    tools_code._preview_availability = lambda _url: True
    try:
        result = json.loads(tools_code.inspect_frontend_page.invoke({
            "repo_name": "test-newyear",
            "page": "index",
        }))
    finally:
        tools_code._preview_availability = original_preview_availability

    assert result["ok"] is True
    assert result["source_path"] == "src/pages/index/view/Home.vue"
    assert result["device"] == "mobile"
    assert len(result["environments"]) == 1
    assert result["environments"][0]["available"] is True
    assert result["environments"][0]["environment"] == "stage"
    assert result["environments"][0]["url"].startswith("https://fproject.immomo.com/fep/momo/")
    assert "_bid=1006405" in result["environments"][0]["url"]


def test_inspect_frontend_page_rejects_retired_first_recharge_popup(tmp_path):
    repo = tmp_path / "fe-fproject" / "soulchill-beta-projects" / "first-recharge"
    (repo / "src/pages/monthFirstRechargeHalfPopup").mkdir(parents=True)
    (repo / "src/pages/monthFirstRechargeHalfPopup/App.vue").write_text("<template />")
    tools_code._repo_path_cache["test-first-recharge"] = str(repo)

    try:
        result = json.loads(tools_code.inspect_frontend_page.invoke({
            "repo_name": "test-first-recharge",
            "page": "monthFirstRechargeHalfPopup",
        }))
    finally:
        tools_code._repo_path_cache.pop("test-first-recharge", None)

    assert result["ok"] is False
    assert result["reason"] == "deprecated_page"
    assert result["replacement_repo"].endswith("/first-charge-guidance")
    assert result["replacement_page"] == "firstDraw"


if __name__ == "__main__":
    import tempfile
    import pathlib

    test_self_repo_alias_resolves_to_current_checkout()
    test_self_repo_search_finds_health_route()
    test_self_repo_pull_never_switches_or_updates_running_checkout()
    test_code_tools_refuse_sensitive_repository_files()
    test_get_branch_returns_candidates_with_fallback()
    test_resolve_existing_branch_prefers_priority_then_fallback()
    with tempfile.TemporaryDirectory() as tmp:
        test_repo_pull_fast_mode_falls_back_to_master_when_dev_missing(pathlib.Path(tmp))
    print("code tool tests passed")
