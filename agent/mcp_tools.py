"""MCP Server 连接管理 — 通过 langchain-mcp-adapters 接入外部 MCP 工具。

支持启动时加载 + 定期自动刷新 + 手动触发刷新。
"""

import asyncio
import logging
import os
import re
import time
from typing import Dict, List, Optional

from langchain_core.tools import BaseTool
from agent.internal_mcp import INTERNAL_SERVERS

logger = logging.getLogger(__name__)

MCP_REFRESH_INTERVAL_S = int(os.getenv("MCP_REFRESH_INTERVAL_S", "300"))

MCP_SERVERS_CONFIG: Dict[str, dict] = {}

# Memforge
_memforge_url = os.getenv("MEMFORGE_MCP_URL", "")
_memforge_token = os.getenv("MEMFORGE_TOKEN", "")
if _memforge_url and _memforge_token:
    MCP_SERVERS_CONFIG["memforge"] = {
        "url": _memforge_url,
        "transport": "streamable_http",
        "headers": {"Authorization": f"Bearer {_memforge_token}"},
    }

# TeamLens
_teamlens_url = os.getenv("TEAMLENS_MCP_URL", "")
_teamlens_token = os.getenv("TEAMLENS_TOKEN", "")
if _teamlens_url and _teamlens_token:
    MCP_SERVERS_CONFIG["teamlens"] = {
        "url": _teamlens_url,
        "transport": "streamable_http",
        "headers": {"Authorization": f"Bearer {_teamlens_token}"},
    }

# logsearch 日志查询
_logsearch_url = os.getenv("LOGSEARCH_MCP_URL", "")
_logsearch_token = os.getenv("LOGSEARCH_TOKEN", "")
if _logsearch_url and _logsearch_token:
    MCP_SERVERS_CONFIG["logsearch"] = {
        "url": _logsearch_url,
        "transport": "streamable_http",
        "headers": {"AI-Task-LLM-User-Token": _logsearch_token},
    }

_sc_mcp_url = os.getenv("SC_MCP_URL", "")
if _sc_mcp_url and _logsearch_token:
    MCP_SERVERS_CONFIG["sc-mcp"] = {
        "url": _sc_mcp_url,
        "transport": "streamable_http",
        "headers": {"AI-Task-LLM-User-Token": _logsearch_token},
    }

# 钉钉文档/表格：只读文档数据
# DingTalk doc/sheet MCP gateways embed the credential in the URL query
# string, so no auth header is forwarded.
_dingtalk_docs_url = os.getenv("DINGTALK_DOCS_MCP_URL", "")
if _dingtalk_docs_url:
    MCP_SERVERS_CONFIG["dingtalk_docs"] = {
        "url": _dingtalk_docs_url,
        "transport": "streamable_http",
    }

_dingtalk_sheets_url = os.getenv("DINGTALK_SHEETS_MCP_URL", "")
if _dingtalk_sheets_url:
    MCP_SERVERS_CONFIG["dingtalk_sheets"] = {
        "url": _dingtalk_sheets_url,
        "transport": "streamable_http",
    }


