"""Read-only configuration tools for evidence-backed TeamLens answers."""

from __future__ import annotations

import json
import re
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import Any, Callable

from langchain_core.tools import tool


_PANGU_ENDPOINTS = {
    "alpha": "http://alpha-stage-config-server.momo.com/configs/getConfig",
    "sg": "http://overseas-config-server.momo.com/configs/getConfig",
    "us": "http://useast-config-server.momo.com/configs/getConfig",
}
_IDENTIFIER_RE = re.compile(r"[A-Za-z0-9_.:/-]{1,240}")
_MAX_RESPONSE_BYTES = 1_000_000


def _validate_identifier(value: str, label: str) -> str:
    normalized = (value or "").strip()
    if not _IDENTIFIER_RE.fullmatch(normalized):
        raise ValueError(f"{label} 格式不合法")
    return normalized


def _fetch_pangu_value(endpoint: str, config_key: str, app_key: str) -> Any:
    query = urllib.parse.urlencode({"configKey": config_key})
    request = urllib.request.Request(
        f"{endpoint}?{query}",
        headers={"client-host-name": "127.0.0.1", "appKey": app_key},
        method="GET",
    )
    with urllib.request.urlopen(request, timeout=10) as response:
        payload = response.read(_MAX_RESPONSE_BYTES + 1)
    if len(payload) > _MAX_RESPONSE_BYTES:
        raise ValueError("配置响应超过大小限制")
    body = json.loads(payload.decode("utf-8"))
    if not isinstance(body, dict):
        raise ValueError("配置服务返回格式错误")
    return body.get("value")


def _normalize_value(value: Any) -> Any:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except (json.JSONDecodeError, TypeError):
        return value


def _query_pangu_config(
    config_key: str,
    app_key: str,
    environment: str = "all",
    *,
    fetcher: Callable[[str, str, str], Any] | None = None,
) -> str:
    normalized_key = _validate_identifier(config_key, "config_key")
    normalized_app_key = _validate_identifier(app_key, "app_key")
    normalized_environment = (environment or "all").strip().lower()
    if normalized_environment not in {*_PANGU_ENDPOINTS, "all"}:
        raise ValueError("environment 仅支持 alpha、sg、us 或 all")

    selected = (
        _PANGU_ENDPOINTS
        if normalized_environment == "all"
        else {normalized_environment: _PANGU_ENDPOINTS[normalized_environment]}
    )
    fetch_value = fetcher or _fetch_pangu_value
    results: dict[str, dict[str, Any]] = {}

    def fetch_environment(name: str, endpoint: str) -> tuple[str, dict[str, Any]]:
        try:
            value = fetch_value(endpoint, normalized_key, normalized_app_key)
            found = value not in (None, "")
            return name, {
                "status": "found" if found else "missing",
                "found": found,
                "value": _normalize_value(value) if found else None,
            }
        except Exception as exc:
            return name, {
                "status": "unreachable",
                "found": False,
                "error": f"{type(exc).__name__}: {str(exc)[:240]}",
            }

    with ThreadPoolExecutor(max_workers=len(selected)) as executor:
        futures = {
            executor.submit(fetch_environment, name, endpoint): name
            for name, endpoint in selected.items()
        }
        for future in as_completed(futures):
            name, result = future.result()
            results[name] = result

    ordered_results = {name: results[name] for name in selected}
    found_count = sum(1 for item in ordered_results.values() if item["found"])
    return json.dumps({
        "config_key": normalized_key,
        "app_key": normalized_app_key,
        "found_count": found_count,
        "environments": ordered_results,
    }, ensure_ascii=False, indent=2)


@tool
def query_pangu_config(
    config_key: str,
    app_key: str,
    environment: str = "all",
) -> str:
    """只读查询盘古/CC 配置。

    固定访问内部盘古配置服务并执行 GET，不接受自定义 URL。默认同时查询
    alpha、SG 生产和 US 生产；environment 可指定 alpha、sg、us 或 all。
    app_key 应来自项目 app.yaml；fproject-api 使用
    momo.live.fproject.api.fproject-api。
    """
    return _query_pangu_config(config_key, app_key, environment)


CONFIG_TOOLS = [query_pangu_config]
