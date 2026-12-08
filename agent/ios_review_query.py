"""Created by dev on 2026/09/09.

Constrained MCP query adapter for TeamLens version-log analysis.
"""

import asyncio
import json
from typing import Any, Iterable


# es-query-router routes API request logs to this exact MCP target.
VERSION_LOG_MCP_TOOL = "logsearch__query_logs"
VERSION_LOG_ES_CLUSTER = "Es-bencao"
VERSION_LOG_ES_INDEX = "soulchill-api-log-*"
MAX_QUERY_SIZE = 1_000
MAX_QUERY_CHARS = 100_000
QUERY_TIMEOUT_SECONDS = 90


class VersionLogQueryError(RuntimeError):
    """Raised when the constrained version-log ES query cannot complete."""


def validate_query(query: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(query, dict):
        raise VersionLogQueryError("ES 查询 DSL 格式不正确")
    size = query.get("size", 10)
    if isinstance(size, bool) or not isinstance(size, int) or not 0 <= size <= MAX_QUERY_SIZE:
        raise VersionLogQueryError(f"ES 查询 size 必须在 0 到 {MAX_QUERY_SIZE} 之间")
    if len(json.dumps(query, ensure_ascii=False)) > MAX_QUERY_CHARS:
        raise VersionLogQueryError("ES 查询 DSL 过大")
    return query


def _text_blocks(result: Any) -> Iterable[str]:
    if isinstance(result, str):
        yield result
        return
    if isinstance(result, list):
        for item in result:
            if isinstance(item, dict) and item.get("type") == "text" and isinstance(item.get("text"), str):
                yield item["text"]
        return
    if isinstance(result, dict):
        content = result.get("content")
        if isinstance(content, list):
            yield from _text_blocks(content)
        elif isinstance(result.get("text"), str):
            yield result["text"]


def parse_logsearch_response(result: Any) -> dict[str, Any]:
    for text in _text_blocks(result):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            continue
        if not isinstance(payload, dict):
            continue
        status = payload.get("status_code", 200)
        if isinstance(status, int) and status >= 400:
            raise VersionLogQueryError(f"日志查询服务返回 HTTP {status}")
        body = payload.get("body", payload)
        if isinstance(body, str):
            try:
                body = json.loads(body)
            except json.JSONDecodeError as exc:
                raise VersionLogQueryError("日志查询服务返回了无效 JSON") from exc
        if isinstance(body, dict):
            return body
    raise VersionLogQueryError("日志查询服务未返回可解析结果")


async def query_version_logs(tools: Iterable[Any], query: dict[str, Any]) -> dict[str, Any]:
    validated = validate_query(query)
    tool = next((candidate for candidate in tools if candidate.name == VERSION_LOG_MCP_TOOL), None)
    if tool is None:
        raise VersionLogQueryError("SC Agent 未加载 logsearch ES 查询 MCP")
    try:
        result = await asyncio.wait_for(
            tool.ainvoke({
                "cluster": VERSION_LOG_ES_CLUSTER,
                "index": VERSION_LOG_ES_INDEX,
                "query": validated,
            }),
            timeout=QUERY_TIMEOUT_SECONDS,
        )
    except asyncio.TimeoutError as exc:
        raise VersionLogQueryError("ES 查询超时，请缩小时间范围后重试") from exc
    return parse_logsearch_response(result)
