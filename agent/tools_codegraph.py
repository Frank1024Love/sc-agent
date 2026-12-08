"""Codegraph 代码智能工具 — 基于 AST 的符号搜索、调用链追踪、影响面分析。

优先通过 CodeGraph HTTP Bridge (Streamable HTTP, /api/call) 查询，延迟 10-60ms。
Bridge 不可用时自动 fallback 到 CLI subprocess (延迟 1-2s)。
"""

import os
import subprocess

import httpx
from langchain_core.tools import tool

from agent.tools_code import _get_repo_path as _find_repo_path_cached

NODE22 = os.getenv("NODE22_PATH", "/home/momobot/.local/node22/bin/node")
CG_SCRIPT = os.getenv(
    "CODEGRAPH_PATH",
    "/home/momobot/.npm-global/lib/node_modules/@colbymchenry/codegraph/dist/bin/codegraph.js",
)
REPOS_ROOT = os.getenv("REPOS_ROOT", "/home/momobot/repos")
CG_BRIDGE_URL = os.getenv("CG_BRIDGE_URL", "http://127.0.0.1:3004")
CG_BRIDGE_TOKEN = os.getenv("CG_BRIDGE_TOKEN", "")


def _find_repo_path(repo_name: str) -> str:
    """查找仓库路径 — 委托给 tools_code._get_repo_path（带缓存）。"""
    path = _find_repo_path_cached(repo_name)
    if os.path.isdir(path):
        return path
    return ""


def _run_cg(args: list, timeout: int = 30, max_chars: int = 0) -> str:
    """执行 codegraph CLI 命令（fallback）。"""
    try:
        result = subprocess.run(
            [NODE22, CG_SCRIPT] + args,
            capture_output=True,
            text=True,
            timeout=timeout,
            env={**os.environ, "HOME": os.getenv("HOME", "/home/momobot")},
        )
        output = result.stdout.strip()
        if not output and result.stderr:
            err = result.stderr.strip()
            if "ExperimentalWarning" not in err:
                return f"错误: {err}"
        import re
        output = re.sub(r'\x1b\[[0-9;]*m', '', output)
        if not output:
            return "无结果"
        truncation_enabled = os.getenv("ENABLE_TOOL_OUTPUT_TRUNCATION", "false").lower() in (
            "1", "true", "yes", "on",
        )
        if truncation_enabled and max_chars > 0 and len(output) > max_chars:
            from agent.output_utils import smart_truncate
            output = smart_truncate(output, max_chars)
        return output
    except subprocess.TimeoutExpired:
        return "codegraph 命令超时"
    except FileNotFoundError:
        return "codegraph 未安装或 Node22 路径不正确"
    except Exception as e:
        return f"执行失败: {e}"


def _resolve_and_check(repo_name: str) -> tuple:
    """解析仓库路径并检查索引。返回 (path, error_msg)。"""
    path = _find_repo_path(repo_name)
    if not path:
        return "", f"未找到仓库 '{repo_name}'"
    if not os.path.isdir(os.path.join(path, ".codegraph")):
        return "", f"仓库 '{repo_name}' 尚未初始化 codegraph 索引。请先运行 codegraph init。"
    return path, ""


# ---------------------------------------------------------------------------
# Bridge HTTP client (preferred, 10-60ms)
# ---------------------------------------------------------------------------

_bridge_available: bool | None = None  # None = untested


def _bridge_call(tool_name: str, arguments: dict, project: str, timeout: float = 15) -> str | None:
    """Call CodeGraph HTTP Bridge. Returns formatted text or None if unavailable."""
    global _bridge_available
    if _bridge_available is False:
        return None

    headers = {"Content-Type": "application/json"}
    if CG_BRIDGE_TOKEN:
        headers["Authorization"] = f"Bearer {CG_BRIDGE_TOKEN}"

    args = dict(arguments)
    project_spec = str(project or "").strip()
    if project_spec:
        if os.path.isabs(project_spec):
            args.setdefault("projectPath", project_spec)
        else:
            args.setdefault("repoName", project_spec)

    payload = {
        "tool": tool_name,
        "arguments": args,
        "project": project_spec,
    }

    try:
        resp = httpx.post(
            f"{CG_BRIDGE_URL}/api/call",
            json=payload,
            headers=headers,
            timeout=timeout,
        )
        if resp.status_code == 200:
            _bridge_available = True
            data = resp.json()
            content = data.get("content", [])
            if not content:
                return "无结果"
            texts = [item.get("text", "") for item in content if item.get("type") == "text"]
            result = "\n".join(texts)
            return result if result.strip() else "无结果"
        if resp.status_code == 401:
            _bridge_available = False
            return None
        return None
    except (httpx.ConnectError, httpx.TimeoutException):
        _bridge_available = False
        return None
    except Exception:
        return None


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------

