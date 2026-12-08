"""Focused tests for the fixed-endpoint read-only Pangu tool."""

import importlib.util
import json
import sys
from pathlib import Path
from types import ModuleType


langchain_core = sys.modules.setdefault("langchain_core", ModuleType("langchain_core"))
langchain_tools = sys.modules.setdefault(
    "langchain_core.tools", ModuleType("langchain_core.tools"),
)
if not hasattr(langchain_tools, "tool"):
    langchain_tools.tool = lambda function: function

SOURCE = Path(__file__).resolve().parents[1] / "agent" / "tools_config.py"
SPEC = importlib.util.spec_from_file_location("tools_config_under_test", SOURCE)
assert SPEC and SPEC.loader
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)


def test_query_returns_environment_specific_values_and_found_count():
    def fetcher(endpoint, _config_key, _app_key):
        if "overseas" in endpoint:
            return '{"order":["recommend","latest"]}'
        if "useast" in endpoint:
            raise TimeoutError("unavailable")
        return None

    result = json.loads(MODULE._query_pangu_config(
        "SC_API.live_video_order",
        "momo.live.fproject.api.fproject-api",
        fetcher=fetcher,
    ))

    assert result["found_count"] == 1
    assert result["environments"]["alpha"]["status"] == "missing"
    assert result["environments"]["sg"]["value"]["order"] == ["recommend", "latest"]
    assert result["environments"]["us"]["status"] == "unreachable"


def test_query_rejects_custom_environment_or_unsafe_identifiers():
    for args in (
        ("SC_API.key", "valid.app", "custom"),
        ("SC_API.key; rm -rf", "valid.app", "all"),
    ):
        try:
            MODULE._query_pangu_config(*args, fetcher=lambda *_: None)
        except ValueError:
            continue
        raise AssertionError(f"expected ValueError for {args}")


if __name__ == "__main__":
    test_query_returns_environment_specific_values_and_found_count()
    test_query_rejects_custom_environment_or_unsafe_identifiers()
    print("config tool tests passed")