class MCPToolManager:
    """管理 MCP Server 连接和工具获取的单例。支持热加载。"""

    def __init__(self):
        self._client = None
        self._tools: List[BaseTool] = []
        self._lock = asyncio.Lock()
        self._last_refresh: float = 0
        self._refresh_task: Optional[asyncio.Task] = None
        self._tool_fingerprint: str = ""
        self._server_tools: Dict[str, List[BaseTool]] = {}
        self._server_status: Dict[str, dict] = {}

    @staticmethod
    def _compute_fingerprint(tools: List[BaseTool]) -> str:
        names = sorted(t.name for t in tools)
        return ",".join(names)

    async def _load_server(self, client, server_name: str) -> List[BaseTool]:
        try:
            tools = await asyncio.wait_for(
                client.get_tools(server_name=server_name), timeout=30,
            )
            if server_name in INTERNAL_SERVERS:
                prefix, reviewed_names = INTERNAL_SERVERS[server_name]
                approved = []
                for tool in tools:
                    remote_name = tool.name
                    if remote_name not in reviewed_names:
                        logger.warning("Skipping unreviewed MCP tool: %s/%s", server_name, remote_name)
                        continue
                    tool.name = f"{prefix}__{remote_name}"
                    tool.description = f"[{server_name}] " + (tool.description or "")
                    for name in sorted(reviewed_names, key=len, reverse=True):
                        # Remote descriptions refer to sibling tools without a namespace.
                        tool.description = re.sub(
                            rf"(?<![\w]){re.escape(name)}(?![\w])",
                            f"{prefix}__{name}", tool.description,
                        )
                    tool.metadata = {
                        **(tool.metadata or {}), "mcp_server": server_name,
                        "remote_tool_name": remote_name, "side_effect": "read",
                    }
                    approved.append(tool)
                tools = approved
            self._server_tools[server_name] = tools
            self._server_status[server_name] = {"status": "connected", "tools_count": len(tools)}
            return tools
        except Exception as exc:
            # Transport boundary: isolate outages and keep last known tools per
            # server. Exception text can contain request headers, so log type only.
            cached = self._server_tools.get(server_name, [])
            logger.warning("MCP server %s unavailable (%s); keeping %d tools",
                           server_name, type(exc).__name__, len(cached))
            self._server_status[server_name] = {
                "status": "stale" if cached else "error",
                "error": type(exc).__name__, "tools_count": len(cached),
            }
            return cached

    async def _load_tools(self, client) -> List[BaseTool]:
        batches = await asyncio.gather(*(
            self._load_server(client, name) for name in MCP_SERVERS_CONFIG
        ))
        return [tool for batch in batches for tool in batch]

    async def connect(self) -> List[BaseTool]:
        if not MCP_SERVERS_CONFIG:
            logger.info("No MCP servers configured, skipping MCP connection")
            return []

        async with self._lock:
            try:
                from langchain_mcp_adapters.client import MultiServerMCPClient

                self._client = MultiServerMCPClient(MCP_SERVERS_CONFIG)
                self._tools = await self._load_tools(self._client)
                self._tool_fingerprint = self._compute_fingerprint(self._tools)
                self._last_refresh = time.time()
                server_names = list(MCP_SERVERS_CONFIG.keys())
                logger.info(
                    "Connected to MCP servers: %s, loaded %d tools",
                    server_names,
                    len(self._tools),
                )
                return self._tools
            except Exception as e:
                logger.warning("Failed to connect to MCP servers: %s", type(e).__name__)
                self._tools = []
                return []

    async def refresh(self) -> Dict:
        """重新连接 MCP 并刷新工具列表。返回变更摘要。"""
        if not MCP_SERVERS_CONFIG:
            return {"status": "skipped", "reason": "no MCP servers configured"}

        old_names = {t.name for t in self._tools}
        old_fingerprint = self._tool_fingerprint

        async with self._lock:
            old_client = self._client
            try:
                from langchain_mcp_adapters.client import MultiServerMCPClient

                new_client = MultiServerMCPClient(MCP_SERVERS_CONFIG)
                new_tools = await self._load_tools(new_client)
                new_fingerprint = self._compute_fingerprint(new_tools)

                self._client = new_client
                self._tools = new_tools
                self._tool_fingerprint = new_fingerprint
                self._last_refresh = time.time()

                if old_client:
                    try:
                        if hasattr(old_client, "close"):
                            await old_client.close()
                    except Exception:
                        pass

            except Exception as e:
                logger.warning("MCP refresh failed, keeping old tools: %s", type(e).__name__)
                return {"status": "error", "error": type(e).__name__, "tools_count": len(self._tools)}

        new_names = {t.name for t in self._tools}
        added = new_names - old_names
        removed = old_names - new_names
        changed = old_fingerprint != new_fingerprint

        result = {
            "status": "refreshed" if changed else "unchanged",
            "tools_count": len(self._tools),
            "added": sorted(added) if added else [],
            "removed": sorted(removed) if removed else [],
            "last_refresh": self._last_refresh,
            "server_status": dict(self._server_status),
        }
        if any(value["status"] != "connected" for value in self._server_status.values()):
            result["status"] = "degraded"

        if changed:
            logger.info(
                "MCP tools refreshed: %d tools (+%d/-%d): added=%s removed=%s",
                len(self._tools), len(added), len(removed),
                sorted(added) or "none", sorted(removed) or "none",
            )
        else:
            logger.debug("MCP tools unchanged (%d tools)", len(self._tools))

        return result

    async def _auto_refresh_loop(self):
        """后台定期刷新 MCP 工具。"""
        while True:
            await asyncio.sleep(MCP_REFRESH_INTERVAL_S)
            try:
                await self.refresh()
            except Exception as e:
                logger.warning("Auto-refresh MCP tools failed: %s", e)

    def start_auto_refresh(self):
        if MCP_REFRESH_INTERVAL_S <= 0 or not MCP_SERVERS_CONFIG:
            return
        if self._refresh_task and not self._refresh_task.done():
            return
        self._refresh_task = asyncio.create_task(self._auto_refresh_loop())
        logger.info("MCP auto-refresh started (interval=%ds)", MCP_REFRESH_INTERVAL_S)

    def stop_auto_refresh(self):
        if self._refresh_task and not self._refresh_task.done():
            self._refresh_task.cancel()
            self._refresh_task = None

    async def disconnect(self):
        self.stop_auto_refresh()
        if self._client:
            try:
                if hasattr(self._client, "close"):
                    await self._client.close()
            except Exception as e:
                logger.warning("Error disconnecting MCP client: %s", e)
            finally:
                self._client = None
                self._tools = []
                self._server_tools = {}
                self._server_status = {}

    @property
    def tools(self) -> List[BaseTool]:
        return self._tools

    @property
    def status(self) -> Dict:
        return {
            "connected": any(value["status"] == "connected" for value in self._server_status.values()),
            "tools_count": len(self._tools),
            "last_refresh": self._last_refresh,
            "auto_refresh_interval_s": MCP_REFRESH_INTERVAL_S,
            "auto_refresh_active": bool(self._refresh_task and not self._refresh_task.done()),
            "servers": list(MCP_SERVERS_CONFIG.keys()),
            "server_status": dict(self._server_status),
        }


mcp_manager = MCPToolManager()