@tool
def cg_search(repo_name: str, keyword: str) -> str:
    """在仓库中搜索符号（函数、类、方法、变量）。基于 AST 解析，比 grep 更精确。
    适合代码问题的第一步；找到符号后可继续调用 cg_callers/cg_callees/cg_trace。

    Args:
        repo_name: 仓库名（如 'fproject-api', 'room-web', 'user-web'）
        keyword: 搜索关键词（如 'share', 'loginByPhone', 'UserProfile'）
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_search", {"query": keyword}, path or repo_name)
    if result is not None:
        return result

    from agent.output_utils import format_cg_output
    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    raw = _run_cg(["query", keyword, "--path", path])
    return format_cg_output(raw, repo_name, "query", keyword)


@tool
def cg_callers(repo_name: str, symbol: str) -> str:
    """查找谁调用了指定符号，用于确认真实入口和上游调用关系。

    Args:
        repo_name: 仓库名
        symbol: 符号名（如 'shareRoom', 'getUserProfile', 'sendReward'）
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_callers", {"symbol": symbol}, path or repo_name)
    if result is not None:
        return result

    from agent.output_utils import format_cg_output
    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    raw = _run_cg(["callers", symbol, "--path", path])
    return format_cg_output(raw, repo_name, "callers", symbol)


@tool
def cg_callees(repo_name: str, symbol: str) -> str:
    """查找指定符号调用了哪些其他函数，用于确认下游实现和数据来源。

    Args:
        repo_name: 仓库名
        symbol: 符号名
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_callees", {"symbol": symbol}, path or repo_name)
    if result is not None:
        return result

    from agent.output_utils import format_cg_output
    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    raw = _run_cg(["callees", symbol, "--path", path])
    return format_cg_output(raw, repo_name, "callees", symbol)


@tool
def cg_impact(repo_name: str, symbol: str) -> str:
    """分析修改指定符号的影响面 — 哪些代码会受影响。

    Args:
        repo_name: 仓库名
        symbol: 要分析影响面的符号名
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_impact", {"symbol": symbol}, path or repo_name, timeout=20)
    if result is not None:
        return result

    from agent.output_utils import format_cg_output
    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    raw = _run_cg(["impact", symbol, "--path", path], timeout=60, max_chars=5000)
    return format_cg_output(raw, repo_name, "impact", symbol)


@tool
def cg_context(repo_name: str, task: str) -> str:
    """为一个任务/问题构建结构化代码上下文，是业务代码问题的首选发现工具。

    返回候选符号和源码上下文后，可根据证据缺口继续调用
    cg_callers/cg_callees/cg_trace/cg_explore 或精读工具。

    Args:
        repo_name: 仓库名
        task: 任务描述（用英文关键词效果更好，如 'share room flow', 'user login'）
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_context", {"task": task, "includeCode": True}, path or repo_name, timeout=20)
    if result is not None:
        return result

    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    return _run_cg(["context", task, "--path", path], timeout=60, max_chars=5000)


@tool
def cg_trace(repo_name: str, from_symbol: str, to_symbol: str) -> str:
    """追踪两个符号之间的调用路径 — "A 怎么到达 B"。返回完整调用链及每一跳的代码。

    Args:
        repo_name: 仓库名
        from_symbol: 起点符号名（如 'handleRequest'）
        to_symbol: 终点符号名（如 'saveToDb'）
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call(
        "codegraph_trace",
        {"from": from_symbol, "to": to_symbol},
        path or repo_name,
        timeout=20,
    )
    if result is not None:
        return result

    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    return _run_cg(["trace", from_symbol, to_symbol, "--path", path], timeout=60, max_chars=6000)


@tool
def cg_explore(repo_name: str, query: str) -> str:
    """探索多个相关符号的源码 — 按文件分组返回。适合一次性了解某个模块/区域的实现。

    Args:
        repo_name: 仓库名
        query: 空格分隔的符号名或文件名（如 'AuthService loginUser session-manager'）
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call(
        "codegraph_explore",
        {"query": query},
        path or repo_name,
        timeout=20,
    )
    if result is not None:
        return result

    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    return _run_cg(["explore", query, "--path", path], timeout=60, max_chars=8000)


@tool
def cg_node(repo_name: str, symbol: str) -> str:
    """查看单个符号的完整定义 — 签名、位置、docstring、源码及调用者/被调用者线索。
    适合在 cg_search 找到符号后精读某个具体符号。

    Args:
        repo_name: 仓库名
        symbol: 符号名（全限定名或唯一短名，如 'UserService', 'shareRoom'）
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_node", {"symbol": symbol}, path or repo_name)
    if result is not None:
        return result

    from agent.output_utils import format_cg_output
    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    raw = _run_cg(["node", symbol, "--path", path])
    return format_cg_output(raw, repo_name, "node", symbol)


@tool
def cg_files(repo_name: str) -> str:
    """查看仓库的文件结构（目录树 + 每个文件的符号数）。
    适合快速了解项目布局，决定下一步要查看的区域。

    Args:
        repo_name: 仓库名
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_files", {}, path or repo_name)
    if result is not None:
        return result

    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    return _run_cg(["files", "--path", path], max_chars=8000)


@tool
def cg_status(repo_name: str) -> str:
    """查看仓库的 codegraph 索引状态 — 文件数、节点数、边数、数据库大小等。
    用于确认索引是否健康、是否需要重建。

    Args:
        repo_name: 仓库名
    """
    path = _find_repo_path(repo_name)
    result = _bridge_call("codegraph_status", {}, path or repo_name)
    if result is not None:
        return result

    path, err = _resolve_and_check(repo_name)
    if err:
        return err
    return _run_cg(["status", path])


CODEGRAPH_TOOLS = [
    cg_search, cg_callers, cg_callees, cg_impact,
    cg_context, cg_trace, cg_explore, cg_node, cg_files, cg_status,
]
