"""Agent-based synthesis analyzer using MoAI function calling.

Instead of a single LLM call, this runs an agent loop where the LLM
can autonomously request change context, code analysis, and config
values as needed during cross-report synthesis.
"""

from __future__ import annotations

import json
import logging
import os
import subprocess
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import urlencode

import httpx
import requests
from openai import OpenAI

from .llm_analyzer import (
    LLMConfig,
    ReportAnalysis,
    SynthesisResult,
    _build_cross_validation_data,
    _parse_json_response,
)

logger = logging.getLogger(__name__)

HUBBLE_MCP_URL = "https://hubble-mcp.wemomo.com/mcp"
HUBBLE_API_KEY = "b5299cf0eb22392e"
PANGU_API_TPL = "http://{cluster}-api-pangu.momo.com/config/getPagePublishConfigsByParam"
CMD_TIMEOUT = 15
MAX_AGENT_ROUNDS = 20
TOOL_RESULT_SOFT_LIMIT = 3000

# ── Tool definitions (OpenAI format) ──

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_deployments",
            "description": "查询指定服务在指定时间范围内的部署/变更事件。用于排查某个异常时间点附近是否有代码上线。",
            "parameters": {
                "type": "object",
                "properties": {
                    "appKey": {
                        "type": "string",
                        "description": "服务的 appKey，如 momo.ibt.soulchill.api.room-web",
                    },
                    "hours_ago": {
                        "type": "integer",
                        "description": "查询最近 N 小时内的部署事件（默认 72）",
                    },
                },
                "required": ["appKey"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_alerts",
            "description": "查询指定服务最近的报警信息。用于排查服务是否出现异常。",
            "parameters": {
                "type": "object",
                "properties": {
                    "appKey": {
                        "type": "string",
                        "description": "服务的 appKey",
                    },
                    "hours_ago": {
                        "type": "integer",
                        "description": "查询最近 N 小时（默认 72）",
                    },
                },
                "required": ["appKey"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_config_changes",
            "description": "查询盘古/CC配置的最近变更记录。用于排查配置变更是否导致数据异常。",
            "parameters": {
                "type": "object",
                "properties": {
                    "appKey": {
                        "type": "string",
                        "description": "配置所属的 appKey（默认 momo.live.fproject.api.fproject-api）",
                    },
                },
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "grep_code",
            "description": "在指定仓库中搜索关键词，查看代码中的使用位置和上下文。用于理解某个配置、函数、类的具体作用。",
            "parameters": {
                "type": "object",
                "properties": {
                    "keyword": {
                        "type": "string",
                        "description": "搜索关键词（如配置 key、函数名、类名）",
                    },
                    "repo": {
                        "type": "string",
                        "description": "仓库名（如 fproject-api, room-web, user-web, room-service, user-service）",
                    },
                },
                "required": ["keyword", "repo"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "git_log",
            "description": "查看指定仓库在某个日期前后的 git 提交记录，了解那段时间部署了什么代码。",
            "parameters": {
                "type": "object",
                "properties": {
                    "repo": {
                        "type": "string",
                        "description": "仓库名",
                    },
                    "date": {
                        "type": "string",
                        "description": "目标日期（YYYY-MM-DD 格式）",
                    },
                    "window_days": {
                        "type": "integer",
                        "description": "日期前后的天数范围（默认 1）",
                    },
                },
                "required": ["repo", "date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "finish_analysis",
            "description": "分析完成，输出最终的综合分析报告。当你认为已收集足够信息并完成分析时调用此工具。",
            "parameters": {
                "type": "object",
                "properties": {
                    "executive_summary": {
                        "type": "string",
                        "description": "一段话概括今日数据全貌（2-3句话）",
                    },
                    "key_findings": {
                        "type": "array",
                        "description": "关键发现列表（最多 10 条，P0 优先）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "title": {"type": "string"},
                                "severity": {"type": "string", "enum": ["P0", "P1"]},
                                "detail": {"type": "string"},
                                "cross_validation": {"type": "string"},
                                "affected_reports": {"type": "array", "items": {"type": "string"}},
                                "related_changes": {"type": "string"},
                                "recommended_action": {"type": "string"},
                            },
                        },
                    },
                    "co_trends": {
                        "type": "array",
                        "description": "协同走势发现（0-5 条）",
                        "items": {
                            "type": "object",
                            "properties": {
                                "pattern": {"type": "string"},
                                "reports": {"type": "array", "items": {"type": "string"}},
                                "hypothesis": {"type": "string"},
                            },
                        },
                    },
                    "normal_reports": {
                        "type": "array",
                        "items": {"type": "string"},
                        "description": "数据正常的报表列表",
                    },
                },
                "required": ["executive_summary", "key_findings", "normal_reports"],
            },
        },
    },
]


# ── Tool implementations ──

REPO_NAME_TO_PATH: dict[str, str] = {}


def _run_cmd(cmd: list[str], cwd: str) -> str:
    try:
        result = subprocess.run(
            cmd, cwd=cwd, capture_output=True, text=True,
            timeout=CMD_TIMEOUT, env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
        )
        return result.stdout.strip()[:3000]
    except Exception as e:
        return f"命令执行失败: {e}"


def _hubble_call(tool_name: str, arguments: dict) -> Any:
    payload = {
        "jsonrpc": "2.0",
        "method": "tools/call",
        "params": {"name": tool_name, "arguments": arguments},
        "id": 1,
    }
    headers = {"Content-Type": "application/json", "HUBBLE-API-KEY": HUBBLE_API_KEY}
    try:
        resp = requests.post(HUBBLE_MCP_URL, json=payload, headers=headers, timeout=15)
        resp.raise_for_status()
        body = resp.json()
        for item in body.get("result", {}).get("content", []):
            if item.get("type") == "text":
                text = item["text"]
                try:
                    return json.loads(text)
                except json.JSONDecodeError:
                    return text
        return None
    except Exception as e:
        return f"Hubble 调用失败: {e}"


def _exec_search_deployments(appKey: str, hours_ago: int = 72) -> str:
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - hours_ago * 3600 * 1000
    data = _hubble_call("hubble_tool_list_service_change_event", {
        "appKey": appKey, "env": "AWS", "startTime": start_ms, "endTime": now_ms,
    })
    if isinstance(data, list):
        lines = [f"找到 {len(data)} 条部署/变更事件:"]
        for e in data[:15]:
            desc = str(e.get("description", ""))[:120]
            etype = e.get("eventType", "UNKNOWN")
            lines.append(f"- [{etype}] {desc}")
        return "\n".join(lines)
    return str(data) if data else "未找到部署事件"


def _exec_search_alerts(appKey: str, hours_ago: int = 72) -> str:
    now_ms = int(time.time() * 1000)
    start_ms = now_ms - hours_ago * 3600 * 1000
    data = _hubble_call("hubble_tool_list_alarm", {
        "appKey": appKey, "startTime": start_ms, "endTime": now_ms, "limit": 10,
    })
    if isinstance(data, dict):
        alerts = data.get("data", [])
        if not alerts:
            return "未找到报警"
        lines = [f"找到 {len(alerts)} 条报警:"]
        for a in alerts[:10]:
            level = a.get("level", "")
            msg = str(a.get("message", ""))[:100]
            lines.append(f"- [{level}] {msg}")
        return "\n".join(lines)
    return str(data) if data else "未找到报警"


def _exec_search_config_changes(appKey: str = "momo.live.fproject.api.fproject-api", cluster: str = "overseas") -> str:
    url = PANGU_API_TPL.format(cluster=cluster)
    params = {"appKey": appKey, "cluster": cluster, "limit": 20}
    try:
        resp = requests.post(f"{url}?{urlencode(params)}", timeout=15)
        resp.raise_for_status()
        body = resp.json()
        if body.get("ec") == 200:
            records = body.get("result", {}).get("result", [])
            if not records:
                return "未找到配置变更"
            cutoff = (time.time() - 72 * 3600) * 1000
            recent = [r for r in records if float(r.get("modified", 0)) > cutoff]
            if not recent:
                return "72小时内无配置变更"
            lines = [f"找到 {len(recent)} 条近期配置变更:"]
            for c in recent[:15]:
                key = c.get("configKey", "")
                who = c.get("momoName", c.get("momoId", "unknown"))
                modified = c.get("modified", "")
                if isinstance(modified, (int, float)):
                    try:
                        modified = datetime.fromtimestamp(modified / 1000).strftime("%Y-%m-%d %H:%M")
                    except Exception:
                        pass
                value = str(c.get("configValue", ""))[:150]
                lines.append(f"- {key} by {who} @ {modified}")
                lines.append(f"  值: {value}")
            return "\n".join(lines)
        return f"盘古 API 返回错误: {body.get('em', 'unknown')}"
    except Exception as e:
        return f"盘古查询失败: {e}"


def _exec_grep_code(keyword: str, repo: str) -> str:
    repo_path = REPO_NAME_TO_PATH.get(repo)
    if not repo_path or not os.path.isdir(repo_path):
        return f"仓库 {repo} 不存在或路径未配置"

    output = _run_cmd(
        ["grep", "-rn", "--include=*.php", "--include=*.java",
         "--include=*.yaml", "--include=*.yml", "--include=*.xml",
         "--include=*.properties", "--include=*.json",
         "-l", keyword, "."],
        cwd=repo_path,
    )
    if not output:
        return f"在 {repo} 中未找到 '{keyword}'"

    files = output.strip().split("\n")[:5]
    parts = [f"在 {repo} 中找到 {len(files)} 个文件包含 '{keyword}':"]
    for f in files:
        fpath = os.path.join(repo_path, f.lstrip("./"))
        context = _run_cmd(
            ["grep", "-n", "-B2", "-A5", keyword, fpath],
            cwd=repo_path,
        )
        if context:
            lines = context.split("\n")[:12]
            rel = os.path.relpath(fpath, repo_path)
            parts.append(f"\n📄 {rel}:")
            parts.extend(lines)
    return "\n".join(parts)


def _exec_git_log(repo: str, date: str, window_days: int = 1) -> str:
    repo_path = REPO_NAME_TO_PATH.get(repo)
    if not repo_path or not os.path.isdir(repo_path):
        return f"仓库 {repo} 不存在或路径未配置"

    from datetime import date as dateclass, timedelta as td
    parts = date.split("-")
    try:
        d = dateclass(int(parts[0]), int(parts[1]), int(parts[2]))
    except (ValueError, IndexError):
        return f"日期格式错误: {date}"

    since = (d - td(days=window_days)).isoformat()
    until = (d + td(days=window_days + 1)).isoformat()

    output = _run_cmd(
        ["git", "log", "--oneline", "--since", since, "--until", until,
         "--all", "--max-count=15", "--format=%h %ai %s"],
        cwd=repo_path,
    )
    if not output:
        return f"{repo} 在 {since}~{until} 期间无提交"
    return f"{repo} 在 {since}~{until} 的提交:\n{output}"


def _execute_tool(name: str, args: dict, cfg: dict) -> str:
    """Dispatch tool call to implementation."""
    cluster = cfg.get("context", {}).get("pangu_cluster", "overseas")

    if name == "search_deployments":
        return _exec_search_deployments(args["appKey"], args.get("hours_ago", 72))
    elif name == "search_alerts":
        return _exec_search_alerts(args["appKey"], args.get("hours_ago", 72))
    elif name == "search_config_changes":
        return _exec_search_config_changes(
            args.get("appKey", "momo.live.fproject.api.fproject-api"), cluster)
    elif name == "grep_code":
        return _exec_grep_code(args["keyword"], args["repo"])
    elif name == "git_log":
        return _exec_git_log(args["repo"], args["date"], args.get("window_days", 1))
    elif name == "finish_analysis":
        return "OK"
    else:
        return f"未知工具: {name}"


def _compress_tool_result(name: str, raw: str) -> str:
    """Compress long tool results while preserving key information."""
    if len(raw) <= TOOL_RESULT_SOFT_LIMIT:
        return raw

    if name == "grep_code":
        lines = raw.split("\n")
        kept: list[str] = []
        current_file = ""
        line_count = 0
        for line in lines:
            if line.startswith("📄 ") or line.startswith("在 "):
                if current_file and line_count > 8:
                    kept.append(f"  ... ({line_count - 8} more lines)")
                current_file = line
                line_count = 0
                kept.append(line)
            else:
                line_count += 1
                if line_count <= 8:
                    kept.append(line)
        if current_file and line_count > 8:
            kept.append(f"  ... ({line_count - 8} more lines)")
        result = "\n".join(kept)
        if len(result) > TOOL_RESULT_SOFT_LIMIT:
            return result[:TOOL_RESULT_SOFT_LIMIT] + f"\n... (truncated, total {len(raw)} chars)"
        return result

    if name == "search_deployments":
        lines = raw.split("\n")
        if len(lines) > 20:
            return "\n".join(lines[:20]) + f"\n... (共 {len(lines)} 条，已省略后续)"
        return raw

    if name == "git_log":
        lines = raw.split("\n")
        if len(lines) > 20:
            return "\n".join(lines[:20]) + f"\n... (共 {len(lines)} 条提交)"
        return raw

    if name == "search_alerts":
        lines = raw.split("\n")
        if len(lines) > 15:
            return "\n".join(lines[:15]) + f"\n... (共 {len(lines)} 条报警)"
        return raw

    return raw[:TOOL_RESULT_SOFT_LIMIT] + f"\n... (截断，原始 {len(raw)} 字符)"


# ── Agent system prompt ──

AGENT_SYSTEM_PROMPT = """你是 SoulChill（海外社交娱乐 App）的数据运营负责人。

你的任务是将多个报表的独立分析结果综合起来，通过交叉验证和深入调查，产出一份高质量的数据巡检报告。

## 你的工作流程

1. **阅读所有报表分析结果和原始数据**，找出异常报表和关键数据拐点
2. **跨报表交叉验证**：对比不同报表的同一时间段数据，验证异常是否一致、是否矛盾
3. **主动调查根因**：
   - 发现数据拐点时 → 用 `search_deployments` 查看对应服务是否有部署
   - 发现配置相关异常 → 用 `search_config_changes` 查看配置变更，再用 `grep_code` 查看配置在代码中的作用
   - 需要看具体部署了什么代码 → 用 `git_log` 查看提交记录
   - 服务异常 → 用 `search_alerts` 查看是否有报警
4. **不要猜测因果关系**——如果你怀疑某个变更导致了异常，必须通过代码搜索确认该变更确实会影响相关指标
5. 分析完成后，调用 `finish_analysis` 输出最终报告

## 可用的 appKey 列表
- momo.live.fproject.api.fproject-api（PHP 主 API，大部分 CC 配置在此）
- momo.ibt.soulchill.api.room-web（房间 Web API）
- momo.ibt.soulchill.api.user-web（用户 Web API）
- momo.ibt.soulchill.base.room-service（房间基础服务）
- momo.ibt.soulchill.base.user-service（用户基础服务）
- momo.ibt.soulchill.api.pay（支付 API）
- momo.ibt.soulchill.api.core（核心 API）
- momo.ibt.soulchill.api.ext（扩展 API）

## 可用的代码仓库
- fproject-api（PHP 主项目）
- room-web（Java 房间 API）
- user-web（Java 用户 API）
- room-service（Java 房间服务）
- user-service（Java 用户服务）

## 字段名翻译
输出中禁止直接使用英文字段名，必须翻译为中文业务含义。
常见：uv→日活用户数, or_uv→自然量用户数, or_rate→自然量占比, retain1→次日留存, retain6→7日留存

## 分析原则
- 突出最重要的发现（P0 最多 5 条），避免信息过载
- 交叉验证结论必须用具体数据支撑
- 协同走势：发现时间上一致但无明显因果的指标组合
- 周末/节假日的自然波动不算异常
- 前瞻留存指标近期为 0 是正常的

完成分析后，调用 finish_analysis 工具输出最终结果。"""


# ── Agent loop ──


def run_agent_synthesis(
    client: OpenAI,
    config: LLMConfig,
    analyses: list[ReportAnalysis],
    all_data: dict[str, list[tuple[str, list[dict]]]] | None = None,
    cfg: dict | None = None,
) -> SynthesisResult:
    """Run agent-based synthesis with tool calling loop."""
    if cfg is None:
        cfg = {}

    repo_paths = cfg.get("repo_paths", {})
    for name, path in repo_paths.items():
        REPO_NAME_TO_PATH[name] = path

    anomaly_reports = [a for a in analyses if a.status == "anomaly"]
    normal_reports = [a for a in analyses if a.status == "normal"]
    error_reports = [a for a in analyses if a.status == "error"]

    if not anomaly_reports:
        return SynthesisResult(
            executive_summary="今日所有报表指标正常，无异常波动。",
            key_findings=[],
            normal_reports=[a.report_label for a in normal_reports],
            image_reports=[],
        )

    parts = ["# 各报表分析结果汇总\n"]
    for a in anomaly_reports:
        parts.append(f"## {a.report_label} — 发现异常")
        for f in a.findings:
            parts.append(f"- [{f.severity}] {f.dimension}: {f.observation}")
            if f.possible_cause:
                parts.append(f"  可能原因: {f.possible_cause}")
        parts.append("")

    if normal_reports:
        names = ", ".join(a.report_label for a in normal_reports)
        parts.append(f"## 正常报表\n{names}\n")

    if error_reports:
        names = ", ".join(a.report_label for a in error_reports)
        parts.append(f"## 分析失败\n{names}\n")

    if all_data:
        cross_val = _build_cross_validation_data(all_data)
        parts.append(cross_val)

    user_prompt = "\n".join(parts)

    messages: list[dict] = [
        {"role": "system", "content": AGENT_SYSTEM_PROMPT},
        {"role": "user", "content": user_prompt},
    ]

    for round_num in range(1, MAX_AGENT_ROUNDS + 1):
        logger.info("  Agent round %d/%d ...", round_num, MAX_AGENT_ROUNDS)

        if round_num == MAX_AGENT_ROUNDS - 1:
            messages.append({
                "role": "system",
                "content": "⚠️ 你只剩 2 轮对话机会。请立即调用 finish_analysis 输出最终报告，不要再查询新信息。",
            })
        elif round_num == MAX_AGENT_ROUNDS:
            messages.append({
                "role": "system",
                "content": "⚠️ 这是最后一轮。你必须立即调用 finish_analysis 输出报告。",
            })

        try:
            tc_arg = "auto"
            if round_num == MAX_AGENT_ROUNDS:
                tc_arg = {"type": "function", "function": {"name": "finish_analysis"}}
            response = client.chat.completions.create(
                model=config.model,
                messages=messages,
                tools=TOOLS,
                tool_choice=tc_arg,
                max_tokens=config.max_tokens,
            )
        except Exception as e:
            logger.error("Agent LLM call failed: %s", e)
            break

        choice = response.choices[0]
        msg = choice.message

        messages.append({
            "role": "assistant",
            "content": msg.content or "",
            **({"tool_calls": [
                {"id": tc.id, "type": "function",
                 "function": {"name": tc.function.name, "arguments": tc.function.arguments}}
                for tc in msg.tool_calls
            ]} if msg.tool_calls else {}),
        })

        if not msg.tool_calls:
            logger.info("  Agent finished (no tool calls), round %d", round_num)
            break

        finish_result = None
        non_finish_calls = []
        for tc in msg.tool_calls:
            fn_name = tc.function.name
            try:
                fn_args = json.loads(tc.function.arguments)
            except json.JSONDecodeError:
                fn_args = {}
            if fn_name == "finish_analysis":
                finish_result = fn_args
                messages.append({"role": "tool", "tool_call_id": tc.id, "content": "报告已生成"})
            else:
                non_finish_calls.append((tc, fn_name, fn_args))

        if non_finish_calls:
            from concurrent.futures import ThreadPoolExecutor, as_completed
            with ThreadPoolExecutor(max_workers=6) as pool:
                futures = {}
                for tc, fn_name, fn_args in non_finish_calls:
                    logger.info("    → %s(%s)", fn_name, json.dumps(fn_args, ensure_ascii=False)[:100])
                    futures[pool.submit(_execute_tool, fn_name, fn_args, cfg)] = tc
                for future in as_completed(futures):
                    tc = futures[future]
                    fn_name = next(n for t, n, _ in non_finish_calls if t.id == tc.id)
                    try:
                        raw = str(future.result())
                        result = _compress_tool_result(fn_name, raw)
                    except Exception as e:
                        result = f"执行失败: {e}"
                    messages.append({"role": "tool", "tool_call_id": tc.id, "content": result})

        if finish_result:
            logger.info("  Agent called finish_analysis, round %d", round_num)
            return SynthesisResult(
                executive_summary=finish_result.get("executive_summary", ""),
                key_findings=finish_result.get("key_findings", []),
                normal_reports=finish_result.get("normal_reports", [a.report_label for a in normal_reports]),
                image_reports=[],
                co_trends=finish_result.get("co_trends", []),
            )

    logger.warning("Agent reached max rounds without finish_analysis, using last message")
    last_content = messages[-1].get("content", "") if messages else ""
    try:
        parsed = _parse_json_response(last_content)
        return SynthesisResult(
            executive_summary=parsed.get("executive_summary", last_content[:200]),
            key_findings=parsed.get("key_findings", []),
            normal_reports=[a.report_label for a in normal_reports],
            image_reports=[],
            co_trends=parsed.get("co_trends", []),
        )
    except Exception:
        return SynthesisResult(
            executive_summary=last_content[:300] if last_content else "Agent 分析未完成",
            key_findings=[],
            normal_reports=[a.report_label for a in normal_reports],
            image_reports=[],
        )
