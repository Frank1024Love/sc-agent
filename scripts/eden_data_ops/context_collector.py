"""Change context collector for data anomaly root-cause analysis.

Collects three types of context for the LLM:
  1. Service change events (deployments) — via Hubble MCP
  2. Recent alerts — via Hubble MCP
  3. Pangu/CC config changes — via Pangu API directly
"""

from __future__ import annotations

import json
import logging
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import requests

logger = logging.getLogger(__name__)

HUBBLE_MCP_URL = "https://hubble-mcp.wemomo.com/mcp"
HUBBLE_API_KEY = "b5299cf0eb22392e"
PANGU_API_TPL = "http://{cluster}-api-pangu.momo.com/config/getPagePublishConfigsByParam"
HTTP_TIMEOUT = 15


@dataclass
class ChangeContext:
    deployments: list[dict]
    config_changes: list[dict]
    alerts: list[dict]
    raw_text: str

    @property
    def is_empty(self) -> bool:
        return not (self.deployments or self.config_changes or self.alerts)


def _hubble_call(tool_name: str, arguments: dict) -> Any:
    """Call a Hubble MCP tool via JSON-RPC."""
    payload = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
        "id": 1,
    }
    headers = {
        "Content-Type": "application/json",
        "HUBBLE-API-KEY": HUBBLE_API_KEY,
    }
    try:
        resp = requests.post(HUBBLE_MCP_URL, json=payload, headers=headers, timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        result = body.get("result", {})
        for item in result.get("content", []):
            if item.get("type") == "text":
                text = item["text"]
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        return None
    except Exception as e:
        logger.warning("Hubble call %s failed: %s", tool_name, e)
        return None


def _query_change_events_single(appkey: str, env: str, start_ms: int, end_ms: int) -> list[dict]:
    """Query Hubble change events for a single appKey."""
    data = _hubble_call("hubble_tool_list_service_change_event", {
        "appKey": appkey, "env": env, "startTime": start_ms, "endTime": end_ms,
    })
    if isinstance(data, list):
        for e in data:
            e["_appKey"] = appkey
        return data
    return []


def _query_alerts_single(appkey: str, start_ms: int, end_ms: int) -> list[dict]:
    """Query Hubble alerts for a single appKey."""
    data = _hubble_call("hubble_tool_list_alarm", {
        "appKey": appkey, "startTime": start_ms, "endTime": end_ms, "limit": 10,
    })
    if isinstance(data, dict):
        for a in data.get("data", []):
            a["_appKey"] = appkey
        return data.get("data", [])
    return []


def _query_pangu_single(appkey: str, cluster: str, limit: int = 30) -> list[dict]:
    """Query Pangu config history for a single appKey."""
    url = PANGU_API_TPL.format(cluster=cluster)
    params = {"appKey": appkey, "cluster": cluster, "limit": limit}
    try:
        resp = requests.post(f"{url}?{urlencode(params)}", timeout=HTTP_TIMEOUT)
        resp.raise_for_status()
        body = resp.json()
        if body.get("ec") == 200:
            result = body.get("result", {})
            records = result.get("result", [])
            for r in records:
                r["_appKey"] = appkey
            return records
    except Exception as e:
        logger.warning("Pangu config history query failed for %s: %s", appkey, e)
    return []


def _filter_recent_pangu(changes: list[dict], hours: int) -> list[dict]:
    """Keep only config changes within the time window."""
    cutoff_ms = (time.time() - hours * 3600) * 1000
    recent = []
    for c in changes:
        modified = c.get("modified")
        if modified is not None:
            try:
                ts = float(modified)
                if ts > cutoff_ms:
                    recent.append(c)
            except (ValueError, TypeError):
                recent.append(c)
    return recent


def _format_context(
    deployments: list[dict],
    config_changes: list[dict],
    alerts: list[dict],
) -> str:
    """Format all context into a compact text for LLM prompt."""
    parts = []

    if deployments:
        parts.append(f"## 近期发布/变更事件（{len(deployments)}条）")
        for e in deployments[:20]:
            appkey = e.get("_appKey", "")
            event_type = e.get("eventType", "UNKNOWN")
            desc = e.get("description", "")[:120]
            env = e.get("env", "")
            parts.append(f"- [{event_type}] {appkey} ({env}): {desc}")
        parts.append("")

    if config_changes:
        parts.append(f"## 近期盘古配置变更（{len(config_changes)}条）")
        for c in config_changes[:20]:
            appkey = c.get("_appKey", "")
            key = c.get("configKey", "")
            who = c.get("momoName", c.get("momoId", "unknown"))
            modified = c.get("modified", "")
            if isinstance(modified, (int, float)):
                try:
                    modified = datetime.fromtimestamp(modified / 1000).strftime("%m-%d %H:%M")
                except Exception:
                    modified = str(modified)
            value = str(c.get("configValue", ""))
            if len(value) > 100:
                value = value[:100] + "..."
            parts.append(f"- {key} by {who} @ {modified} (appKey={appkey})")
            parts.append(f"  值: {value}")
        parts.append("")

    if alerts:
        parts.append(f"## 近期报警（{len(alerts)}条）")
        for a in alerts[:15]:
            appkey = a.get("_appKey", "")
            level = a.get("level", "")
            msg = a.get("message", "")[:100]
            source = a.get("source", "")
            env = a.get("env", "")
            parts.append(f"- [{level}] {appkey} ({env}, {source}): {msg}")
        parts.append("")

    if not parts:
        return ""

    return "\n".join(parts)


def collect_context(cfg: dict | None = None) -> ChangeContext:
    """Collect recent change context from Hubble and Pangu.

    Args:
        cfg: config dict containing 'context' section with appkeys, env, hours etc.
    """
    if cfg is None:
        cfg = {}

    ctx_cfg = cfg.get("context", {})
    if not ctx_cfg.get("enabled", True):
        return ChangeContext(deployments=[], config_changes=[], alerts=[], raw_text="")

    appkeys = ctx_cfg.get("appkeys", [])
    env = ctx_cfg.get("env", "AWS")
    hours = ctx_cfg.get("hours", 48)
    pangu_cluster = ctx_cfg.get("pangu_cluster", "overseas")
    pangu_appkeys = ctx_cfg.get("pangu_appkeys", ["momo.live.fproject.api.fproject-api"])

    if not appkeys:
        logger.info("No appkeys configured for context collection, skipping")
        return ChangeContext(deployments=[], config_changes=[], alerts=[], raw_text="")

    logger.info("Collecting change context (parallel): %d appkeys, %dh window", len(appkeys), hours)

    now_ms = int(time.time() * 1000)
    start_ms = now_ms - hours * 3600 * 1000

    deployments: list[dict] = []
    alerts: list[dict] = []
    config_changes: list[dict] = []

    with ThreadPoolExecutor(max_workers=8) as pool:
        dep_futures = {pool.submit(_query_change_events_single, ak, env, start_ms, now_ms): ak for ak in appkeys}
        alert_futures = {pool.submit(_query_alerts_single, ak, start_ms, now_ms): ak for ak in appkeys}
        pangu_futures = {pool.submit(_query_pangu_single, ak, pangu_cluster): ak for ak in pangu_appkeys}

        for f in as_completed(dep_futures):
            deployments.extend(f.result())
        for f in as_completed(alert_futures):
            alerts.extend(f.result())
        for f in as_completed(pangu_futures):
            config_changes.extend(f.result())

    config_changes = _filter_recent_pangu(config_changes, hours)
    logger.info("  Found %d change events, %d alerts, %d config changes",
                len(deployments), len(alerts), len(config_changes))

    raw_text = _format_context(deployments, config_changes, alerts)

    return ChangeContext(
        deployments=deployments,
        config_changes=config_changes,
        alerts=alerts,
        raw_text=raw_text,
    )
