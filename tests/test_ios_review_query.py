"""Created by dev on 2026/09/09.

Regression tests for the constrained version-log MCP query adapter.
"""

import asyncio

import pytest

from agent.ios_review_query import (
    VERSION_LOG_ES_CLUSTER,
    VERSION_LOG_ES_INDEX,
    VersionLogQueryError,
    parse_logsearch_response,
    query_version_logs,
    validate_query,
)


class FakeTool:
    name = "logsearch__query_logs"

    def __init__(self):
        self.arguments = None

    async def ainvoke(self, arguments):
        self.arguments = arguments
        return [{
            "type": "text",
            "text": '{"status_code":200,"body":{"hits":{"hits":[]}}}',
        }]


def test_validate_query_caps_result_size():
    assert validate_query({"size": 0}) == {"size": 0}
    assert validate_query({"size": 1_000}) == {"size": 1_000}
    with pytest.raises(VersionLogQueryError, match="size"):
        validate_query({"size": 1_001})


def test_parse_logsearch_response_unwraps_mcp_text_content():
    result = [{
        "type": "text",
        "text": '{"status_code":200,"cluster":"Es-bencao","body":{"took":3}}',
    }]
    assert parse_logsearch_response(result) == {"took": 3}


def test_query_version_logs_uses_skill_selected_target():
    tool = FakeTool()
    result = asyncio.run(query_version_logs([tool], {"size": 0, "query": {"match_all": {}}}))

    assert result == {"hits": {"hits": []}}
    assert tool.arguments == {
        "cluster": VERSION_LOG_ES_CLUSTER,
        "index": VERSION_LOG_ES_INDEX,
        "query": {"size": 0, "query": {"match_all": {}}},
    }


def test_query_version_logs_requires_loaded_mcp():
    with pytest.raises(VersionLogQueryError, match="未加载"):
        asyncio.run(query_version_logs([], {"size": 0}))
